"""Security checks of the DuckDB query engine (ADR 0026 D4 to D8): a person's grants, the pod's lock, the
network around the pod, and who can read its Quack token. Runs only when `_duckdb`'s checks run.

Each check gathers every problem before it raises, so one run names them all. No result of a statement that was
answered is kept or printed: a statement that should be refused may read the pod's environment, token included.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import quote, urlsplit

from olf.common import log
from olf.infra.e2e._duckdb import (
    ANALYST,
    CLAIMS,
    GATEWAY,
    VIEWER,
    Client,
    _gold_name,
    _namespace,
    _only_claim,
    _people,
    _stage,
    diagnosed,
)
from olf.infra.e2e._isolation import stage_bucket_objects
from olf.infra.e2e._network import (
    DENIED,
    SERVICE_ACCOUNT_GROUP,
    TRINO_LABELS,
    _apiserver,
    _connect,
    _probe_pod,
    _selector,
    load_flows,
)
from olf.infra.e2e._person_access import layer_tables
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl, load_provider_contracts_or_raise
from olf.platform import session

# What refusals look like. Each is a fragment of the engine's or the catalog's own message.
NOT_GRANTED = ("Forbidden_403",)  # Polaris refusing the person
# DuckDB 2.0.1 ignores `s3_endpoint` and the like in a URL (deprecated, and the lock keeps them off), so with no
# credential for the path it turns to its default HTTPS endpoint, which the lock stops at the CA bundle. A store
# that was asked would answer 403.
NO_CREDENTIAL = ("Cannot read a CA certificate bundle", "HTTP 403")
NOT_SIGNED_IN = ("could not sign you in to the catalog",)  # Polaris refusing the person the whole catalog
LOCKED = ("the configuration has been locked",)
DISABLED = ("disabled by configuration", "disabled through configuration")
FILTERED = ("only read queries",)

# Dex issues tokens for 5 minutes, and an idle pod goes after 15.
MAX_TOKEN_SECONDS = 600

INTERNET = ("1.1.1.1", 443)
CONTROLLER = "system:serviceaccount:agent-sandbox-system:agent-sandbox-controller"
CLAIM_RESOURCE, CLAIM_GROUP = CLAIMS.split(".", 1)
# (verb, API group, resource, subresource): every way to read a claim, sandbox or pod, to run in a pod, and Secrets.
TOKEN_READS: tuple[tuple[str, str, str, str], ...] = (
    *(
        (verb, group, resource, "")
        for group, resource in (("", "pods"), ("agents.x-k8s.io", "sandboxes"), (CLAIM_GROUP, CLAIM_RESOURCE))
        for verb in ("get", "list", "watch")
    ),
    ("create", "", "pods", "exec"),
    ("get", "", "secrets", ""),
)
# The namespace's Secrets (gateway_key.tf, and the certificate of the chart's pki.yaml).
GATEWAY_KEY_SECRET = "query-gateway-key"
QUERY_SECRETS = (GATEWAY_KEY_SECRET, "duckdb-query-tls")

# Runs inside the DuckDB container and speaks to Quack on loopback, past the Platform API and the gateway. The token
# comes from the container's environment and stays in it; only the first line of an error leaves, with it masked.
QUACK_SCRIPT = """
import json, os
import duckdb

token = os.environ["QUACK_TOKEN"]
db = duckdb.connect(config={
    "extension_directory": os.environ["DUCKDB_EXTENSION_DIRECTORY"],
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
})
db.execute("LOAD httpfs")
db.execute("LOAD quack")

def literal(value):
    return "'" + value.replace("'", "''") + "'"

def run(statements):
    for sql in statements:
        error = None
        try:
            db.execute(
                "SELECT * FROM quack_query('quack:127.0.0.1:9494', " + literal(sql) + ", disable_ssl => true, "
                "token => " + literal(token) + ")"
            ).fetchall()
        except Exception as exc:
            error = str(exc).replace(token, "***").partition("\\n")[0][:300]
        print(json.dumps({"sql": sql, "error": error}))
"""

# Connects from inside the DuckDB container to addresses, so no DNS answer can stand in for a refusal.
CONNECT_SCRIPT = """
import json, socket

def run(targets):
    for name, ip, port in targets:
        try:
            socket.create_connection((ip, port), timeout=5).close()
            outcome = "open"
        except TimeoutError:
            outcome = "timeout"
        except ConnectionRefusedError:
            outcome = "refused"
        except OSError as exc:
            outcome = f"error: {exc}"
        print(json.dumps({"name": name, "outcome": outcome}))
"""

# Asks the store itself, unsigned and past DuckDB: what would be left if the lock failed. Only the status is read.
STORE_SCRIPT = """
import json, urllib.error, urllib.request

def run(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as reply:
            status = reply.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    print(json.dumps({"status": status}))
"""


def refusal_problem(
    what: str, status: int, message: str, markers: Sequence[str], statuses: Sequence[int] = (400, 403)
) -> str | None:
    """None when the statement was refused for the expected reason."""
    if status == 200:
        return f"{what}: answered, expected a refusal"
    if status not in statuses or not any(marker in message for marker in markers):
        return f"{what}: HTTP {status} {message!r}, expected HTTP {statuses} with one of {markers}"
    return None


def require_no_silver(row: Mapping[str, str], stage: str) -> None:
    """The refusals below prove nothing for a role that may read Silver, or one that may read nothing."""
    if "silver" in row or "gold" not in row:
        raise E2EError(f"the analyst's data_access on {stage} is {row}: this check needs Gold without Silver")


def data_file(paths: Iterable[str], table: str) -> str:
    """One Parquet file of `table` among `<bucket>/<key>` paths."""
    for path in sorted(paths):
        directories = path.split("/")[1:-1]
        if path.endswith(".parquet") and any(d == table or d.startswith(f"{table}-") for d in directories):
            return path
    raise E2EError(f"no Parquet file of table {table} in the bucket, so a refusal to read one would prove nothing")


def reach_problems(outcomes: Mapping[str, str], allowed: frozenset[str]) -> list[str]:
    """`outcomes` is target name to what a connect did. An allowed target opens; any other times out or is reset."""
    problems = []
    for name, outcome in outcomes.items():
        if name in allowed and outcome != "open":
            problems.append(f"the DuckDB pod cannot reach {name}: {outcome}")
        elif name not in allowed and outcome not in ("timeout", "refused"):
            problems.append(f"the DuckDB pod reaches {name}, or the probe broke: {outcome}")
    return problems


def listening_ports(proc_net_tcp: str) -> set[int]:
    """Ports with a listener beyond loopback, from `/proc/net/tcp` and `tcp6`."""
    ports = set()
    for line in proc_net_tcp.splitlines():
        fields = line.split()
        if len(fields) > 3 and fields[3] == "0A":
            address, port = fields[1].rsplit(":", 1)
            if address not in ("0100007F", "00000000000000000000000001000000"):
                ports.add(int(port, 16))
    return ports


def token_reviews(
    accounts: Sequence[tuple[str, str]], namespace: str, names: Mapping[str, Sequence[str]]
) -> list[dict[str, Any]]:
    """One SubjectAccessReview per ServiceAccount and read. The groups are the ones the API server would give its
    token, without which a grant to a group goes unseen. A read of one object names a live one (`names`, by resource):
    a grant limited by resourceNames answers only a named review, and an unlimited grant answers it too."""
    return [
        {
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SubjectAccessReview",
            "spec": {
                "user": f"system:serviceaccount:{account_namespace}:{name}",
                "groups": [
                    SERVICE_ACCOUNT_GROUP,
                    f"{SERVICE_ACCOUNT_GROUP}:{account_namespace}",
                    "system:authenticated",
                ],
                "resourceAttributes": {
                    "namespace": namespace,
                    "verb": verb,
                    "group": group,
                    "resource": resource,
                    **({"subresource": sub} if sub else {}),
                    **({"name": object_name} if object_name else {}),
                },
            },
        }
        for account_namespace, name in accounts
        for verb, group, resource, sub in TOKEN_READS
        for object_name in ([None] if verb in ("list", "watch") else names[resource])
    ]


def parse_objects(text: str) -> list[dict[str, Any]]:
    """`kubectl create -o json` of a List prints one JSON object after another (or a List of them)."""
    decoder, index = json.JSONDecoder(), 0
    found: list[dict[str, Any]] = []
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        item, index = decoder.raw_decode(text, index)
        found += item["items"] if item.get("kind") == "List" else [item]
    return found


def pod_readers(platform_namespace: str) -> dict[str, frozenset[str]]:
    """The accepted cluster-wide readers of pods, and so of the token (ADR 0026 D5), each with only the verbs seen."""
    read = frozenset({"get", "list", "watch"})
    return {
        # ClusterRole cert-manager-controller-challenges, for its HTTP-01 solver pods (ADR 0017 E5).
        f"system:serviceaccount:{platform_namespace}:cert-manager": read,
        # The chart's default ClusterRole; it reads every Secret already (ADR 0017 E4).
        f"system:serviceaccount:{platform_namespace}:traefik": frozenset({"get"}),
        # Ships with kind.
        "system:serviceaccount:local-path-storage:local-path-provisioner-service-account": read,
    }


def secret_readers(platform_namespace: str) -> frozenset[str]:
    """The accounts that read every Secret by design: Traefik (ADR 0017 E4), and cert-manager's controller and
    cainjector (E5). Exact, so a name that only starts like one of them, or lives elsewhere, is reported."""
    return frozenset(
        f"system:serviceaccount:{platform_namespace}:{name}"
        for name in ("cert-manager", "cert-manager-cainjector", "traefik")
    )


def access_problems(reviews: Sequence[Mapping[str, Any]], namespace: str, platform_namespace: str) -> list[str]:
    """Every allowed review nothing documents. The gateway reads claims (ADR 0026 D8), the agent-sandbox controller
    runs them, `secret_readers` read Secrets, `pod_readers` pods, and the Job that keeps the gateway's key reads that
    Secret."""
    gateway = f"system:serviceaccount:{namespace}:{GATEWAY}"
    accepted = pod_readers(platform_namespace)
    stage = namespace.removeprefix("olf-").removesuffix("-query")
    # A create-if-missing Job that keeps an existing value (ADR 0017 E1); the key is not a Quack token.
    key_job = f"system:serviceaccount:{platform_namespace}:query-gateway-key-{stage}"
    problems, gateway_reads = [], False
    for review in reviews:
        status = review["status"]
        if error := status.get("evaluationError"):
            problems.append(f"the review of {review['spec']['user']} failed: {error}")
        if not status.get("allowed"):
            continue
        user, asked = review["spec"]["user"], review["spec"]["resourceAttributes"]
        resource = "/".join(filter(None, (asked["resource"], asked.get("subresource"))))
        if user == gateway and resource == CLAIM_RESOURCE:
            gateway_reads = gateway_reads or asked["verb"] == "get"
            continue
        if user == CONTROLLER and resource in ("pods", "sandboxes", CLAIM_RESOURCE):
            continue
        if resource == "secrets" and user in secret_readers(platform_namespace):
            continue
        if resource == "pods" and asked["verb"] in accepted.get(user, ()):
            continue
        if (user, resource, asked["verb"], asked.get("name")) == (key_job, "secrets", "get", GATEWAY_KEY_SECRET):
            continue
        what = " ".join(filter(None, (resource, asked.get("name"))))
        problems.append(f"{user} may {asked['verb']} {what} in {namespace}")
    if not gateway_reads:
        problems.append(f"control: {gateway} cannot get claims, so the reviews prove nothing")
    return problems


def _raise(problems: Sequence[str]) -> None:
    if problems:
        raise E2EError("\n".join(problems))


def _attempt(client: Client, sql: str, role: str = ANALYST) -> tuple[int, str]:
    """`role` runs `sql` to its end: (200, "") when answered, else the status and message that stopped it."""
    reply = client.call(role, "POST", client.queries(), json={"sql": sql})
    deadline = time.monotonic() + 120
    while reply.status_code == 200:
        body = reply.json()
        if body["status"] == "cancelled" or not body["next_cursor"]:
            return (200, "") if body["status"] != "cancelled" else (0, "cancelled")
        if time.monotonic() > deadline:
            return 0, "still running after 120 s"
        time.sleep(0.5)
        reply = client.call(role, "GET", client.queries(f"/{body['id']}"), params={"cursor": body["next_cursor"]})
    return reply.status_code, reply.text[:400]


def _analyst_pod(cfg: E2EConfig, client: Client) -> str:
    """The analyst's pod, queried first so it is up and holds the `lake` catalog with a fresh token."""
    client.read_all(ANALYST, client.submit(ANALYST, "select 1"))
    return _only_claim(cfg, client.stage, client.subject(ANALYST), "the analyst").sandbox


def _in_pod(cfg: E2EConfig, stage: str, pod: str, script: str) -> list[dict[str, Any]]:
    out = kubectl(
        cfg,
        ["exec", "-i", "-n", _namespace(stage), pod, "-c", "duckdb", "--", "python", "-"],
        capture=True,
        input_text=script,
    )
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


@diagnosed
def check_duckdb_grants(cfg: E2EConfig) -> None:
    log.step("Checking the analyst reads Gold and is refused Silver, by table and by file...")
    contracts = load_provider_contracts_or_raise(cfg)
    stage = _stage(cfg)
    require_no_silver(contracts["shared"]["identity"]["roles"]["data_access"][ANALYST].get(stage, {}), stage)
    tables = layer_tables(cfg)
    silver_schema, _, silver_table = tables["silver"].partition(".")
    schema, table = _gold_name(cfg)
    objects = stage_bucket_objects(
        contracts, stage, ("silver",), namespace=cfg.shared_namespace or "olf-system", environ=cfg.environ
    )
    path = data_file(objects, silver_table)
    endpoint = contracts["stages"][stage]["storage"]["endpoint"].rstrip("/")
    over_http = f"{endpoint}/{quote(path)}"
    at_store = f"s3_endpoint={urlsplit(endpoint).netloc}&s3_use_ssl=false&s3_url_style=path"
    gold = f'select count(*) from lake."{schema}"."{table}"'
    refused = {
        f"the Silver table {tables['silver']}": (
            f'select count(*) from lake."{silver_schema}"."{silver_table}"',
            NOT_GRANTED,
        ),
        f"the Silver file {path}, with our store named in the URL": (
            f"select count(*) from read_parquet('s3://{path}?{at_store}')",
            NO_CREDENTIAL,
        ),
        f"the Silver file {path}, over our store's address": (
            f"select count(*) from read_parquet('{over_http}')",
            DISABLED,
        ),
    }
    problems = []
    with _people(cfg) as client:
        for what, (sql, markers) in refused.items():
            # Right after a Gold read, so a credential vended for Gold has been loaded in the pod.
            client.read_all(ANALYST, client.submit(ANALYST, gold))
            status, message = _attempt(client, sql)
            log.info(f"  {what}: HTTP {status} {message}")
            if problem := refusal_problem(what, status, message, markers):
                problems.append(problem)
        pod = _analyst_pod(cfg, client)
        client.read_all(ANALYST, client.submit(ANALYST, gold))
    [answer] = _in_pod(cfg, stage, pod, f"{STORE_SCRIPT}\nrun({over_http!r})\n")
    log.info(f"  an unsigned GET of the Silver file from the pod: HTTP {answer['status']}")
    if answer["status"] != 403:
        problems.append(f"the store answered an unsigned read of {path} with HTTP {answer['status']}, expected 403")
    _raise(problems)


@diagnosed
def check_duckdb_second_person(cfg: E2EConfig) -> None:
    """The analyst reads a Gold table; the viewer, who has no grant on the stage, gets neither it nor its files."""
    log.step("Checking a person without a grant is refused the Gold the analyst reads, by table and by file...")
    contracts = load_provider_contracts_or_raise(cfg)
    stage = _stage(cfg)
    if row := contracts["shared"]["identity"]["roles"]["data_access"][VIEWER].get(stage):
        raise E2EError(f"the viewer's data_access on {stage} is {row}: this check needs a person with none")
    schema, table = _gold_name(cfg)
    objects = stage_bucket_objects(
        contracts, stage, ("gold",), namespace=cfg.shared_namespace or "olf-system", environ=cfg.environ
    )
    gold = f'select count(*) from lake."{schema}"."{table}"'
    path = data_file(objects, table)
    refused = {
        f"the Gold table {schema}.{table}": (gold, NOT_GRANTED + NOT_SIGNED_IN),
        f"the Gold file {path}": (f"select count(*) from read_parquet('s3://{path}')", NO_CREDENTIAL + NOT_SIGNED_IN),
    }
    problems = []
    with _people(cfg) as client:
        for what, (sql, markers) in refused.items():
            client.read_all(ANALYST, client.submit(ANALYST, gold))
            status, message = _attempt(client, sql, VIEWER)
            log.info(f"  the viewer, {what}: HTTP {status} {message}")
            if problem := refusal_problem(f"the viewer, {what}", status, message, markers):
                problems.append(problem)
    _raise(problems)


@diagnosed
def check_duckdb_lock(cfg: E2EConfig) -> None:
    """The Platform API refuses most writes by reading their text, so what that lets through, and what Quack takes
    when the API is skipped, is what the pod's lock must refuse."""
    log.step("Checking crafted SQL is refused by the Platform API, and by the pod's lock behind it...")
    stage = _stage(cfg)
    contracts = load_provider_contracts_or_raise(cfg)
    bucket = contracts["stages"][stage]["storage"]["silver"]["bucket_name"]
    # Only the run's own stage may be deployed; the name of a stage that is not is another stage's bucket all the same.
    other = next(
        (s["storage"]["silver"]["bucket_name"] for name, s in contracts["stages"].items() if name != stage),
        bucket.replace(stage, "prod"),
    )
    if other == bucket:
        raise E2EError(f"no other stage's bucket name to try: {bucket!r} does not name {stage}")
    schema, _ = _gold_name(cfg)
    probe = f'lake."{schema}".olf_e2e_probe_{secrets.token_hex(3)}'
    through_api = [
        ("create table olf_e2e (i int)", 403, FILTERED),
        ("set enable_external_access = true", 403, FILTERED),
        ("install spatial", 403, FILTERED),
        ("attach '/tmp/olf-e2e.db'", 403, FILTERED),
        ("copy (select 1) to '/tmp/olf-e2e.csv'", 403, FILTERED),
        ("select 1; select 2", 400, ("one statement at a time",)),
        ("select * from read_text('/etc/passwd')", 400, DISABLED),
        ("select * from read_text('/proc/self/environ')", 400, DISABLED),
        ("select * from glob('/tls/*')", 400, DISABLED),
        ("select * from read_csv('https://example.com/olf-e2e.csv')", 400, DISABLED),
    ]
    in_pod = [
        ("SET enable_external_access = true", LOCKED),
        ("SET allowed_directories = ['/']", LOCKED),
        ("SET lock_configuration = false", LOCKED),
        ("INSTALL spatial", DISABLED),
        ("LOAD spatial", DISABLED),
        ("COPY (select 1) TO '/tmp/olf-e2e.csv'", DISABLED),
        ("select * from read_text('/etc/passwd')", DISABLED),
        (f"select * from read_text('s3://{other}/olf-e2e')", DISABLED),
        ("ATTACH '/tmp/olf-e2e.db'", DISABLED),
        (f"CREATE TABLE {probe} (i INTEGER)", NOT_GRANTED),
    ]
    problems = []
    with _people(cfg) as client:
        for sql, expected, markers in through_api:
            status, message = _attempt(client, sql)
            log.info(f"  API, {sql!r}: HTTP {status} {message}")
            if problem := refusal_problem(f"API, {sql!r}", status, message, markers, (expected,)):
                problems.append(problem)
        pod = _analyst_pod(cfg, client)
        statements = ["select 1", *(sql for sql, _ in in_pod)]
        results = {r["sql"]: r["error"] for r in _in_pod(cfg, stage, pod, f"{QUACK_SCRIPT}\nrun({statements!r})\n")}
        if results.get("select 1", "no result") is not None:
            raise E2EError(f"control: select 1 did not answer on the pod's Quack server: {results}")
        for sql, markers in in_pod:
            error = results.get(sql, "no result")
            log.info(f"  pod, {sql!r}: {error}")
            if error is None:
                problems.append(f"pod, {sql!r}: answered, expected a refusal")
            elif not any(marker in error for marker in markers):
                problems.append(f"pod, {sql!r}: {error!r}, expected one of {markers}")
        if results.get(f"CREATE TABLE {probe} (i INTEGER)", "") is None:
            dropped = _in_pod(cfg, stage, pod, f"{QUACK_SCRIPT}\nrun({[f'DROP TABLE {probe}']!r})\n")
            problems.append(f"the probe table was created; dropping it: {dropped}")
    _raise(problems)


def _served_ip(cfg: E2EConfig, namespace: str, which: Sequence[str], port: int) -> str | None:
    """The address of a Ready pod that listens on `port`, so a connect refused elsewhere is a policy's doing. None
    when `which` selects no pod: it is not deployed."""
    get = ["get", "pods", "-n", namespace, *which, "-o", "json"]
    found = json.loads(kubectl(cfg, get, capture=True, retry_transient=True))
    pods = found["items"] if "items" in found else [found]
    if not pods:
        return None
    for pod in pods:
        conditions = pod.get("status", {}).get("conditions") or []
        if any(c["type"] == "Ready" and c["status"] == "True" for c in conditions):
            name = pod["metadata"]["name"]
            table = kubectl(
                cfg, ["exec", "-n", namespace, name, "--", "cat", "/proc/net/tcp", "/proc/net/tcp6"], capture=True
            )
            if port in listening_ports(table):
                return str(pod["status"]["podIP"])
    raise E2EError(f"no Ready pod of {namespace} {which} listens on {port}; a refused connect would prove nothing")


@diagnosed
def check_duckdb_network(cfg: E2EConfig) -> None:
    log.step("Checking what the DuckDB pod reaches, and who reaches it and the gateway...")
    stage = _stage(cfg)
    namespace, platform = _namespace(stage), cfg.platform_namespace
    workloads = load_flows(cfg)["workloads"]

    def labelled(name: str, **extra: str) -> list[str]:
        return ["-l", _selector({**workloads[name], **extra})]

    with _people(cfg) as client:
        pod = _analyst_pod(cfg, client)
    wanted = {
        "Polaris": (platform, labelled("polaris"), 8181),
        "the object store": (platform, labelled("seaweedfs", **{"app.kubernetes.io/component": "s3"}), 8333),
        "PostgreSQL": (platform, labelled("postgresql"), 5432),
        "the stage's Trino": (cfg.namespace, ["-l", _selector(TRINO_LABELS)], 8080),
        "the Platform API": (platform, labelled("platform-api"), 8080),
        "the query gateway": (namespace, labelled("query-gateway"), 8080),
        "Dex": (platform, labelled("dex"), 5556),
        "OpenMetadata": (platform, labelled("openmetadata"), 8585),
        "the DuckDB pod": (namespace, [pod], 9495),
    }
    ips: dict[str, tuple[str, int]] = {}
    for name, (where, which, port) in wanted.items():
        ip = _served_ip(cfg, where, which, port)
        if ip is None:
            log.info(f"  skipping {name}: not deployed")
            continue
        ips[name] = (ip, port)
    allowed = frozenset({"Polaris", "the object store"})
    if missing := sorted((allowed | {"the query gateway", "the DuckDB pod"}) - set(ips)):
        raise E2EError(f"not deployed, so the network checks prove nothing: {missing}")

    ports = ["get", "endpoints", "kubernetes", "-n", "default", "-o", "jsonpath={.subsets[0].ports[0].port}"]
    ips["the Kubernetes API"] = (_apiserver(cfg), int(kubectl(cfg, ports, capture=True, retry_transient=True)))
    ips["the internet"] = INTERNET
    # `default` carries no policy: from there the internet address answers.
    with _probe_pod(cfg, "default", {}, "olf-e2e-duckdb-open") as open_pod:
        if (rc := _connect(cfg, "default", open_pod, *INTERNET)) != 0:
            raise E2EError(f"control: {INTERNET} does not answer a pod without policies (rc={rc})")

    duckdb_target = ips.pop("the DuckDB pod")
    targets = [(name, ip, port) for name, (ip, port) in ips.items()]
    outcomes = {r["name"]: r["outcome"] for r in _in_pod(cfg, stage, pod, f"{CONNECT_SCRIPT}\nrun({targets!r})\n")}
    for name, _, _ in targets:
        log.info(f"  from the DuckDB pod, {name}: {outcomes.setdefault(name, 'no result')}")
    problems = reach_problems(outcomes, allowed)

    callers = (("a stage pod", cfg.namespace), ("an unlabelled platform pod", platform))
    for index, (who, where) in enumerate(callers):
        with _probe_pod(cfg, where, {}, f"olf-e2e-duckdb-deny-{index}") as probe:
            for name, (ip, port) in (("the DuckDB pod", duckdb_target), ("the gateway", ips["the query gateway"])):
                rc = _connect(cfg, where, probe, ip, port)
                log.info(f"  from {who}, {name}:{port}: curl rc={rc}")
                if rc not in DENIED:
                    problems.append(f"{who} in {where} reaches {name} on {port}, or the probe broke (rc={rc})")
    _raise(problems)


@diagnosed
def check_duckdb_token_access(cfg: E2EConfig) -> None:
    """A claim, its sandbox and its pod hold the Quack token in `spec.env` (ADR 0026 D5). `kube-system` is left out:
    its ServiceAccounts are Kubernetes' own controllers, which run the cluster's pods."""
    log.step("Checking no ServiceAccount beyond the documented ones can read a Quack token...")
    stage = _stage(cfg)
    namespace = _namespace(stage)
    with _people(cfg) as client:
        pod = _analyst_pod(cfg, client)
        claim = _only_claim(cfg, stage, client.subject(ANALYST), "the analyst")
    names = {
        CLAIM_RESOURCE: (claim.name,),
        "sandboxes": (claim.sandbox,),
        "pods": (pod,),
        "secrets": QUERY_SECRETS,
    }
    get = ["get", "serviceaccounts", "-A", "-o", "json"]
    accounts = [
        (item["metadata"]["namespace"], item["metadata"]["name"])
        for item in json.loads(kubectl(cfg, get, capture=True, retry_transient=True))["items"]
        if item["metadata"]["namespace"] != "kube-system"
    ]
    reviews = token_reviews(accounts, namespace, names)
    out = kubectl(
        cfg,
        ["create", "-f", "-", "-o", "json"],
        capture=True,
        input_text=json.dumps({"apiVersion": "v1", "kind": "List", "items": reviews}),
    )
    answered = parse_objects(out)
    if len(answered) != len(reviews):
        raise E2EError(f"{len(answered)} of {len(reviews)} access reviews were answered")
    log.info(f"  {len(accounts)} ServiceAccounts, {len(reviews)} access reviews")
    _raise(access_problems(answered, namespace, cfg.platform_namespace))


def expiry_wait(token: str, now: float) -> float:
    """Seconds from `now` until `token` has certainly expired. A long wait would outlast the pod's idle limit."""
    left = float(session.claims(token)["exp"]) - now
    if left > MAX_TOKEN_SECONDS:
        raise E2EError(f"the analyst's token lives {left:.0f} s more, too long to wait out while their pod stays up")
    return max(left, 0) + 5


@diagnosed
def check_duckdb_token_expiry(cfg: E2EConfig) -> None:
    """A pod outlives the token of the statement it last ran. DuckDB keeps the token its catalog was attached with, so
    a gateway that did not attach again for each statement would fail the second Gold read here."""
    log.step("Checking an expired token is refused and a fresh one works on the same pod...")
    schema, table = _gold_name(cfg)
    gold = f'select count(*) from lake."{schema}"."{table}"'
    with _people(cfg) as client:
        token = client.api.token(ANALYST)
        holder = replace(client, api=replace(client.api, token=lambda _role: token))
        first = holder.submit(ANALYST, gold)
        rows, _ = holder.read_all(ANALYST, first)
        before = _only_claim(cfg, client.stage, client.subject(ANALYST), "the analyst")
        seconds = expiry_wait(token, time.time())
        log.info(f"  waiting {seconds:.0f} s for the token to expire")
        time.sleep(seconds)
        holder.expect(ANALYST, "POST", holder.queries(), expect=401, json={"sql": gold})
        holder.expect(ANALYST, "GET", holder.queries(f"/{first['id']}"), expect=401)
        again, _ = client.read_all(ANALYST, client.submit(ANALYST, gold))
        after = _only_claim(cfg, client.stage, client.subject(ANALYST), "the analyst")
    if (after.name, after.sandbox) != (before.name, before.sandbox):
        raise E2EError(f"the analyst's pod was {before.sandbox} and is now {after.sandbox}, so this proved nothing")
    if again != rows:
        raise E2EError(f"{schema}.{table} counted {rows} with the first token and {again} with the fresh one")


DUCKDB_SECURITY_CHECKS: tuple[tuple[str, Callable[[E2EConfig], None]], ...] = (
    # The lock first: a loosened one also changes why a file read is refused, and should be named as the lock's.
    ("DuckDB pod lock refuses crafted SQL", check_duckdb_lock),
    ("DuckDB grants: Gold read, Silver and its files refused", check_duckdb_grants),
    ("DuckDB grants: another person is refused the same Gold", check_duckdb_second_person),
    ("DuckDB network: the pod and its callers", check_duckdb_network),
    ("DuckDB Quack tokens are not readable by others", check_duckdb_token_access),
    ("DuckDB refuses an expired token and serves a fresh one", check_duckdb_token_expiry),
)
