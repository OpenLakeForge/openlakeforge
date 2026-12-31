"""NetworkPolicy and RBAC conformance (ADR 0017 D1, D2 and D5).

Positive: every flow row tagged T whose two ends are pods (or the API server)
connects, from a probe pod carrying the source's namespace and labels.
Negative: a pod with no allowed flow cannot reach Trino, Polaris, PostgreSQL,
OpenMetadata or Dex, and a Dagster run pod cannot reach the ingress, which only
stage pods a flow row names may. RBAC: `kubectl auth can-i --as=<ServiceAccount>` is denied
operations the ADR does not document.

F20, F21 and F47 also have probes of their own, which do not read the tag: every
F20 source reaches the API server at both of its addresses, the API server
itself calls the cert-manager webhook, and Prometheus reaches a kubelet; each
with a neighbouring unlisted pod that is refused.

Known gap, not fixed here: under kindnet a new pod's policy applies a moment
after it is Ready, so a fresh pod can briefly reach what it should not, or
time out on a flow it is allowed. The
probes wait `SETTLE_SECONDS` before connecting. After `POLICY_LAG_RETRY_SECONDS`
they try once more a positive probe that timed out, and an F20 or F47 refusal
that opened, since only the probe pod's own egress policy refuses those. The
other negatives do not depend on it, because the targets' ingress policy already
exists.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import yaml

from olf.common import log
from olf.common.deployment.context import stage_namespace
from olf.common.profile import StageName
from olf.infra import k8s
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl, load_provider_contracts_or_raise
from olf.infra.pod_security import CONTAINER_SECURITY_CONTEXT, POD_SECURITY_CONTEXT

FLOWS_FILE = "release/network-flows.yaml"
UNTRUSTED_NAMESPACE = "olf-e2e-untrusted"
# Marks the namespace this check created, so it never deletes one it did not.
_PROBE_LABEL = "openlakeforge.io/e2e-probe"
SETTLE_SECONDS = 5
POLICY_LAG_RETRY_SECONDS = 15
CONNECT_TIMEOUT = 5
# Overall curl limit: a server that accepts the connection and never answers must not hang the exec.
MAX_TIME = 2 * CONNECT_TIMEOUT
# curl: 6 no DNS, 7 refused, 28 timed out. kindnet drops (28), kube-router rejects (7); 6 always means a broken probe,
# and 7 means a denial only for a workload known to be served.
NOT_REACHED = {6, 7, 28}
DENIED = {7, 28}
# Targets of the negatives: the protected backends (workload name in the flow file).
PROTECTED = ("postgresql", "polaris", "openmetadata", "dex")
# A coordinator is not a workload of the flow file: each stage runs its own in the stage namespace, and a managed cloud
# runs one shared in the platform namespace, which every stage reaches (ADR 0017).
TRINO_LABELS = {"app.kubernetes.io/name": "trino", "app.kubernetes.io/component": "coordinator"}
TRINO_PORTS = [8080]
# The ingress routes the whole of Dex, so a stage reaches it only from the pods a row names. The denied probe carries
# the label Dagster's run launcher sets on every run pod, which F34 also selects on.
INGRESS = "traefik"
RUN_POD_LABELS = {"app.kubernetes.io/component": "run_worker"}
# The unlisted neighbour for egress to the API server and the nodes: a policy selects it, no F20 or F47 row lists it and
# no Service selects it. An unlabelled platform pod would not do, as no policy selects it and its egress is unlimited.
UNLISTED = "catalog-metastore-bootstrap"
WEBHOOK_DENIED = 'admission webhook "webhook.cert-manager.io" denied the request'
# ADR 0017 exceptions E4 and E5 read Secrets cluster-wide by design.
CLUSTER_SECRET_READERS = ("traefik", "cert-manager")
SERVICE_ACCOUNT_GROUP = "system:serviceaccounts"
# Rules that touch Secrets or create workloads. `create` cannot be limited by resourceNames, so it counts.
SECRET_VERBS = {"get", "list", "watch", "create", "update", "patch", "delete", "*"}
WORKLOADS = {
    "pods", "jobs", "cronjobs", "deployments", "daemonsets", "statefulsets", "replicasets",
    "replicationcontrollers", "*",
}  # fmt: skip
# ADR 0017 E1: these ServiceAccounts may `create` Secrets namespace-wide and touch only the Secrets named here
# (fnmatch, first matching subject wins). The one place to change when the ADR's pins change.
E1_PINS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("postgresql-credentials", ("postgresql-*-creds",)),
    ("superset-credentials", ("superset-credentials", "superset-env")),
    (
        "seaweedfs-credentials",
        (
            "seaweedfs-s3-creds",
            "seaweedfs-*-s3-creds",
            "seaweedfs-s3-auth",
            "platform-api-log-reader-s3-creds",
            "platform-api-audit-writer-s3-creds",
            "platform-api-quality-reader-*-s3-creds",
            "platform-api-files-s3-creds",
            "platform-api-alert-state-s3-creds",
            "log-collector-s3-creds",
            "alert-evaluator-s3-creds",
            "quality-reconciler-*-s3-creds",
        ),
    ),
    ("*-credentials", ("*-client-*",)),  # dex-credentials
    ("*-cookie", ("*-cookie",)),
    ("*-oidc-secret", ("oidc-client-*", "*-client-*")),
    ("polaris-bootstrap", ("polaris-token-broker", "polaris-bootstrap-credentials")),
    (
        "openmetadata-bootstrap",
        ("openmetadata-fernet-key",),
    ),
    ("publish-local-ca", ("local-ca",)),
    # The platform API's Superset service-user passwords: the source in olf-system, the copy in each stage namespace.
    ("platform-api-superset-users", ("platform-api-superset-*", "platform-api-superset")),
    # ADR 0017 F36: the Job that mints the query signing key reads only that Secret.
    ("platform-api-query-signing-key", ("platform-api-query-signing-key",)),
    # ADR 0026 D8: each stage's Job mints its query gateway's key in olf-system and copies it to the query namespace.
    *((f"query-gateway-key-{s}", ("query-gateway-key", f"olf-query-gateway-key-{s}")) for s in StageName),
)
# ADR 0017 E2 to E5: (role kind, role glob, subject glob, the only resources a risky rule may name).
EXCEPTIONS: tuple[tuple[str, str, str, frozenset[str]], ...] = (
    ("Role", "openmetadata*", "openmetadata*", frozenset({"pods", "configmaps", "secrets", "jobs", "cronjobs"})),  # E2
    ("Role", "dagster*", "dagster*", frozenset({"pods", "jobs", "secrets"})),  # E3
    ("ClusterRole", "traefik*", "traefik*", frozenset({"secrets"})),  # E4
    ("Role", "cert-manager*", "cert-manager*", frozenset({"secrets"})),  # E5: the webhook's dynamic-serving Role
    ("ClusterRole", "cert-manager*", "cert-manager*", frozenset({"secrets", "pods", "services"})),  # E5 + solvers
)
# ADR 0017 E7: the agent-sandbox controller creates pods in the DuckDB query namespaces, through this ClusterRole.
# Outside them it may touch none of what it writes there.
SANDBOX_CONTROLLER = ("agent-sandbox-system", "agent-sandbox-controller")
QUERY_NAMESPACES = frozenset(f"{stage_namespace(stage)}-query" for stage in StageName)
E7_RESOURCES = frozenset({"persistentvolumeclaims", "pods", "services"})
E7 = ("ClusterRole", "agent-sandbox-controller", "agent-sandbox-controller", E7_RESOURCES)
E7_CONFINED = E7_RESOURCES | {"networkpolicies", "*"}


def _selector(labels: dict[str, str]) -> str:
    return ",".join(f"{k}={v}" for k, v in sorted(labels.items()))


def load_flows(cfg: E2EConfig) -> dict[str, Any]:
    return yaml.safe_load((cfg.distribution_root / FLOWS_FILE).read_text())


def positive_probes(document: dict[str, Any]) -> list[tuple[str, dict[str, str], dict[str, Any], int]]:
    """(source scope, source labels, destination endpoint, port) for each T row between pods or to the API server.

    Rows whose ends are outside the cluster, a node or a whole stage namespace
    cannot be probed from one pod and are left to the full e2e run.
    """
    probes = []
    for row in document["flows"]:
        destination = row["to"]
        if row["tag"] != "T" or row.get("protocols", ["TCP"]) != ["TCP"]:
            continue
        if destination["scope"] not in {"shared", "log-collector", "apiserver"} or (
            destination["scope"] != "apiserver" and not destination.get("pods")
        ):
            continue
        sources = row["from"] if isinstance(row["from"], list) else [row["from"]]
        for source in sources:
            if source["scope"] in {"stage", "shared", "log-collector"} and (
                source["scope"] == "stage" or source.get("pods")
            ):
                for port in row["ports"]:
                    probes.append((source["scope"], source.get("pods", {}), destination, port))
    return probes


def stage_wide(document: dict[str, Any]) -> set[tuple[str, int]]:
    """(workload, port) pairs every stage pod may reach: the rows whose source is the whole stage namespace.

    Per port, not per workload: F9 opens Polaris's 8181 to stage pods, and its 8182 only to the platform API (F43).
    """
    return {
        (workload, int(port))
        for workload in PROTECTED
        for row in document["flows"]
        if row["from"] == {"scope": "stage"} and row["to"].get("pods") == document["workloads"][workload]
        for port in row["ports"]
    }


def judge_probes(
    namespace: str,
    workload: str,
    ip: str,
    rcs: dict[int, int],
    allowed: set[tuple[str, int]],
    served: bool = False,
) -> list[str]:
    """Isolation problems from one probe pod's connects to one workload (port to curl exit code).

    A refusal counts as a drop only when `served`: another source reached the workload, so nothing is broken.
    """
    open_ports = {port for port in rcs if (workload, port) in allowed}
    problems = [
        f"{namespace} -> {workload} {ip}:{port} was not dropped (rc={rc})"
        for port, rc in rcs.items()
        if port not in open_ports and rc not in (DENIED if served else {28})
    ]
    # A control: a broken probe cannot pass vacuously. One served port is enough.
    if open_ports and all(rcs[port] in NOT_REACHED for port in open_ports):
        problems.append(f"control {namespace} -> {workload}:{sorted(open_ports)} did not connect (rc={rcs})")
    return problems


def workload_ports(document: dict[str, Any], workload: str) -> list[int]:
    """Every port a flow row opens to the workload, so a negative probe covers ones only a labelled source reaches."""
    labels = document["workloads"][workload]
    rows = [row for row in document["flows"] if row["to"].get("pods") == labels]
    ports = list(dict.fromkeys(int(port) for row in rows for port in row["ports"]))
    if not ports:
        raise E2EError(f"no flow row reaches workload {workload}")
    return ports


def _pod_ip(cfg: E2EConfig, namespace: str, labels: dict[str, str]) -> str | None:
    out = kubectl(
        cfg,
        [
            "get",
            "pod",
            "-n",
            namespace,
            "-l",
            # Never a probe pod: one carrying the workload's labels (live or still terminating) would be its own target.
            f"{_selector(labels)},!{_PROBE_LABEL}",
            "--field-selector=status.phase=Running",
            "-o",
            "jsonpath={.items[*].status.podIP}",
        ],
        capture=True,
        retry_transient=True,
    ).split()
    # `items[0]` on an empty list is a kubectl error; a workload that is not deployed is not one.
    return out[0] if out else None


def _apiserver(cfg: E2EConfig) -> str:
    """The API server endpoint address; a refusal (rc 7) on the port not served still proves the policy allowed it."""
    get = ["get", "endpoints", "kubernetes", "-n", "default", "-o", "json"]
    endpoints = json.loads(kubectl(cfg, get, capture=True, retry_transient=True))
    return str(endpoints["subsets"][0]["addresses"][0]["ip"])


@contextlib.contextmanager
def _probe_pod(
    cfg: E2EConfig, namespace: str, labels: dict[str, str], name: str, node: str | None = None
) -> Iterator[str]:
    image = yaml.safe_load((cfg.distribution_root / "release/component-catalog.yaml").read_text())["components"][
        "images"
    ]["k8s_bootstrap"]
    run = ["run", name, "-n", namespace, "--restart=Never", f"--image={image}"]
    overrides: dict[str, Any] = {
        "spec": {
            "securityContext": POD_SECURITY_CONTEXT,
            # --overrides is a JSON merge patch: this list replaces the generated container, so the command lives here.
            "containers": [
                {
                    "name": name,
                    "image": image,
                    "command": ["sleep", "600"],
                    "securityContext": CONTAINER_SECURITY_CONTEXT,
                }
            ],
        }
    }
    if node:
        overrides["spec"]["nodeName"] = node
    run.append(f"--labels={_selector({**labels, _PROBE_LABEL: 'true'})}")
    if labels:
        # A bare pod with a workload's labels is adopted, then deleted as excess, by that workload's controller (the
        # log-collector DaemonSet did). Controllers never adopt a pod that already has one, so the namespace owns it.
        uid = kubectl(
            cfg, ["get", "namespace", namespace, "-o", "jsonpath={.metadata.uid}"], capture=True, retry_transient=True
        ).strip()
        owner = {"apiVersion": "v1", "kind": "Namespace", "name": namespace, "uid": uid, "controller": True}
        overrides["metadata"] = {"ownerReferences": [owner]}
    run.append("--overrides=" + json.dumps({"apiVersion": "v1", **overrides}))
    kubectl(cfg, run)
    try:
        kubectl(
            cfg,
            ["wait", "--for=condition=Ready", f"pod/{name}", "-n", namespace, "--timeout=120s"],
            capture=True,  # the retry reads the transient marker from stderr, which only a captured run keeps
            retry_transient=True,
        )
        time.sleep(SETTLE_SECONDS)
        yield name
    finally:
        kubectl(cfg, ["delete", f"pod/{name}", "-n", namespace, "--ignore-not-found", "--wait=false"])


def _connect(cfg: E2EConfig, namespace: str, pod: str, ip: str, port: int) -> int:
    """curl's exit code for a TCP connect to ip:port, or 0 when the connection opened.

    A NetworkPolicy decides whether the TCP connection opens, so an opened connection (time_connect > 0) is
    reached even if the server then never answers and curl ends in 28 at --max-time. A drop is 28 with no connect.
    """
    script = (
        f"curl -s -o /dev/null --connect-timeout {CONNECT_TIMEOUT} --max-time {MAX_TIME} "
        f"-w 'tc=%{{time_connect}} ' http://{ip}:{port}/; echo rc=$?"
    )
    out = kubectl(cfg, ["exec", "-n", namespace, pod, "--", "sh", "-c", script], capture=True, retry_transient=True)
    rc = int(out.rsplit("rc=", 1)[1])
    connected = float(out.rsplit("tc=", 1)[1].split()[0]) > 0
    return 0 if connected else rc


def _connect_after_policy_lag(cfg: E2EConfig, namespace: str, pod: str, ip: str, port: int) -> int:
    """A timeout can be kindnet applying the fresh probe's egress policy late (module docstring); one late retry
    tells that lag from a drop. Seen on kind and in the nightly, each time on a different flow."""
    rc = _connect(cfg, namespace, pod, ip, port)
    if rc in DENIED:
        time.sleep(POLICY_LAG_RETRY_SECONDS)
        rc = _connect(cfg, namespace, pod, ip, port)
    return rc


def _connect_refused(cfg: E2EConfig, namespace: str, pod: str, ip: str, port: int) -> int:
    """For a connect only the fresh probe's own egress policy refuses: one that opens may have run before the policy
    applied, so the second answer counts."""
    rc = _connect(cfg, namespace, pod, ip, port)
    if rc == 0:
        time.sleep(POLICY_LAG_RETRY_SECONDS)
        rc = _connect(cfg, namespace, pod, ip, port)
    return rc


def _scope_namespace(cfg: E2EConfig, scope: str) -> str:
    """The namespace a flow row's scope names: the stage's, its query one, the log collector's, else the platform's."""
    if scope in {"stage", "query"}:
        return cfg.namespace if scope == "stage" else f"{cfg.namespace}-query"
    return cfg.log_collector_namespace if scope == "log-collector" else cfg.platform_namespace


def check_positive_flows(cfg: E2EConfig, document: dict[str, Any]) -> set[str]:
    """Fail on a blocked T flow; return the workloads a flow reached, which the negative checks then know are served."""
    log.step("Checking that the T flows connect with default-deny on...")
    sources: dict[tuple[str, str], list[tuple[Any, int]]] = {}
    for scope, labels, destination, port in positive_probes(document):
        sources.setdefault((scope, _selector(labels)), []).append((destination, port))
    failures: list[str] = []
    served: set[str] = set()
    for index, ((scope, selector), targets) in enumerate(sorted(sources.items())):
        labels = dict(pair.split("=", 1) for pair in selector.split(",") if pair)
        namespace = _scope_namespace(cfg, scope)
        with _probe_pod(cfg, namespace, labels, f"olf-e2e-flow-{index}") as pod:
            for destination, port in targets:
                ip = (
                    _apiserver(cfg)
                    if destination["scope"] == "apiserver"
                    else _pod_ip(cfg, _scope_namespace(cfg, destination["scope"]), destination["pods"])
                )
                if ip is None:
                    log.info(f"Skipping {scope}[{selector}] -> {destination}:{port}: no such pod or endpoint.")
                    continue
                rc = _connect_after_policy_lag(cfg, namespace, pod, ip, port)
                # The API-server endpoint refuses a Service port it does not serve: that still proves the flow.
                if rc in ({28} if destination["scope"] == "apiserver" else DENIED):
                    failures.append(
                        f"{namespace}[{selector or 'no labels'}] -> {ip}:{port} {destination} did not connect"
                    )
                else:
                    served.update(
                        name for name, labels in document["workloads"].items() if labels == destination.get("pods")
                    )
    if failures:
        raise E2EError("a documented flow is blocked:\n" + "\n".join(failures))
    return served


def check_negative_flows(cfg: E2EConfig, document: dict[str, Any], served: frozenset[str] = frozenset()) -> None:
    log.step("Checking that pods with no allowed flow cannot reach the protected backends...")
    targets = {}
    for workload in PROTECTED:
        ip = _pod_ip(cfg, cfg.platform_namespace, document["workloads"][workload])
        if ip is None:
            log.info(f"Skipping {workload}: not deployed.")
            continue
        targets[workload] = (ip, workload_ports(document, workload))
    # A stage's coordinator is reached from its own stage namespace alone, the shared one from every stage: from no
    # other stage's, the platform's or an untrusted one.
    stage_namespaces = [
        ns for ns in _olf_namespaces(cfg) if ns not in {cfg.platform_namespace, cfg.log_collector_namespace}
    ]
    coordinators = {ns: _pod_ip(cfg, ns, TRINO_LABELS) for ns in [*stage_namespaces, cfg.platform_namespace]}

    def trino_open(namespace: str) -> set[tuple[str, int]]:
        return {(f"trino@{ns}", port) for ns in (namespace, cfg.platform_namespace) for port in TRINO_PORTS}

    targets |= {f"trino@{ns}": (ip, TRINO_PORTS) for ns, ip in coordinators.items() if ip is not None}
    if not targets:
        raise E2EError("no protected backend is running, so the negative flows prove nothing")
    existing = kubectl(
        cfg,
        ["get", "namespace", UNTRUSTED_NAMESPACE, "--ignore-not-found", "-o", "json"],
        capture=True,
        retry_transient=True,
    )
    if existing.strip() and json.loads(existing)["metadata"].get("labels", {}).get(_PROBE_LABEL) != "true":
        raise E2EError(
            f"namespace {UNTRUSTED_NAMESPACE} exists without the {_PROBE_LABEL} label, so it is not this check's "
            "and olf will not delete it; rename or remove it, then run again."
        )
    # An interrupted run leaves the namespace behind, possibly terminating; wait for it to go.
    kubectl(cfg, ["delete", "namespace", UNTRUSTED_NAMESPACE, "--ignore-not-found", "--timeout=180s"])
    # Created with its label in one request, so an interrupted run never leaves an unlabelled namespace behind.
    manifest = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": UNTRUSTED_NAMESPACE, "labels": {_PROBE_LABEL: "true"}},
    }
    kubectl(cfg, ["create", "-f", "-"], input_text=json.dumps(manifest))
    problems: list[str] = []
    try:
        # (namespace, name, allowed (workload, port) pairs): the probes are unlabelled, so only the stage-wide rows
        # (F6, F9, F12) apply, and a stage namespace reaches its own coordinator or the shared one.
        # The stage probes come first: a connect they make proves a workload served before a refusal counts as a drop.
        cases = [
            (cfg.namespace, "stage", stage_wide(document) | trino_open(cfg.namespace)),
            *(
                (ns, f"stage-{ns}", stage_wide(document) | trino_open(ns))
                for ns in stage_namespaces
                if ns != cfg.namespace
            ),
            (cfg.platform_namespace, "platform", set()),
            (UNTRUSTED_NAMESPACE, "outside", set()),
        ]
        proven = set(served)
        for namespace, name, allowed in cases:
            with _probe_pod(cfg, namespace, {}, f"olf-e2e-deny-{name}") as pod:
                for workload, (ip, ports) in targets.items():
                    # Only an allowed port (a control) is retried: a drop is what every other port should give.
                    rcs = {
                        port: (_connect_after_policy_lag if (workload, port) in allowed else _connect)(
                            cfg, namespace, pod, ip, port
                        )
                        for port in ports
                    }
                    problems += judge_probes(namespace, workload, ip, rcs, allowed, workload in proven)
                    if any(rcs[port] == 0 for port in rcs if (workload, port) in allowed):
                        proven.add(workload)
    finally:
        kubectl(cfg, ["delete", "namespace", UNTRUSTED_NAMESPACE, "--ignore-not-found", "--wait=false"])
    if problems:
        raise E2EError("network isolation breach:\n" + "\n".join(problems))


def ingress_callers(document: dict[str, Any]) -> tuple[list[dict[str, str]], list[int]]:
    """The pod labels of the stage sources that may reach the ingress, and every port a row opens on it."""
    labels = document["workloads"][INGRESS]
    callers = [
        source.get("pods", {})
        for row in document["flows"]
        if row["to"].get("pods") == labels
        for source in (row["from"] if isinstance(row["from"], list) else [row["from"]])
        if source["scope"] == "stage"
    ]
    return callers, workload_ports(document, INGRESS)


def check_ingress_callers(cfg: E2EConfig, document: dict[str, Any]) -> None:
    log.step("Checking that only the named pods of a stage namespace reach the ingress...")
    ip = _pod_ip(cfg, cfg.platform_namespace, document["workloads"][INGRESS])
    if ip is None:
        log.info("Skipping: no ingress is deployed.")
        return
    callers, ports = ingress_callers(document)
    allowed = {(INGRESS, port) for port in ports}
    cases = [(labels, allowed) for labels in callers] + [(RUN_POD_LABELS, set())]
    # With no stage caller nothing here can prove the ingress served, so a refusal (kube-router rejects where kindnet
    # drops) counts as a drop: the stage probes of `check_negative_flows` have shown that a probe pod connects.
    served = not callers
    problems: list[str] = []
    for index, (labels, open_to) in enumerate(cases):
        with _probe_pod(cfg, cfg.namespace, labels, f"olf-e2e-ingress-{index}") as pod:
            # Only an allowed probe is retried: a drop is what the run pod should get.
            connect = _connect_after_policy_lag if open_to else _connect
            rcs = {port: connect(cfg, cfg.namespace, pod, ip, port) for port in ports}
            problems += judge_probes(f"{cfg.namespace}[{_selector(labels)}]", INGRESS, ip, rcs, open_to, served)
            served = served or any(rcs[port] == 0 for port in rcs if (INGRESS, port) in open_to)
    if problems:
        raise E2EError("stage access to the ingress is wrong:\n" + "\n".join(problems))


def _row_sources(row: dict[str, Any]) -> list[dict[str, Any]]:
    return row["from"] if isinstance(row["from"], list) else [row["from"]]


def _row_ports(document: dict[str, Any], flow: str) -> list[int]:
    return list(dict.fromkeys(int(port) for row in document["flows"] if row["id"] == flow for port in row["ports"]))


def _apiserver_addresses(cfg: E2EConfig) -> list[tuple[str, int]]:
    """The API server as a pod can address it: its endpoint and the `kubernetes` Service, each on the port it serves."""

    def read(kind: str, path: str) -> str:
        get = ["get", kind, "kubernetes", "-n", "default", "-o", f"jsonpath={path}"]
        return kubectl(cfg, get, capture=True, retry_transient=True).strip()

    return [
        (_apiserver(cfg), int(read("endpoints", "{.subsets[0].ports[0].port}"))),
        (read("service", "{.spec.clusterIP}"), int(read("service", "{.spec.ports[0].port}"))),
    ]


def check_apiserver_flows(cfg: E2EConfig, document: dict[str, Any]) -> None:
    log.step("Checking that the F20 sources reach the API server and an unlisted pod does not...")
    addresses = _apiserver_addresses(cfg)
    sources = [source for row in document["flows"] if row["id"] == "F20" for source in _row_sources(row)]
    reached: set[tuple[str, int]] = set()
    problems: list[str] = []
    for index, source in enumerate(sources):
        labels = source.get("pods", {})
        namespace = _scope_namespace(cfg, source["scope"])
        who = f"{namespace}[{_selector(labels) or 'no labels'}]"
        workload = next((n for n, wanted in document["workloads"].items() if wanted.items() <= labels.items()), None)
        policy = "olf-flows" if source["scope"] == "stage" else f"olf-flows-{workload}"
        # Without its policy the source is not deployed, and an unisolated probe would connect whatever the row says.
        get = ["get", "networkpolicy", policy, "-n", namespace, "--ignore-not-found", "-o", "name"]
        if not kubectl(cfg, get, capture=True, retry_transient=True).strip():
            log.info(f"Skipping F20 from {who}: not deployed.")
            continue
        with _probe_pod(cfg, namespace, labels, f"olf-e2e-api-{index}") as pod:
            for ip, port in addresses:
                rc = _connect_after_policy_lag(cfg, namespace, pod, ip, port)
                if rc == 0:
                    reached.add((ip, port))
                else:
                    problems.append(f"{who} -> API server {ip}:{port} did not connect (rc={rc})")
    labels = document["workloads"][UNLISTED]
    with _probe_pod(cfg, cfg.platform_namespace, labels, "olf-e2e-api-deny") as pod:
        for ip, port in addresses:
            rcs = {port: _connect_refused(cfg, cfg.platform_namespace, pod, ip, port)}
            who = f"{cfg.platform_namespace}[{_selector(labels)}]"
            problems += judge_probes(who, "apiserver", ip, rcs, set(), (ip, port) in reached)
    if problems:
        raise E2EError("F20 is wrong:\n" + "\n".join(problems))


def _dry_run_certificate(cfg: E2EConfig, dns_names: list[str]) -> str | None:
    """The error of a server-side dry run of a Certificate, which the API server sends to the webhook and discards."""
    certificate = {
        "apiVersion": "cert-manager.io/v1",
        "kind": "Certificate",
        "metadata": {"name": "olf-e2e-webhook-probe", "namespace": cfg.platform_namespace},
        "spec": {"secretName": "olf-e2e-webhook-probe", "issuerRef": {"name": "none"}, "dnsNames": dns_names},
    }
    args = ["create", "--dry-run=server", "-f", "-"]
    try:
        kubectl(cfg, args, capture=True, retry_transient=True, input_text=json.dumps(certificate))
    except E2EError as exc:
        return str(exc)
    return None


def check_webhook_flow(cfg: E2EConfig, document: dict[str, Any]) -> None:
    log.step("Checking that the API server, and no unlisted pod, reaches the cert-manager webhook...")
    ip = _pod_ip(cfg, cfg.platform_namespace, document["workloads"]["cert-manager-webhook"])
    if ip is None:
        log.info("Skipping F21: cert-manager is not deployed.")
        return
    if error := _dry_run_certificate(cfg, ["probe.olf.invalid"]):
        raise E2EError(f"F21: the API server could not have a Certificate validated: {error}")
    # A Certificate with no name at all passes the CRD schema, so only the webhook's own answer rejects it.
    error = _dry_run_certificate(cfg, [])
    if error is None or WEBHOOK_DENIED not in error:
        raise E2EError(f"F21: an invalid Certificate was not rejected by the webhook itself: {error}")
    with _probe_pod(cfg, cfg.platform_namespace, {}, "olf-e2e-webhook-deny") as pod:
        rcs = {port: _connect(cfg, cfg.platform_namespace, pod, ip, port) for port in _row_ports(document, "F21")}
    # The webhook answered the API server, so a refusal here is the policy's.
    if problems := judge_probes(cfg.platform_namespace, "cert-manager-webhook", ip, rcs, set(), served=True):
        raise E2EError("F21 is wrong:\n" + "\n".join(problems))


def check_kubelet_flow(cfg: E2EConfig, document: dict[str, Any]) -> None:
    log.step("Checking that Prometheus's pods, and no unlisted pod, reach a kubelet...")
    prometheus = document["workloads"]["prometheus"]
    if _pod_ip(cfg, cfg.platform_namespace, prometheus) is None:
        log.info("Skipping F47: Prometheus is not deployed.")
        return
    listed = json.loads(kubectl(cfg, ["get", "nodes", "-o", "json"], capture=True, retry_transient=True))["items"]
    nodes = {
        node["metadata"]["name"]: next(a["address"] for a in node["status"]["addresses"] if a["type"] == "InternalIP")
        for node in listed
    }
    namespace = cfg.platform_namespace
    # Prometheus's Service selects this probe too, but targets the port name `http`, which the probe does not declare,
    # so no traffic is sent to it.
    with _probe_pod(cfg, namespace, prometheus, "olf-e2e-kubelet-prometheus") as pod:
        get = ["get", "pod", pod, "-n", namespace, "-o", "jsonpath={.spec.nodeName}"]
        own = kubectl(cfg, get, capture=True, retry_transient=True).strip()
        # A node's own pods may be treated differently from the rest of the pod network, so another node is probed
        # where there is one. A single-node cluster proves only the own-node path, not that the policy's address
        # block matches a node reached across the network.
        ip = next((address for name, address in nodes.items() if name != own), nodes[own])
        if len(nodes) == 1:
            log.info("One node: F47 is probed on the probe pod's own node only.")
        rcs = {port: _connect_after_policy_lag(cfg, namespace, pod, ip, port) for port in _row_ports(document, "F47")}
    if blocked := {port: rc for port, rc in rcs.items() if rc != 0}:
        raise E2EError(f"F47 is blocked: {namespace}[{_selector(prometheus)}] -> {ip} (port: rc) {blocked}")
    labels = document["workloads"][UNLISTED]
    # On the same node as the allowed probe, so the two differ only in their labels.
    with _probe_pod(cfg, namespace, labels, "olf-e2e-kubelet-deny", node=own) as pod:
        rcs = {port: _connect_refused(cfg, namespace, pod, ip, port) for port in rcs}
    who = f"{namespace}[{_selector(labels)}]"
    if problems := judge_probes(who, "kubelet", ip, rcs, set(), served=True):
        raise E2EError("F47 is wrong:\n" + "\n".join(problems))


def _can_i(cfg: E2EConfig, subject: str, *args: str) -> bool:
    # `can-i` exits 1 on "no"; the answer, not the exit code, is the result.
    argv = ["auth", "can-i", f"--as={subject}", *args]
    out = k8s._kubectl(argv, capture=True, check=False, kube_context=cfg.kube_context, environ=cfg.environ).strip()
    answer = out.split(maxsplit=1)[0] if out else ""  # some versions print "no - <reason>"
    if answer not in ("yes", "no"):
        # An API, auth or impersonation error prints nothing on stdout; reading that as "no" would pass the check.
        raise E2EError(f"kubectl auth can-i gave no answer for {subject} {' '.join(args)}: {out!r}")
    return answer == "yes"


def _olf_namespaces(cfg: E2EConfig) -> list[str]:
    """The platform namespace, the selected stage, every other deployed stage, and the log collector's namespace
    where the root created it (the check for absence covers AWS and Azure)."""
    found = list(dict.fromkeys((cfg.platform_namespace, cfg.namespace)))
    for namespace in (cfg.log_collector_namespace, *(stage_namespace(stage) for stage in StageName)):
        get = ["get", "namespace", namespace, "--ignore-not-found", "-o", "name"]
        if namespace not in found and kubectl(cfg, get, capture=True, retry_transient=True).strip():
            found.append(namespace)
    return found


def _engine_namespaces(cfg: E2EConfig) -> list[str]:
    """The DuckDB engine's namespaces where they exist: each stage's query namespace and agent-sandbox's. Apart from
    `_olf_namespaces`, which also places the negative-flow probes."""
    wanted = [*(f"{stage_namespace(stage)}-query" for stage in StageName), "agent-sandbox-system"]
    get = ["get", "namespace", *wanted, "--ignore-not-found", "-o", "name"]
    return [line.removeprefix("namespace/") for line in kubectl(cfg, get, capture=True, retry_transient=True).split()]


def _service_accounts(cfg: E2EConfig) -> list[tuple[str, str]]:
    found = []
    for namespace in (*_olf_namespaces(cfg), *_engine_namespaces(cfg)):
        get = ["get", "serviceaccount", "-n", namespace, "-o", "json"]
        items = json.loads(kubectl(cfg, get, capture=True, retry_transient=True))["items"]
        found += [(namespace, item["metadata"]["name"]) for item in items]
    return found


def rbac_denials(namespace: str, name: str) -> list[tuple[str, ...]]:
    """can-i arguments that must answer no for this ServiceAccount (ADR 0017 D5)."""
    denied: list[tuple[str, ...]] = [
        *[(verb, "roles", "-n", namespace) for verb in ("escalate", "bind")],
        *[(verb, "clusterroles") for verb in ("escalate", "bind")],
        ("patch", "configmap/coredns", "-n", "kube-system"),
    ]
    if not name.startswith(CLUSTER_SECRET_READERS):
        denied += [
            ("list", "secrets", "--all-namespaces"),
            ("get", "secrets", "-n", "kube-system"),
            ("create", "serviceaccounts/token", "-n", namespace),
        ]
    if name == "default":
        denied += [
            ("get", "secrets", "-n", namespace),
            ("list", "secrets", "-n", namespace),
            ("create", "pods", "-n", namespace),
            ("create", "rolebindings", "-n", namespace),
        ]
    return denied


def check_rbac(cfg: E2EConfig) -> None:
    log.step("Checking ServiceAccount permissions against the documented operations...")
    problems: list[str] = []
    accounts = _service_accounts(cfg)
    for namespace, name in accounts:
        subject = f"system:serviceaccount:{namespace}:{name}"
        problems += [
            f"{subject} may {' '.join(args)}" for args in rbac_denials(namespace, name) if _can_i(cfg, subject, *args)
        ]
    # Controls: the Jobs keep what the ADR documents, and an unlisted Secret stays out of reach.
    bootstrap = f"system:serviceaccount:{cfg.platform_namespace}:polaris-bootstrap"
    if (cfg.platform_namespace, "polaris-bootstrap") in accounts:
        if not _can_i(cfg, bootstrap, "create", "secrets", "-n", cfg.platform_namespace):
            problems.append("control: polaris-bootstrap lost create on Secrets")
        if _can_i(cfg, bootstrap, "get", "secret/postgresql", "-n", cfg.platform_namespace):
            problems.append("polaris-bootstrap may read Secret postgresql, which no flow of its own names")
    get = ["get", "clusterrole", "seaweedfs-rw-cr", "--ignore-not-found", "-o", "name"]
    leftover = kubectl(cfg, get, capture=True, retry_transient=True).strip()
    if leftover:
        problems.append("ClusterRole seaweedfs-rw-cr exists: it grants pod writes in every namespace")
    problems += _undocumented_grants(cfg, accounts)
    problems += _label_drift(cfg)
    if problems:
        raise E2EError("service-account RBAC exceeds the documented operations:\n" + "\n".join(problems))


def _subjects(binding: dict[str, Any], accounts: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The OLF ServiceAccounts a binding reaches, expanding the groups every ServiceAccount token is in."""
    found: set[tuple[str, str]] = set()
    for subject in binding.get("subjects") or []:
        name = subject.get("name", "")
        if subject.get("kind") == "ServiceAccount":
            if subject.get("namespace") in {a[0] for a in accounts}:
                found.add((subject["namespace"], name))
        elif subject.get("kind") == "Group" and name in (SERVICE_ACCOUNT_GROUP, "system:authenticated"):
            found |= set(accounts)
        elif subject.get("kind") == "Group" and name.startswith(SERVICE_ACCOUNT_GROUP + ":"):
            found |= {a for a in accounts if a[0] == name.removeprefix(SERVICE_ACCOUNT_GROUP + ":")}
    return sorted(found)


def _rule_problem(kind: str, role: str, account: tuple[str, str], bound_in: str | None, rule: dict[str, Any]) -> bool:
    """True when this rule, bound in a namespace or (None) cluster-wide, is not covered by ADR 0017 for the account
    (E1 pins, E2 to E5 tuples, E7)."""
    resources, verbs = set(rule.get("resources") or []), set(rule.get("verbs") or [])
    subject, exceptions = account[1], EXCEPTIONS
    if account == SANDBOX_CONTROLLER and bound_in in QUERY_NAMESPACES:
        exceptions = (*EXCEPTIONS, E7)
    elif account == SANDBOX_CONTROLLER and resources & E7_CONFINED:
        return True
    names = rule.get("resourceNames") or []
    pins = next((patterns for glob, patterns in E1_PINS if fnmatch.fnmatch(subject, glob)), None)
    if pins is not None:
        if resources & WORKLOADS:
            return bool(verbs & {"create", "*"})
        if not resources & {"secrets", "*"}:
            return False
        if not names:  # namespace-wide: only the E1 `create`
            return not (verbs == {"create"} and resources <= {"secrets", "configmaps"})
        return not all(any(fnmatch.fnmatch(n, p) for p in pins) for n in names)
    reads_secrets = resources & {"secrets", "*"} and verbs & SECRET_VERBS
    runs_workloads = resources & WORKLOADS and verbs & {"create", "*"}
    if not (reads_secrets or runs_workloads):
        return False
    # E3: dagster-floe creates each Job's profile Secret and never reads it, so Dagster gets no other Secret verb
    if fnmatch.fnmatch(subject, "dagster*") and resources & {"secrets", "*"} and not verbs <= {"create"}:
        return True
    return not any(
        kind == k and fnmatch.fnmatch(role, r) and fnmatch.fnmatch(subject, s) and resources <= allowed
        for k, r, s, allowed in exceptions
    )


def grant_problems(
    bindings: list[dict[str, Any]],
    get_role: Callable[[dict[str, Any], str | None], dict[str, Any]],
    accounts: list[tuple[str, str]],
) -> list[str]:
    """Each (role, subject, rule) tuple reaching an OLF ServiceAccount that ADR 0017 does not name."""
    problems = []
    for binding in bindings:
        subjects = _subjects(binding, accounts)
        if not subjects:
            continue
        ref, role_namespace = binding["roleRef"], binding["metadata"].get("namespace")
        role = get_role(ref, role_namespace)
        for namespace, name in subjects:
            for rule in role.get("rules") or []:
                if _rule_problem(ref["kind"], ref["name"], (namespace, name), role_namespace, rule):
                    problems.append(
                        f"{ref['kind']} {ref['name']} (bound in {role_namespace or 'cluster'}) gives "
                        f"{namespace}/{name} what ADR 0017 does not name: {rule.get('resources')} "
                        f"{rule.get('verbs')} {rule.get('resourceNames') or ''}".rstrip()
                    )
    return problems


def _undocumented_grants(cfg: E2EConfig, accounts: list[tuple[str, str]]) -> list[str]:
    bindings = [
        *json.loads(kubectl(cfg, ["get", "rolebinding", "-A", "-o", "json"], capture=True, retry_transient=True))[
            "items"
        ],
        *json.loads(kubectl(cfg, ["get", "clusterrolebinding", "-o", "json"], capture=True, retry_transient=True))[
            "items"
        ],
    ]

    def get_role(ref: dict[str, Any], namespace: str | None) -> dict[str, Any]:
        args = ["get", "role", ref["name"], "-n", namespace or ""]
        if ref["kind"] != "Role":
            args = ["get", "clusterrole", ref["name"]]
        return json.loads(kubectl(cfg, [*args, "-o", "json"], capture=True, retry_transient=True))

    return grant_problems(bindings, get_role, accounts)


def label_drift(workloads: dict[str, dict[str, str]], pods: list[dict[str, Any]]) -> list[str]:
    """Workloads with a deployed pod under their first label but none carrying all the flow file's labels.

    A policy selecting labels no pod carries matches nothing, so the probes would skip it silently.
    """
    problems = []
    for workload, labels in workloads.items():
        key, value = next(iter(labels.items()))
        deployed = [p for p in pods if p["metadata"].get("labels", {}).get(key) == value]
        if deployed and not any(labels.items() <= p["metadata"].get("labels", {}).items() for p in deployed):
            problems.append(f"workload {workload}: deployed pods do not carry the flow file's labels {labels}")
    return problems


def _label_drift(cfg: E2EConfig) -> list[str]:
    pods = json.loads(
        kubectl(cfg, ["get", "pods", "-n", cfg.platform_namespace, "-o", "json"], capture=True, retry_transient=True)
    )
    return label_drift(load_flows(cfg)["workloads"], pods["items"])


def rendered_flows(cfg: E2EConfig, document: dict[str, Any]) -> dict[str, Any]:
    """The flow table as the root renders it: without metrics, no row with Prometheus or kube-state-metrics on either
    end (ADR 0024), so none of them is probed even where its other end is deployed."""
    if load_provider_contracts_or_raise(cfg)["shared"]["observability"]["metrics"]["enabled"]:
        return document
    metrics = [document["workloads"][name] for name in ("prometheus", "kube-state-metrics")]
    flows = []
    for row in document["flows"]:
        sources = row["from"] if isinstance(row["from"], list) else [row["from"]]
        if not any(end.get("pods") in metrics for end in [*sources, row["to"]]):
            flows.append(row)
    return {**document, "flows": flows}


def check_network_and_rbac(cfg: E2EConfig) -> None:
    document = rendered_flows(cfg, load_flows(cfg))
    served = check_positive_flows(cfg, document)
    check_negative_flows(cfg, document, frozenset(served))
    check_ingress_callers(cfg, document)
    check_apiserver_flows(cfg, document)
    check_webhook_flow(cfg, document)
    check_kubelet_flow(cfg, document)
    check_rbac(cfg)
