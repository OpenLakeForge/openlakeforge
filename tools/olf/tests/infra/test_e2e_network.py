import contextlib
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest
import yaml

from olf.common.tooling.process import CommandResult
from olf.infra import stage_run
from olf.infra.e2e import _network
from olf.infra.e2e._network import PROTECTED, judge_probes, positive_probes, rbac_denials, stage_wide, workload_ports
from olf.infra.e2e._shell import E2EError

FLOWS = yaml.safe_load((Path(__file__).parents[4] / "release/network-flows.yaml").read_text())


def test_positive_probes_cover_pod_to_pod_t_rows() -> None:
    probes = positive_probes(FLOWS)
    assert probes
    assert all(destination["scope"] in {"shared", "log-collector", "apiserver"} for _, _, destination, _ in probes)
    # F37 and F42: the collector lives in its own namespace, yet its flows are still probed.
    assert any(scope == "log-collector" and port == 8333 for scope, _, _, port in probes)
    assert any(destination["scope"] == "log-collector" and port == 2021 for _, _, destination, port in probes)
    # F9: any stage pod to Polaris is a T row and needs no source labels.
    assert any(scope == "stage" and not labels and port == 8181 for scope, labels, _, port in probes)


def test_s3_probes_target_the_s3_pods_not_another_seaweedfs_pod() -> None:
    # The filer, master and volume pods share the name and instance labels and refuse 8333, which reads as blocked.
    targets = [to for _, _, to, port in positive_probes(FLOWS) if port == 8333]

    assert targets
    assert all(to["pods"]["app.kubernetes.io/component"] == "s3" for to in targets)


def test_only_the_platform_api_is_probed_against_polaris_management_port() -> None:
    probes = positive_probes(FLOWS)
    to_polaris = FLOWS["workloads"]["polaris"]
    sources = [labels for _, labels, destination, port in probes if port == 8182 and destination["pods"] == to_polaris]
    assert sources == [{"app.kubernetes.io/name": "platform-api"}]


def test_every_protected_backend_has_a_port() -> None:
    assert {workload: workload_ports(FLOWS, workload) for workload in PROTECTED} == {
        "postgresql": [5432],
        "polaris": [8181, 8182],
        "openmetadata": [8585],
        "dex": [5556],
    }


def test_rbac_denials_exempt_only_documented_cluster_secret_readers() -> None:
    assert ("list", "secrets", "--all-namespaces") in rbac_denials("olf-system", "polaris-bootstrap")
    assert ("list", "secrets", "--all-namespaces") not in rbac_denials("olf-system", "traefik")
    assert ("create", "pods", "-n", "olf-dev") in rbac_denials("olf-dev", "default")
    assert ("escalate", "clusterroles") in rbac_denials("olf-system", "traefik")


def test_stage_wide_backends_are_the_f6_f9_f12_destinations() -> None:
    assert {workload for workload, _ in stage_wide(FLOWS)} == {"postgresql", "polaris", "openmetadata"}
    assert ("polaris", 8181) in stage_wide(FLOWS) and ("polaris", 8182) not in stage_wide(FLOWS)


def test_a_stage_pod_reaching_polaris_management_port_is_an_isolation_breach() -> None:
    allowed = stage_wide(FLOWS)
    dropped = 28  # curl: an HTTP answer is 0, a drop 28
    breach = judge_probes("olf-dev", "polaris", "10.0.0.1", {8181: 0, 8182: 0}, allowed)
    assert breach == ["olf-dev -> polaris 10.0.0.1:8182 was not dropped (rc=0)"]
    assert judge_probes("olf-dev", "polaris", "10.0.0.1", {8181: 0, 8182: dropped}, allowed) == []


def test_a_refused_connect_is_a_drop_only_for_a_served_workload() -> None:
    allowed = stage_wide(FLOWS)
    refused = 7  # K3s rejects a denied connect where kindnet drops it
    args = ("olf-dev", "polaris", "10.0.0.1", {8181: 0, 8182: refused}, allowed)
    assert judge_probes(*args, served=True) == []
    assert judge_probes(*args) == ["olf-dev -> polaris 10.0.0.1:8182 was not dropped (rc=7)"]
    assert judge_probes("olf-dev", "polaris", "10.0.0.1", {8181: 0, 8182: 0}, allowed, served=True)
    assert judge_probes("x", "polaris", "10.0.0.1", {8181: refused, 8182: refused}, allowed, served=True)  # control


def test_a_stage_pod_that_cannot_reach_polaris_rest_port_fails_the_control() -> None:
    problems = judge_probes("olf-dev", "polaris", "10.0.0.1", {8181: 28, 8182: 28}, stage_wide(FLOWS))
    assert len(problems) == 1 and problems[0].startswith("control olf-dev -> polaris:[8181]")


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [("yes\n", True), ("no\n", False), ("no - RBAC: denied\n", False), ("", None), ("Error", None)],
)
def test_can_i_fails_instead_of_reading_an_error_as_no(
    monkeypatch: pytest.MonkeyPatch, stdout: str, expected: bool | None
) -> None:
    monkeypatch.setattr(_network.k8s, "_kubectl", lambda *_a, **_k: stdout)
    cfg = SimpleNamespace(kube_context="kind-x", environ=None)
    if expected is None:
        with pytest.raises(E2EError, match="no answer"):
            _network._can_i(cfg, "system:serviceaccount:olf-dev:x", "list", "secrets")  # type: ignore[arg-type]
    else:
        assert _network._can_i(cfg, "system:serviceaccount:olf-dev:x", "list", "secrets") is expected  # type: ignore[arg-type]


def _grants(
    rules: list[dict],
    subject: tuple[str, str],
    kind: str = "Role",
    role: str = "r",
    bound_in: str | None = "olf-system",
) -> list[str]:
    binding = {
        "metadata": {"namespace": bound_in} if bound_in else {},
        "roleRef": {"kind": kind, "name": role},
        "subjects": [{"kind": "ServiceAccount", "namespace": subject[0], "name": subject[1]}],
    }
    return _network.grant_problems([binding], lambda *_: {"rules": rules}, [subject, ("olf-dev", "default")])


def _rule(resources: list[str], verbs: list[str], names: list[str] | None = None) -> dict:
    return {"resources": resources, "verbs": verbs, **({"resourceNames": names} if names else {})}


def test_create_secrets_and_replicasets_count() -> None:
    sa = ("olf-system", "worker")
    assert _grants([_rule(["secrets"], ["create"])], sa)
    assert _grants([_rule(["replicasets"], ["create"])], sa)
    assert _grants([_rule(["replicationcontrollers"], ["create"])], sa)


def test_exception_is_compared_by_tuple_not_name_prefix() -> None:
    risky = [_rule(["secrets"], ["get"])]
    assert not _grants(risky, ("olf-system", "traefik"), "ClusterRole", "traefik")
    assert _grants(risky, ("olf-system", "worker"), "ClusterRole", "traefik-evil")  # wrong subject
    assert _grants(risky, ("olf-system", "traefik"), "Role", "traefik")  # wrong kind
    assert _grants([_rule(["secrets", "deployments"], ["create"])], ("olf-system", "traefik"), "ClusterRole", "traefik")


def test_escalate_and_bind_probed_on_roles_and_clusterroles() -> None:
    denied = rbac_denials("olf-dev", "worker")
    for verb in ("escalate", "bind"):
        assert (verb, "roles", "-n", "olf-dev") in denied
        assert (verb, "clusterroles") in denied


def test_serviceaccount_groups_reach_every_olf_account() -> None:
    accounts = [("olf-system", "a"), ("olf-dev", "default"), ("other", "x")]
    binding = {"subjects": [{"kind": "Group", "name": "system:serviceaccounts"}]}
    assert _network._subjects(binding, accounts) == sorted(accounts)
    binding = {"subjects": [{"kind": "Group", "name": "system:serviceaccounts:olf-dev"}]}
    assert _network._subjects(binding, accounts) == [("olf-dev", "default")]


def test_a_secret_read_bound_to_every_authenticated_caller_is_reported() -> None:
    binding = {
        "metadata": {"namespace": "olf-system"},
        "roleRef": {"kind": "Role", "name": "r"},
        "subjects": [{"kind": "Group", "name": "system:authenticated"}],
    }
    role = {"rules": [_rule(["secrets"], ["get"])]}
    assert _network.grant_problems([binding], lambda *_: role, [("olf-dev", "default")])


def test_secret_pins_must_match_the_documented_names() -> None:
    sa = ("olf-system", "polaris-bootstrap")
    assert not _grants([_rule(["secrets"], ["create"]), _rule(["secrets"], ["get"], ["polaris-token-broker"])], sa)
    assert _grants([_rule(["secrets"], ["get"], ["postgresql"])], sa)
    # olf writes the principal Secrets now, so the token-key Job's Role may not name one.
    assert _grants([_rule(["secrets"], ["get"], ["polaris-dev-trino-creds"])], sa)
    assert _grants([_rule(["secrets"], ["get"], ["anything"])], ("olf-system", "worker"))


def test_the_seaweedfs_job_may_read_the_platform_api_keys_and_no_other_name() -> None:
    sa = ("olf-system", "seaweedfs-credentials")
    names = [
        "seaweedfs-s3-auth",
        "platform-api-log-reader-s3-creds",
        "platform-api-audit-writer-s3-creds",
        "platform-api-quality-reader-dev-s3-creds",
        "platform-api-files-s3-creds",
        "platform-api-alert-state-s3-creds",
        "log-collector-s3-creds",
        "alert-evaluator-s3-creds",
    ]
    assert not _grants([_rule(["secrets"], ["get"], names)], sa)
    assert _grants([_rule(["secrets"], ["get"], ["platform-api-other-creds"])], sa)


def test_the_superset_users_job_may_read_only_the_platform_api_superset_secrets() -> None:
    sa = ("olf-system", "platform-api-superset-users")
    names = ["platform-api-superset-dev", "platform-api-superset-prod"]
    assert not _grants([_rule(["secrets"], ["create"]), _rule(["secrets"], ["get"], names)], sa)
    # The same ServiceAccount's Role in a stage namespace, on the copy.
    assert not _grants([_rule(["secrets"], ["get", "patch"], ["platform-api-superset"])], sa)
    assert _grants([_rule(["secrets"], ["get"], ["superset-credentials"])], sa)


def test_the_gateway_key_job_may_read_only_its_own_stages_key() -> None:
    sa = ("olf-system", "query-gateway-key-dev")
    for name in ("olf-query-gateway-key-dev", "query-gateway-key"):
        assert not _grants([_rule(["secrets"], ["create"]), _rule(["secrets"], ["get"], [name])], sa)
    assert _grants([_rule(["secrets"], ["get"], ["olf-query-gateway-key-prod"])], sa)
    assert _grants([_rule(["secrets"], ["get"])], sa)


def test_service_accounts_cover_every_deployed_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(_cfg: object, argv: list[str], **_k: object) -> str:
        if argv[:2] == ["get", "namespace"]:
            names = argv[2 : argv.index("--ignore-not-found")]
            return "\n".join(f"namespace/{name}" for name in names if not name.startswith("olf-prod"))
        return json.dumps({"items": [{"metadata": {"name": f"sa-{argv[argv.index('-n') + 1]}"}}]})

    monkeypatch.setattr(_network, "kubectl", fake)
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector", environ={}
    )
    found = {ns for ns, _ in _network._service_accounts(cfg)}  # type: ignore[arg-type]
    assert "olf-uat" in found
    assert "olf-log-collector" in found  # the collector's ServiceAccount stays audited
    assert "olf-prod" not in found
    # The DuckDB engine's namespaces are audited too, but the negative-flow probes are not placed by them.
    assert {"olf-dev-query", "agent-sandbox-system"} <= found
    assert "olf-prod-query" not in found
    assert not {"olf-dev-query", "agent-sandbox-system"} & set(_network._olf_namespaces(cfg))  # type: ignore[arg-type]


def test_untrusted_namespace_is_deleted_and_awaited_before_create(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    inputs: list[str | None] = []

    def fake(_cfg: object, argv: list[str], **k: object) -> str:
        calls.append(argv)
        inputs.append(k.get("input_text"))  # type: ignore[arg-type]
        return ""

    def stop(*_a: object) -> None:
        raise RuntimeError("stop")

    monkeypatch.setattr(_network, "kubectl", fake)
    monkeypatch.setattr(_network, "_pod_ip", lambda *_a: "10.0.0.1")
    monkeypatch.setattr(_network, "workload_ports", lambda *_a: [80])
    monkeypatch.setattr(_network, "_probe_pod", stop)
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector", environ={}
    )
    with pytest.raises(RuntimeError):
        _network.check_negative_flows(cfg, FLOWS)  # type: ignore[arg-type]
    delete = next(i for i, c in enumerate(calls) if c[:3] == ["delete", "namespace", _network.UNTRUSTED_NAMESPACE])
    assert "--wait=false" not in calls[delete]
    assert calls[delete + 1] == ["create", "-f", "-"]
    created = json.loads(inputs[delete + 1] or "")
    assert created["metadata"] == {
        "name": _network.UNTRUSTED_NAMESPACE,
        "labels": {_network._PROBE_LABEL: "true"},
    }


def test_an_unlabelled_untrusted_namespace_is_not_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake(_cfg: object, argv: list[str], **_k: object) -> str:
        calls.append(argv)
        if argv[:3] == ["get", "namespace", _network.UNTRUSTED_NAMESPACE]:
            return json.dumps({"metadata": {"name": _network.UNTRUSTED_NAMESPACE}})
        return ""

    monkeypatch.setattr(_network, "kubectl", fake)
    monkeypatch.setattr(_network, "_pod_ip", lambda *_a: "10.0.0.1")
    monkeypatch.setattr(_network, "workload_ports", lambda *_a: [80])
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector", environ={}
    )
    with pytest.raises(_network.E2EError, match="will not delete"):
        _network.check_negative_flows(cfg, FLOWS)  # type: ignore[arg-type]
    assert not [c for c in calls if c[0] in {"delete", "create"} and _network.UNTRUSTED_NAMESPACE in c]


@pytest.mark.parametrize(("reached_from", "breach"), [({"olf-dev"}, False), ({"olf-dev", "olf-system"}, True)])
def test_a_shared_coordinator_is_open_to_a_stage_and_closed_to_the_platform_namespace(
    monkeypatch: pytest.MonkeyPatch, reached_from: set[str], breach: bool
) -> None:
    @contextlib.contextmanager
    def probe(_cfg: object, namespace: str, _labels: dict, _name: str) -> Iterator[str]:
        yield namespace

    def pod_ip(_cfg: object, namespace: str, labels: dict) -> str | None:
        return "10.0.0.9" if (namespace, labels) == ("olf-system", _network.TRINO_LABELS) else None

    monkeypatch.setattr(_network, "kubectl", lambda *_a, **_k: "")
    monkeypatch.setattr(_network, "_pod_ip", pod_ip)
    monkeypatch.setattr(_network, "_olf_namespaces", lambda _cfg: ["olf-system", "olf-dev"])
    monkeypatch.setattr(_network, "_probe_pod", probe)
    monkeypatch.setattr(_network, "_connect", lambda _c, namespace, *_a: 0 if namespace in reached_from else 28)
    monkeypatch.setattr(
        _network, "_connect_after_policy_lag", lambda _c, namespace, *_a: 0 if namespace in reached_from else 28
    )
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector", environ={}
    )
    if breach:
        with pytest.raises(_network.E2EError, match="trino@olf-system"):
            _network.check_negative_flows(cfg, FLOWS)  # type: ignore[arg-type]
    else:
        _network.check_negative_flows(cfg, FLOWS)  # type: ignore[arg-type]


def test_label_drift_flags_pods_missing_flow_labels() -> None:
    workloads = {"trino": {"app": "trino", "component": "coordinator"}}

    def pod(labels: dict[str, str]) -> dict:
        return {"metadata": {"labels": labels}}

    assert _network.label_drift(workloads, [pod({"app": "trino", "component": "worker"})])
    assert not _network.label_drift(workloads, [pod({"app": "trino", "component": "coordinator", "x": "y"})])
    assert not _network.label_drift(workloads, [])


def test_cert_manager_documented_grants_pass() -> None:
    cm = ("olf-system", "cert-manager")
    wh = ("olf-system", "cert-manager-webhook")
    pods = [_rule(["pods", "services"], ["create"])]
    assert not _grants(pods, cm, "ClusterRole", "cert-manager-controller-challenges")
    assert not _grants([_rule(["secrets"], ["create"])], wh, "Role", "cert-manager-webhook:dynamic-serving")


def test_no_flow_row_names_the_stage_coordinators_as_a_shared_workload() -> None:
    assert "trino" not in FLOWS["workloads"]
    assert "trino-credentials" not in FLOWS["workloads"]
    assert all("trino" not in str(row["to"].get("pods", {}).get("app.kubernetes.io/name")) for row in FLOWS["flows"])


def test_a_probe_cut_off_by_a_transient_api_error_is_run_again(monkeypatch: pytest.MonkeyPatch) -> None:
    errors = iter([E2EError("kubectl exec failed: Unable to connect to the server: dial tcp 10.0.0.9:443: timeout")])

    def run(_args: list[str], **_k: object) -> str:
        error = next(errors, None)
        if error:
            raise error
        return "tc=0.000000 rc=7"

    monkeypatch.setattr(stage_run, "_kubectl_adapter", lambda _env: SimpleNamespace(argv=lambda args, context: args))
    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(stage_run.time, "sleep", lambda _delay: None)
    cfg = SimpleNamespace(environ={}, kube_context="ctx")
    assert _network._connect(cfg, "olf-system", "p", "10.0.0.1", 8333) == 7  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("tc=0.002113 rc=28", 0),  # connected, then the server never answered (OVHcloud API server on plain HTTP)
        ("tc=0.000000 rc=28", 28),  # never connected: a drop
        ("tc=0.001500 rc=0", 0),  # a normal answer
    ],
)
def test_an_opened_connection_is_reached_even_if_the_server_stays_silent(
    monkeypatch: pytest.MonkeyPatch, output: str, expected: int
) -> None:
    monkeypatch.setattr(_network, "kubectl", lambda *_a, **_k: output)
    assert _network._connect(SimpleNamespace(), "olf-system", "p", "10.0.0.1", 443) == expected  # type: ignore[arg-type]


def test_a_positive_probe_that_times_out_once_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([28, 7])
    monkeypatch.setattr(_network, "_connect", lambda *_a: next(answers))
    monkeypatch.setattr(_network, "POLICY_LAG_RETRY_SECONDS", 0)
    assert _network._connect_after_policy_lag(SimpleNamespace(), "olf-system", "p", "10.0.0.1", 8333) == 7  # type: ignore[arg-type]


def test_a_positive_probe_that_times_out_twice_is_a_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_network, "_connect", lambda *_a: 28)
    monkeypatch.setattr(_network, "POLICY_LAG_RETRY_SECONDS", 0)
    assert _network._connect_after_policy_lag(SimpleNamespace(), "olf-system", "p", "10.0.0.1", 8333) == 28  # type: ignore[arg-type]


def test_a_labelled_probe_pod_has_a_controller_so_no_workload_adopts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake(_cfg: object, argv: list[str], **_k: object) -> str:
        calls.append(argv)
        return "ns-uid" if argv[:2] == ["get", "namespace"] else ""

    monkeypatch.setattr(_network, "kubectl", fake)
    monkeypatch.setattr(_network, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(
        _network.yaml, "safe_load", lambda _text: {"components": {"images": {"k8s_bootstrap": "busybox"}}}
    )
    cfg = SimpleNamespace(distribution_root=Path(__file__).parents[4], environ={})
    with _network._probe_pod(cfg, "olf-system", {"app.kubernetes.io/name": "log-collector"}, "p"):  # type: ignore[arg-type]
        pass
    run = next(c for c in calls if c[0] == "run")
    override = json.loads(next(a for a in run if a.startswith("--overrides=")).split("=", 1)[1])
    (owner,) = override["metadata"]["ownerReferences"]
    assert owner["controller"] is True
    assert (owner["kind"], owner["name"], owner["uid"]) == ("Namespace", "olf-system", "ns-uid")
    # Both overrides ride one --overrides flag: the owner reference must not drop the restricted context.
    assert override["spec"]["securityContext"]["runAsNonRoot"] is True
    assert override["spec"]["containers"][0]["name"] == "p"
    assert override["spec"]["containers"][0]["securityContext"]["allowPrivilegeEscalation"] is False
    # The merge patch replaces the generated container, so the probe must keep its own sleep.
    assert override["spec"]["containers"][0]["command"] == ["sleep", "600"]
    assert "--" not in run
    # The target lookup excludes this label, so a probe carrying a workload's labels is never picked as the workload.
    labels = next(a for a in run if a.startswith("--labels=")).split("=", 1)[1].split(",")
    assert {"app.kubernetes.io/name=log-collector", f"{_network._PROBE_LABEL}=true"} <= set(labels)


def test_a_negative_probe_retries_only_its_control_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    def connect(_cfg: object, _ns: str, _pod: str, _ip: str, port: int) -> int:
        attempts.append(port)
        return 28

    @contextlib.contextmanager
    def probe(*_a: object) -> Iterator[str]:
        yield "p"

    monkeypatch.setattr(_network, "kubectl", lambda *_a, **_k: "")
    monkeypatch.setattr(_network, "_connect", connect)
    monkeypatch.setattr(_network, "_probe_pod", probe)
    monkeypatch.setattr(_network, "_olf_namespaces", lambda _cfg: ["olf-dev", "olf-system"])
    monkeypatch.setattr(_network, "_pod_ip", lambda _cfg, ns, _labels: "10.0.0.1" if ns == "olf-system" else None)
    monkeypatch.setattr(_network, "POLICY_LAG_RETRY_SECONDS", 0)
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector", environ={}
    )
    with pytest.raises(E2EError, match="did not connect"):
        _network.check_negative_flows(cfg, FLOWS)  # type: ignore[arg-type]
    # postgresql:5432 is a stage-wide control, so the stage probe tries it twice; the outside and platform probes once.
    assert attempts.count(5432) == 4


def _with_a_stage_caller() -> dict:
    """The flow file plus a stage row to the ingress, for the allowed side of the check."""
    row = {
        "id": "F4",
        "from": {"scope": "stage", "pods": {"app": "superset"}},
        "to": {"scope": "shared", "pods": FLOWS["workloads"]["traefik"]},
        "ports": [8443, 8000],
    }
    return {**FLOWS, "flows": [*FLOWS["flows"], row]}


def test_no_stage_pod_reaches_the_ingress_and_only_superset_web_reaches_dex_from_a_stage() -> None:
    assert _network.ingress_callers(FLOWS) == ([], [8443, 8000])
    dex = FLOWS["workloads"]["dex"]
    sources = [
        source
        for row in FLOWS["flows"]
        if row["to"].get("pods") == dex
        for source in (row["from"] if isinstance(row["from"], list) else [row["from"]])
    ]
    assert [s for s in sources if s["scope"] == "stage"] == [{"scope": "stage", "pods": {"app": "superset"}}]


def test_named_stage_pods_are_probed_as_callers_and_run_pods_are_not_among_them() -> None:
    callers, ports = _network.ingress_callers(_with_a_stage_caller())
    assert callers == [{"app": "superset"}]
    assert ports == [8443, 8000]
    assert not any(labels.items() <= _network.RUN_POD_LABELS.items() for labels in callers)


def test_a_run_pod_reaching_the_ingress_is_a_breach_and_a_named_pod_that_cannot_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextlib.contextmanager
    def probe(_cfg: object, _ns: str, labels: dict[str, str], _name: str) -> Iterator[str]:
        yield "run" if labels == _network.RUN_POD_LABELS else "superset"

    monkeypatch.setattr(_network, "_probe_pod", probe)
    monkeypatch.setattr(_network, "_pod_ip", lambda *_a: "10.0.0.9")
    monkeypatch.setattr(_network, "POLICY_LAG_RETRY_SECONDS", 0)
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector", environ={}
    )
    named = _with_a_stage_caller()

    monkeypatch.setattr(_network, "_connect", lambda _c, _ns, pod, _ip, _port: 28 if pod == "run" else 0)
    _network.check_ingress_callers(cfg, named)  # type: ignore[arg-type]

    monkeypatch.setattr(_network, "_connect", lambda *_a: 0)
    with pytest.raises(E2EError, match=r"olf-dev\[app.kubernetes.io/component=run_worker\] -> traefik"):
        _network.check_ingress_callers(cfg, named)  # type: ignore[arg-type]

    monkeypatch.setattr(_network, "_connect", lambda *_a: 28)
    with pytest.raises(E2EError, match=r"control olf-dev\[app=superset\] -> traefik"):
        _network.check_ingress_callers(cfg, named)  # type: ignore[arg-type]

    # Without a stage caller a refusal is a drop, and a connect is still a breach.
    monkeypatch.setattr(_network, "_connect", lambda *_a: 7)
    _network.check_ingress_callers(cfg, FLOWS)  # type: ignore[arg-type]
    monkeypatch.setattr(_network, "_connect", lambda *_a: 0)
    with pytest.raises(E2EError, match=r"run_worker\] -> traefik"):
        _network.check_ingress_callers(cfg, FLOWS)  # type: ignore[arg-type]


def test_the_ingress_check_skips_a_stack_without_an_ingress(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_probe(*_a: object) -> None:
        pytest.fail("no probe without an ingress")

    monkeypatch.setattr(_network, "_pod_ip", lambda *_a: None)
    monkeypatch.setattr(_network, "_probe_pod", no_probe)
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector"
    )
    _network.check_ingress_callers(cfg, FLOWS)  # type: ignore[arg-type]


def test_the_agent_sandbox_controller_may_run_pods_in_the_query_namespaces_only() -> None:
    sa = ("agent-sandbox-system", "agent-sandbox-controller")
    role = ("ClusterRole", "agent-sandbox-controller")
    resources = ["persistentvolumeclaims", "pods", "services"]
    verbs = ["create", "delete", "get", "list", "patch", "update", "watch"]
    for namespace in ("olf-dev-query", "olf-prod-query"):
        assert not _grants([_rule(resources, verbs)], sa, *role, namespace)
    # The release manifest's own cluster-wide binding (None), the controller's namespace, and any other.
    for elsewhere in (None, "agent-sandbox-system", "olf-dev", "olf-system", "kube-system"):
        assert _grants([_rule(resources, verbs)], sa, *role, elsewhere)
    assert _grants([_rule([*resources, "secrets"], verbs)], sa, *role, "olf-dev-query")
    assert _grants([_rule(resources, verbs)], sa, "ClusterRole", "another", "olf-dev-query")
    # The same account name in another namespace, and another account of the controller's.
    for other in (("olf-system", "agent-sandbox-controller"), ("agent-sandbox-system", "another")):
        assert _grants([_rule(resources, verbs)], other, *role, "olf-dev-query")


def test_the_agent_sandbox_controller_changes_nothing_outside_the_query_namespaces() -> None:
    sa = ("agent-sandbox-system", "agent-sandbox-controller")
    role = ("ClusterRole", "agent-sandbox-controller-extensions")
    # Neither rule creates a workload, so the general check would let both through.
    for rule in (_rule(["pods"], ["patch", "update"]), _rule(["networkpolicies"], ["delete"])):
        assert not _grants([rule], sa, *role, "olf-dev-query")
        assert _grants([rule], sa, *role, None)
    assert not _grants([_rule(["leases", "events"], ["create"])], sa, "Role", "r", "agent-sandbox-system")
    # The general check still applies there.
    assert _grants([_rule(["secrets"], ["get"])], sa, "Role", "r", "agent-sandbox-system")


def test_dagster_may_only_create_secrets() -> None:
    sa, role = ("olf-dev", "dagster"), "dagster-floe-profile-secret"
    assert not _grants([_rule(["secrets"], ["create"])], sa, "Role", role)
    assert _grants([_rule(["secrets"], ["get"])], sa, "Role", role)
    assert _grants([_rule(["secrets"], ["create", "delete"])], sa, "Role", role)


def test_an_api_server_refusal_proves_the_flow_without_marking_a_workload_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextlib.contextmanager
    def probe(_cfg: object, _namespace: str, _labels: dict, _name: str) -> Iterator[str]:
        yield "pod"

    document = {"workloads": {"polaris": {"a": "b"}}}
    api = {"scope": "apiserver"}
    monkeypatch.setattr(_network, "_probe_pod", probe)
    monkeypatch.setattr(_network, "_apiserver", lambda _cfg: "10.0.0.2")
    monkeypatch.setattr(_network, "positive_probes", lambda _doc: [("stage", {}, api, 6443)])
    cfg = SimpleNamespace(namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log")
    monkeypatch.setattr(_network, "_connect_after_policy_lag", lambda *_a: 7)
    assert _network.check_positive_flows(cfg, document) == set()  # type: ignore[arg-type]
    monkeypatch.setattr(_network, "_connect_after_policy_lag", lambda *_a: 28)
    with pytest.raises(E2EError, match="blocked"):
        _network.check_positive_flows(cfg, document)  # type: ignore[arg-type]


def test_pod_ip_never_selects_a_probe_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(_network, "kubectl", lambda _cfg, argv, **_k: seen.append(argv) or "10.0.0.5")
    cfg = SimpleNamespace()
    assert _network._pod_ip(cfg, "olf-system", {"app": "openmetadata"}) == "10.0.0.5"  # type: ignore[arg-type]
    assert seen[0][seen[0].index("-l") + 1] == f"app=openmetadata,!{_network._PROBE_LABEL}"


def test_with_no_coordinator_anywhere_the_negative_flows_probe_no_trino(monkeypatch: pytest.MonkeyPatch) -> None:
    connected: list[str] = []

    @contextlib.contextmanager
    def probe(_cfg: object, namespace: str, _labels: dict, _name: str) -> Iterator[str]:
        yield namespace

    def connect(_cfg: object, namespace: str, _pod: str, ip: str, _port: int) -> int:
        connected.append(ip)
        return 0 if namespace == "olf-dev" else 28

    monkeypatch.setattr(_network, "kubectl", lambda *_a, **_k: "")
    monkeypatch.setattr(
        _network, "_pod_ip", lambda _cfg, _ns, labels: None if labels == _network.TRINO_LABELS else "10.0.0.1"
    )
    monkeypatch.setattr(_network, "_olf_namespaces", lambda _cfg: ["olf-system", "olf-dev"])
    monkeypatch.setattr(_network, "_probe_pod", probe)
    monkeypatch.setattr(_network, "workload_ports", lambda _document, _workload: [1234])
    monkeypatch.setattr(_network, "stage_wide", lambda _document: {(w, 1234) for w in _network.PROTECTED})
    monkeypatch.setattr(_network, "_connect", connect)
    monkeypatch.setattr(_network, "_connect_after_policy_lag", connect)
    cfg = SimpleNamespace(
        namespace="olf-dev", platform_namespace="olf-system", log_collector_namespace="olf-log-collector", environ={}
    )

    _network.check_negative_flows(cfg, FLOWS)  # type: ignore[arg-type]

    assert set(connected) == {"10.0.0.1"}


@pytest.mark.parametrize(
    ("enabled", "dropped"), [(False, {"F45", "F46", "F47", "F48", "F49", "F50", "F51"}), (True, set())]
)
def test_the_flow_checks_see_the_metrics_rows_only_with_metrics_on(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, dropped: set[str]
) -> None:
    contracts = {"shared": {"observability": {"metrics": {"enabled": enabled}}}}
    seen: list[dict] = []
    monkeypatch.setattr(_network, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    monkeypatch.setattr(_network, "load_flows", lambda _cfg: FLOWS)
    monkeypatch.setattr(_network, "check_positive_flows", lambda _cfg, document: seen.append(document) or set())
    monkeypatch.setattr(_network, "check_negative_flows", lambda _cfg, document, _served: seen.append(document))
    monkeypatch.setattr(_network, "check_ingress_callers", lambda _cfg, document: seen.append(document))
    for name in ("check_apiserver_flows", "check_webhook_flow", "check_kubelet_flow"):
        monkeypatch.setattr(_network, name, lambda _cfg, document: seen.append(document))
    monkeypatch.setattr(_network, "check_rbac", lambda _cfg: None)

    _network.check_network_and_rbac(None)  # type: ignore[arg-type]

    assert len(seen) == 6
    for document in seen:
        assert document["flows"] == [row for row in FLOWS["flows"] if row["id"] not in dropped]


class Probe(NamedTuple):
    name: str
    namespace: str
    labels: dict[str, str]  # without the label every probe carries
    node: str | None


class FakeCluster:
    """A kubectl that answers the F20, F21 and F47 probes; `rcs` gives curl's exit code per (probe, ip, port)."""

    API = [("10.0.0.2", 6443), ("10.96.0.1", 443)]

    def __init__(
        self,
        rcs: Callable[[Probe, str, int], int],
        policies: set[str] | None = None,
        pods: bool = True,
        webhook: str = "validates",
        nodes: tuple[str, ...] = ("node-a", "node-b"),
    ) -> None:
        self.rcs, self.policies, self.pods, self.webhook, self.nodes = rcs, policies, pods, webhook, nodes
        self.probes: list[Probe] = []
        self.connects: list[tuple[str, str, int]] = []
        self.dry_runs: list[list[str]] = []

    def __call__(self, _cfg: object, argv: list[str], input_text: str | None = None, **_k: object) -> str:
        if argv[0] == "run":
            flags = dict(arg.split("=", 1) for arg in argv if arg.startswith("--"))
            labels = dict(pair.split("=", 1) for pair in flags["--labels"].split(","))
            del labels[_network._PROBE_LABEL]
            node = json.loads(flags["--overrides"])["spec"].get("nodeName")
            self.probes.append(Probe(argv[1], argv[argv.index("-n") + 1], labels, node))
        if argv[0] == "exec":
            pod = argv[3]
            ip, port = argv[-1].split("http://")[1].split("/")[0].split(":")
            self.connects.append((pod, ip, int(port)))
            rc = self.rcs(next(p for p in self.probes if p.name == pod), ip, int(port))
            return f"tc={0.001 if rc == 0 else 0.0} rc={rc}"
        if argv[0] == "create":
            self.dry_runs.append(argv)
            names = json.loads(input_text or "")["spec"]["dnsNames"]
            if self.webhook == "unreachable":
                raise E2EError("failed calling webhook: context deadline exceeded")
            if not names and self.webhook == "validates":
                raise E2EError(f"{_network.WEBHOOK_DENIED}: spec: Invalid value")
        if argv[:2] == ["get", "networkpolicy"]:
            return argv[2] if self.policies is None or argv[2] in self.policies else ""
        if argv[:2] == ["get", "endpoints"]:
            if argv[-1] == "json":
                return json.dumps({"subsets": [{"addresses": [{"ip": "10.0.0.2"}]}]})
            return "6443"
        if argv[:2] == ["get", "service"]:
            return "10.96.0.1" if "clusterIP" in argv[-1] else "443"
        if argv[:2] == ["get", "pod"]:
            if argv[-1] == "jsonpath={.spec.nodeName}":
                return "node-a"
            return "10.244.0.7" if self.pods else ""
        if argv[:2] == ["get", "nodes"]:
            items = [
                {"metadata": {"name": n}, "status": {"addresses": [{"type": "InternalIP", "address": f"ip-{n}"}]}}
                for n in self.nodes
            ]
            return json.dumps({"items": items})
        return ""


def _run_check(monkeypatch: pytest.MonkeyPatch, check: Callable, fake: FakeCluster) -> None:
    monkeypatch.setattr(_network, "kubectl", fake)
    monkeypatch.setattr(_network, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(_network, "POLICY_LAG_RETRY_SECONDS", 0)
    cfg = SimpleNamespace(
        namespace="olf-dev",
        platform_namespace="olf-system",
        log_collector_namespace="olf-log-collector",
        distribution_root=Path(__file__).parents[4],
    )
    check(cfg, FLOWS)


UNLISTED_LABELS = {"openlakeforge.io/job": "catalog-metastore-bootstrap"}


def _unlisted(probe: Probe) -> bool:
    """What a NetworkPolicy would refuse: by namespace and labels, never by the probe's name."""
    return probe.namespace == "olf-system" and probe.labels in (UNLISTED_LABELS, {})


def _denies(cluster_rc: int) -> Callable[[Probe, str, int], int]:
    return lambda probe, _ip, _port: cluster_rc if _unlisted(probe) else 0


@pytest.mark.parametrize("refused", [7, 28])
def test_every_f20_source_reaches_both_api_server_addresses_and_the_unlisted_pod_neither(
    monkeypatch: pytest.MonkeyPatch, refused: int
) -> None:
    fake = FakeCluster(_denies(refused))
    _run_check(monkeypatch, _network.check_apiserver_flows, fake)

    namespaces = {"stage": "olf-dev", "shared": "olf-system", "query": "olf-dev-query"}
    rows = [row["from"] for row in FLOWS["flows"] if row["id"] == "F20"]
    listed = [source for sources in rows for source in (sources if isinstance(sources, list) else [sources])]
    expected = [(namespaces[source["scope"]], source.get("pods", {})) for source in listed]
    assert [(p.namespace, p.labels) for p in fake.probes] == [*expected, ("olf-system", UNLISTED_LABELS)]
    for probe in fake.probes:
        assert {(ip, port) for who, ip, port in fake.connects if who == probe.name} == set(FakeCluster.API)


@pytest.mark.parametrize(
    ("rcs", "message"),
    [
        (lambda *_a: 0, "catalog-metastore-bootstrap.*was not dropped"),  # the unlisted pod gets through
        (lambda *_a: 28, "did not connect"),  # the listed sources are blocked too
        (_denies(6), "was not dropped"),  # a broken probe
        (lambda *_a: 7, "was not dropped"),  # refused everywhere: a refusal proves nothing
    ],
)
def test_f20_fails_on_an_open_neighbour_and_on_a_probe_that_proves_nothing(
    monkeypatch: pytest.MonkeyPatch, rcs: Callable[[Probe, str, int], int], message: str
) -> None:
    with pytest.raises(E2EError, match=message):
        _run_check(monkeypatch, _network.check_apiserver_flows, FakeCluster(rcs))


def test_f20_skips_a_source_that_is_not_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCluster(_denies(28), policies={"olf-flows"})
    _run_check(monkeypatch, _network.check_apiserver_flows, fake)
    assert len(fake.probes) == 2  # the stage source and the unlisted pod


def test_f21_has_the_api_server_call_the_webhook_without_persisting_anything(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeCluster(_denies(28))
    _run_check(monkeypatch, _network.check_webhook_flow, fake)
    assert fake.dry_runs and all("--dry-run=server" in argv for argv in fake.dry_runs)
    assert [(ip, port) for _, ip, port in fake.connects] == [("10.244.0.7", 10250)]


@pytest.mark.parametrize(
    ("webhook", "rc", "message"),
    [
        ("unreachable", 28, "could not have a Certificate validated"),
        ("accepts-anything", 28, "not rejected by the webhook"),
        ("validates", 0, "was not dropped"),
        ("validates", 6, "was not dropped"),
    ],
)
def test_f21_fails_on_a_silent_webhook_and_on_an_open_or_broken_neighbour(
    monkeypatch: pytest.MonkeyPatch, webhook: str, rc: int, message: str
) -> None:
    with pytest.raises(E2EError, match=message):
        _run_check(monkeypatch, _network.check_webhook_flow, FakeCluster(_denies(rc), webhook=webhook))


@pytest.mark.parametrize(("nodes", "target"), [(("node-a", "node-b"), "ip-node-b"), (("node-a",), "ip-node-a")])
def test_f47_probes_another_node_where_there_is_one(
    monkeypatch: pytest.MonkeyPatch, nodes: tuple[str, ...], target: str
) -> None:
    fake = FakeCluster(_denies(7), nodes=nodes)
    _run_check(monkeypatch, _network.check_kubelet_flow, fake)
    assert [(ip, port) for _, ip, port in fake.connects] == [(target, 10250), (target, 10250)]
    allowed, refused = fake.probes
    assert (allowed.namespace, allowed.labels) == ("olf-system", FLOWS["workloads"]["prometheus"])
    assert (refused.namespace, refused.labels, refused.node) == ("olf-system", UNLISTED_LABELS, "node-a")


@pytest.mark.parametrize(
    ("rcs", "message"),
    [
        (lambda *_a: 0, "was not dropped"),
        (lambda *_a: 28, "F47 is blocked"),
        (lambda *_a: 7, "F47 is blocked"),
        (_denies(6), "was not dropped"),
    ],
)
def test_f47_fails_on_an_open_neighbour_and_on_a_probe_that_proves_nothing(
    monkeypatch: pytest.MonkeyPatch, rcs: Callable[[Probe, str, int], int], message: str
) -> None:
    with pytest.raises(E2EError, match=message):
        _run_check(monkeypatch, _network.check_kubelet_flow, FakeCluster(rcs))


@pytest.mark.parametrize("check", [_network.check_webhook_flow, _network.check_kubelet_flow])
def test_f21_and_f47_skip_a_workload_that_is_not_deployed(monkeypatch: pytest.MonkeyPatch, check: Callable) -> None:
    fake = FakeCluster(_denies(28), pods=False)
    _run_check(monkeypatch, check, fake)
    assert not fake.probes and not fake.dry_runs


@pytest.mark.parametrize("check", [_network.check_apiserver_flows, _network.check_kubelet_flow])
@pytest.mark.parametrize("opens", [1, 2])
def test_a_refusal_by_the_probes_own_policy_gets_one_more_try_when_it_opens(
    monkeypatch: pytest.MonkeyPatch, check: Callable, opens: int
) -> None:
    seen: dict[tuple[str, str, int], int] = {}

    def rcs(probe: Probe, ip: str, port: int) -> int:
        key = (probe.name, ip, port)
        seen[key] = seen.get(key, 0) + 1
        return 28 if _unlisted(probe) and seen[key] > opens else 0

    if opens == 1:
        _run_check(monkeypatch, check, FakeCluster(rcs))
    else:
        with pytest.raises(E2EError, match="was not dropped"):
            _run_check(monkeypatch, check, FakeCluster(rcs))


def test_the_webhooks_denial_reaches_the_error_through_the_real_kubectl_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    stderr = f'Error from server: error when creating "STDIN": {_network.WEBHOOK_DENIED}: spec: Invalid value'
    monkeypatch.setattr(stage_run, "_kubectl_adapter", lambda _env: SimpleNamespace(argv=lambda args, context: args))
    monkeypatch.setattr(stage_run.ProcessRunner, "run", lambda _self, args, **_k: CommandResult(args, 1, "", stderr, 0))
    cfg = SimpleNamespace(environ={}, kube_context="ctx", platform_namespace="olf-system")
    assert _network.WEBHOOK_DENIED in (_network._dry_run_certificate(cfg, []) or "")  # type: ignore[arg-type]
