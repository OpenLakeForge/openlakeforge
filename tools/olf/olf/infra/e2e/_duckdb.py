"""The DuckDB query engine's working path (ADR 0026, #1998), through the Platform API as a signed-in person.

Runs only when the profile selects `spec.query.engine: duckdb`. Each check is its own assertion so a failure names the
piece that broke. People are the e2e's stub users; their tokens go to the Platform API's query routes the way the
Portal sends them, and the checks read the gateway's SandboxClaims with kubectl to see what a person's pod does.

A claim carries the person's Quack token in `spec.env`, so no check keeps, logs or dumps that field.
"""

from __future__ import annotations

import contextlib
import csv
import functools
import io
import json
import secrets
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import requests

from olf.common import log
from olf.common.profile import QueryEngine
from olf.infra.contracts import CONTRACT_STAGE_ENV
from olf.infra.e2e._identity_github import dex_points_at_stub
from olf.infra.e2e._metrics import ApiSession, api_session
from olf.infra.e2e._person_access import SCOPE as PERSON_SCOPE
from olf.infra.e2e._person_access import layer_tables
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ, kubectl
from olf.platform import session

ANALYST = "analyst"
ENGINEER = "data-engineer"
# One pair of logins for the whole run: a check signs in again and must find the same person (and their pod).
# Alphabetical order gives the analyst the stub's lower number, so the two never share a Dex subject.
LOGINS = {role: f"olf-e2e-duckdb-{role}-{secrets.token_hex(3)}" for role in (ANALYST, ENGINEER)}

CLAIMS = "sandboxclaims.extensions.agents.x-k8s.io"
SUBJECT_ANNOTATION = "openlakeforge.io/query-subject"
GATEWAY = "query-gateway"
IDLE_TTL_ENV = "OPENLAKEFORGE_QUERY_GATEWAY_IDLE_TTL_SECONDS"
IDLE_TTL_SECONDS = 60
MAX_AGE_ENV = "OPENLAKEFORGE_QUERY_GATEWAY_MAX_AGE_SECONDS"
# How long after the restart the maximum age is set to fall: the rollout and the queries have to fit inside it.
MAX_AGE_LEFT_SECONDS = 90
CREATED_ANNOTATION = "openlakeforge.io/query-created"
GATEWAY_BACK_SECONDS = 30

# The Platform API gives a submit to a cold pod the gateway's wait of about 100 s.
CALL_TIMEOUT = 130
POD_START_SECONDS = 180
POD_END_SECONDS = 240
PAGED_ROWS = 2500
# The API pages at 1000 rows by default, so this many rows comes back in at least three responses.
MIN_PAGES = 3
SLOW_SQL = "select sum(a.range * b.range) from range(1000000) a, range(1000000) b"


def duckdb_selected(cfg: E2EConfig) -> bool:
    topology = getattr(cfg.deployment, "topology", None)
    return getattr(topology, "query_engine", None) is QueryEngine.DUCKDB


def _stage(cfg: E2EConfig) -> str:
    return cfg_environ(cfg).get(CONTRACT_STAGE_ENV, "dev")


def _namespace(stage: str) -> str:
    return f"olf-{stage}-query"


@dataclass(frozen=True)
class Claim:
    name: str
    subject: str
    shutdown: datetime
    sandbox: str
    created: datetime


def _moment(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def claims(cfg: E2EConfig, stage: str) -> list[Claim]:
    """Every live claim of the stage's query namespace; only the fields a check needs leave this function."""
    out = kubectl(cfg, ["get", CLAIMS, "-n", _namespace(stage), "-o", "json"], capture=True, retry_transient=True)
    found = []
    for item in json.loads(out).get("items") or []:
        meta = item["metadata"]
        if meta.get("deletionTimestamp"):
            continue
        annotations = meta.get("annotations") or {}
        sandbox = ((item.get("status") or {}).get("sandbox") or {}).get("name") or meta["name"]
        found.append(
            Claim(
                meta["name"],
                annotations.get(SUBJECT_ANNOTATION, ""),
                _moment(item["spec"]["lifecycle"]["shutdownTime"]),
                sandbox,
                _moment(annotations[CREATED_ANNOTATION]),
            )
        )
    return found


def _pod_exists(cfg: E2EConfig, stage: str, name: str) -> bool:
    out = kubectl(cfg, ["get", "pods", "-n", _namespace(stage), "-o", "name"], capture=True, retry_transient=True)
    return f"pod/{name}" in out.split()


@dataclass(frozen=True)
class Client:
    """Signed-in people calling the Platform API's query routes for one stage."""

    api: ApiSession
    stage: str

    def call(self, role: str, method: str, path: str, **kwargs: Any) -> requests.Response:
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.api.token(role)}"}
        return self.api.route.session().request(
            method,
            f"{self.api.base_url}{path}",
            headers=headers,
            allow_redirects=False,
            timeout=CALL_TIMEOUT,
            **kwargs,
        )

    def expect(self, role: str, method: str, path: str, *, expect: int = 200, **kwargs: Any) -> dict[str, Any]:
        reply = self.call(role, method, path, **kwargs)
        if reply.status_code != expect:
            raise E2EError(
                f"{method} {path} as {role}: HTTP {reply.status_code}, expected {expect}: {reply.text[:300]}"
            )
        return dict(reply.json()) if reply.content else {}

    def queries(self, suffix: str = "") -> str:
        return f"/api/v1/stages/{self.stage}/queries{suffix}"

    def subject(self, role: str) -> str:
        return str(session.claims(self.api.token(role))["sub"])

    def submit(self, role: str, sql: str) -> dict[str, Any]:
        return self.expect(role, "POST", self.queries(), json={"sql": sql})

    def read_all(self, role: str, first: Mapping[str, Any]) -> tuple[list[list[Any]], int]:
        """Follow the cursors to the end: every row, and how many responses carried rows."""
        rows, pages = list(first["rows"]), 1 if first["rows"] else 0
        cursor, deadline = first["next_cursor"], time.monotonic() + 180
        while cursor:
            if time.monotonic() > deadline:
                raise E2EError(f"query {first['id'][:12]}: still paging after 180 s ({len(rows)} rows)")
            page = self.expect(role, "GET", self.queries(f"/{first['id']}"), params={"cursor": cursor})
            if page["status"] == "cancelled":
                raise E2EError(f"query {first['id'][:12]} was cancelled while paging")
            rows += page["rows"]
            pages += 1 if page["rows"] else 0
            cursor = page["next_cursor"]
            if cursor and not page["rows"]:
                time.sleep(0.5)
        return rows, pages


@contextlib.contextmanager
def _people(cfg: E2EConfig) -> Iterator[Client]:
    """Where Dex uses the stub (`diagnosed` skips the others), a missing route fails: a skip would hide it."""
    with api_session(cfg, logins=LOGINS, what="the DuckDB checks", scope=PERSON_SCOPE) as api:
        if api is None:
            raise E2EError("the DuckDB checks need the e2e GitHub stub and the platform API route; see the skip above")
        yield Client(api, _stage(cfg))


def dump_query_pod_state(cfg: E2EConfig, stage: str) -> None:
    """A DuckDB check failed: print what each hop saw. Best effort. A claim's `spec.env` holds a token, so claims
    are listed by their columns, never described or dumped."""
    namespace = _namespace(stage)
    probes = {
        "claims, sandboxes and pods": [
            "get",
            f"{CLAIMS},sandboxes.agents.x-k8s.io,pods",
            "-n",
            namespace,
            "-o",
            "wide",
        ],
        "warm pool": ["get", "sandboxwarmpools.extensions.agents.x-k8s.io", "-n", namespace, "-o", "wide"],
        "events": ["get", "events", "-n", namespace, "--sort-by=.lastTimestamp"],
        "gateway log, last 15 minutes": [
            "logs",
            "-n",
            namespace,
            "-l",
            f"app.kubernetes.io/name={GATEWAY}",
            "--since=15m",
            "--tail=120",
        ],
        "platform API log, query lines, last 15 minutes": [
            "logs",
            "-n",
            cfg.platform_namespace,
            "-l",
            "app.kubernetes.io/name=platform-api",
            "--since=15m",
            "--tail=500",
        ],
        "agent-sandbox controller log": [
            "logs",
            "-n",
            "agent-sandbox-system",
            "--all-containers",
            "-l",
            "app=agent-sandbox-controller",
            "--tail=60",
        ],
    }
    log.error(f"The DuckDB path failed on {stage}. State of each hop:")
    for label, args in probes.items():
        try:
            text = kubectl(cfg, args, capture=True)
        except Exception as exc:  # a probe that fails must not hide the others
            text = f"(unavailable: {exc})"
        lines = text.splitlines()
        if label.startswith("platform API"):
            lines = [line for line in lines if "quer" in line.lower()]
        # A JWT starts with eyJ; none belongs in a CI log.
        log.info(f"--- {label}\n" + "\n".join(line for line in lines if "eyJ" not in line))


def diagnosed(check: Callable[[E2EConfig], None]) -> Callable[[E2EConfig], None]:
    @functools.wraps(check)
    def run(cfg: E2EConfig) -> None:
        if not dex_points_at_stub(cfg):
            log.info("Skipping a DuckDB check: Dex signs people in through GitHub itself, not the e2e stub.")
            return
        try:
            check(cfg)
        except Exception:
            dump_query_pod_state(cfg, _stage(cfg))
            raise

    return run


def _only_claim(cfg: E2EConfig, stage: str, subject: str, who: str) -> Claim:
    found = [c for c in claims(cfg, stage) if c.subject == subject]
    if len(found) != 1:
        raise E2EError(f"{who} has {len(found)} claims in {_namespace(stage)}, expected 1: {[c.name for c in found]}")
    return found[0]


def _gold_name(cfg: E2EConfig) -> tuple[str, str]:
    schema, _, table = layer_tables(cfg)["gold"].partition(".")
    return schema, table


@diagnosed
def check_duckdb_capabilities(cfg: E2EConfig) -> None:
    log.step("Checking the platform API offers DuckDB on this stage...")
    with _people(cfg) as client:
        body = client.expect(ANALYST, "GET", "/api/v1/query-capabilities")
    entry = next((s for s in body["stages"] if s["stage"] == client.stage), None)
    if entry is None or entry["query"]["engine"] != "duckdb" or not entry["query"]["available"]:
        raise E2EError(f"query-capabilities does not offer duckdb on {client.stage}: {body}")
    log.info(f"  {client.stage}: {entry['query']}")


@diagnosed
def check_duckdb_pod_start(cfg: E2EConfig) -> None:
    """No pod before the first call; `POST queries/pod` then brings it up. The seconds are the number for #1998."""
    log.step("Starting the analyst's DuckDB pod and timing it...")
    with _people(cfg) as client:
        subject = client.subject(ANALYST)
        if existing := [c.name for c in claims(cfg, client.stage) if c.subject == subject]:
            raise E2EError(f"the analyst has claims {existing} before their first call")
        started = time.monotonic()
        reply = client.call(ANALYST, "POST", client.queries("/pod"))
        first = reply.status_code
        while True:
            if reply.status_code not in (200, 202):
                raise E2EError(f"POST queries/pod: HTTP {reply.status_code}: {reply.text[:300]}")
            if reply.status_code == 200 and reply.json()["state"] == "ready":
                break
            if time.monotonic() - started > POD_START_SECONDS:
                raise E2EError(f"the analyst's pod was not ready after {POD_START_SECONDS} s")
            time.sleep(2)
            reply = client.call(ANALYST, "POST", client.queries("/pod"))
        seconds = time.monotonic() - started
        claim = _only_claim(cfg, client.stage, subject, "the analyst")
        if not _pod_exists(cfg, client.stage, claim.sandbox):
            raise E2EError(f"claim {claim.name} is ready but pod {claim.sandbox} does not exist")
    log.info(f"DUCKDB START: {seconds:.1f} s from POST queries/pod (first answer HTTP {first}) to a ready pod")


@diagnosed
def check_duckdb_queries(cfg: E2EConfig) -> None:
    log.step("Querying as the analyst: select 1, a paged Gold query, cancel and export...")
    schema, table = _gold_name(cfg)
    name = f'lake."{schema}"."{table}"'
    with _people(cfg) as client:
        one, _ = client.read_all(ANALYST, client.submit(ANALYST, "select 1"))
        if one != [[1]]:
            raise E2EError(f"select 1 returned {one}")

        count_rows, _ = client.read_all(ANALYST, client.submit(ANALYST, f"select count(*) from {name}"))
        count = int(count_rows[0][0])
        if count < 1:
            raise E2EError(f"{schema}.{table} is empty; the paging check needs rows")
        # Whole copies of the table until there are enough rows to span several pages.
        paged = f"select r.range as olf_n, t.* from {name} t, range({-(-PAGED_ROWS // count)}) r limit {PAGED_ROWS}"
        rows, pages = client.read_all(ANALYST, client.submit(ANALYST, paged))
        if len(rows) != PAGED_ROWS or pages < MIN_PAGES:
            raise E2EError(
                f"the Gold query came back as {len(rows)} rows in {pages} pages, expected {PAGED_ROWS} in {MIN_PAGES}+"
            )
        log.info(f"  {schema}.{table}: {count} rows; the paged query returned {len(rows)} rows in {pages} pages")

        first = client.submit(ANALYST, paged)
        client.read_all(ANALYST, first)
        for fmt, counted in (("csv", _csv_rows), ("json", _json_rows)):
            reply = client.call(ANALYST, "GET", client.queries(f"/{first['id']}/export"), params={"format": fmt})
            if reply.status_code != 200:
                raise E2EError(f"export as {fmt}: HTTP {reply.status_code}: {reply.text[:200]}")
            if (exported := counted(reply.text)) != PAGED_ROWS:
                raise E2EError(f"export as {fmt} has {exported} rows, the paged result {PAGED_ROWS}")
            log.info(f"  export as {fmt}: {PAGED_ROWS} rows, as paged")

        slow = client.submit(ANALYST, SLOW_SQL)
        if slow["status"] not in ("queued", "running") or not slow["next_cursor"]:
            raise E2EError(f"the slow query was {slow['status']} at once; it cannot show a cancel")
        client.expect(ANALYST, "DELETE", client.queries(f"/{slow['id']}"))
        after = client.call(ANALYST, "GET", client.queries(f"/{slow['id']}"), params={"cursor": slow["next_cursor"]})
        if after.status_code != 404 and not (after.status_code == 200 and after.json()["status"] == "cancelled"):
            raise E2EError(f"after the cancel, GET answered HTTP {after.status_code}: {after.text[:200]}")
        again, _ = client.read_all(ANALYST, client.submit(ANALYST, "select 2"))
        if again != [[2]]:
            raise E2EError(f"the query after a cancel returned {again}")
        log.info(f"  cancelled a running query (later GET: HTTP {after.status_code}); the next one ran")


def _csv_rows(text: str) -> int:
    return len(list(csv.reader(io.StringIO(text)))) - 1


def _json_rows(text: str) -> int:
    return len(json.loads(text)["rows"])


@diagnosed
def check_duckdb_listing(cfg: E2EConfig) -> None:
    log.step("Listing the Gold schema and table through the platform API (Polaris REST, F60)...")
    schema, table = _gold_name(cfg)
    with _people(cfg) as client:
        base = f"/api/v1/stages/{client.stage}/schemas"
        schemas = client.expect(ANALYST, "GET", base, params={"q": schema})["schemas"]
        if schema not in schemas:
            raise E2EError(f"schemas lists {schemas}, not {schema}")
        tables = [
            t["name"] for t in client.expect(ANALYST, "GET", f"{base}/{schema}/tables", params={"q": table})["tables"]
        ]
        if table not in tables:
            raise E2EError(f"{schema} lists {tables}, not {table}")


@diagnosed
def check_duckdb_reuse(cfg: E2EConfig) -> None:
    log.step("Checking the analyst's next queries reuse their pod...")
    with _people(cfg) as client:
        subject = client.subject(ANALYST)
        before = _only_claim(cfg, client.stage, subject, "the analyst")
        for _ in range(2):
            client.read_all(ANALYST, client.submit(ANALYST, "select 1"))
        after = _only_claim(cfg, client.stage, subject, "the analyst")
        if after.name != before.name or not _pod_exists(cfg, client.stage, after.sandbox):
            raise E2EError(f"the analyst's claim was {before.name} and is now {after.name}")
        if after.shutdown <= before.shutdown:
            raise E2EError(f"the claim {after.name} was not extended by the queries")


@diagnosed
def check_duckdb_isolation_between_people(cfg: E2EConfig) -> None:
    log.step("Checking a second person gets their own claim and pod...")
    with _people(cfg) as client:
        analyst = _only_claim(cfg, client.stage, client.subject(ANALYST), "the analyst")
        client.read_all(ENGINEER, client.submit(ENGINEER, "select 1"))
        engineer = _only_claim(cfg, client.stage, client.subject(ENGINEER), "the data engineer")
        if engineer.name == analyst.name or engineer.sandbox == analyst.sandbox:
            raise E2EError(f"the analyst and the data engineer share {analyst.name}")
        for claim in (analyst, engineer):
            if not _pod_exists(cfg, client.stage, claim.sandbox):
                raise E2EError(f"claim {claim.name} has no pod {claim.sandbox}")


@diagnosed
def check_duckdb_statement_privacy(cfg: E2EConfig) -> None:
    log.step("Checking one person's query id is a 404 for another...")
    with _people(cfg) as client:
        mine = client.submit(ANALYST, "select 1")
        path = client.queries(f"/{mine['id']}")
        for method, url, params in (
            ("GET", path, None),
            ("DELETE", path, None),
            ("GET", f"{path}/export", {"format": "csv"}),
        ):
            reply = client.call(ENGINEER, method, url, params=params)
            if reply.status_code != 404:
                raise E2EError(
                    f"{method} {url.rsplit('/', 1)[-1]} as the data engineer: HTTP {reply.status_code}, expected 404"
                )
        client.expect(ANALYST, "GET", path)


def _set_gateway_env(cfg: E2EConfig, stage: str, name: str, value: str | None) -> None:
    """Set one setting of the gateway, or unset it for None, and wait for the new pod."""
    change = f"{name}={value}" if value is not None else f"{name}-"
    namespace = _namespace(stage)
    kubectl(cfg, ["set", "env", f"deployment/{GATEWAY}", "-n", namespace, change])
    kubectl(cfg, ["rollout", "status", f"deployment/{GATEWAY}", "-n", namespace, "--timeout=180s"])
    _wait_for_old_gateway(cfg, namespace)


def _wait_for_old_gateway(cfg: E2EConfig, namespace: str) -> None:
    """A finished rollout leaves the old pod terminating, and it can still answer the next call, with the old TTL."""
    get = ["get", "pods", "-n", namespace, "-l", f"app.kubernetes.io/name={GATEWAY}", "-o", "json"]
    deadline = time.monotonic() + GATEWAY_BACK_SECONDS * 3
    while any(
        p["metadata"].get("deletionTimestamp")
        for p in json.loads(kubectl(cfg, get, capture=True, retry_transient=True))["items"]
    ):
        if time.monotonic() > deadline:
            raise E2EError(f"the old {GATEWAY} pod in {namespace} is still terminating")
        time.sleep(2)


def _gateway_env_now(cfg: E2EConfig, stage: str, name: str) -> str | None:
    out = kubectl(
        cfg,
        [
            "get",
            f"deployment/{GATEWAY}",
            "-n",
            _namespace(stage),
            "-o",
            "jsonpath={.spec.template.spec.containers[0].env}",
        ],
        capture=True,
    )
    env = (json.loads(out) if out.strip() else None) or []
    return next((e.get("value") for e in env if e["name"] == name), None)


def _submit_after_restart(client: Client, sql: str) -> dict[str, Any]:
    """Submit just after the gateway was restarted on purpose: the Service can lag behind the pods for a moment. Only
    the Platform API's "gateway is unreachable" 502 is waited out."""
    deadline = time.monotonic() + GATEWAY_BACK_SECONDS
    while True:
        reply = client.call(ANALYST, "POST", client.queries(), json={"sql": sql})
        if reply.status_code == 200:
            return dict(reply.json())
        gateway_gone = reply.status_code == 502 and "is unreachable" in reply.text
        if not gateway_gone or time.monotonic() > deadline:
            raise E2EError(f"the query after the gateway restart: HTTP {reply.status_code}: {reply.text[:300]}")
        time.sleep(2)


@diagnosed
def check_duckdb_idle_ttl(cfg: E2EConfig) -> None:
    """With the gateway's idle TTL cut to 60 s, a query pushes the shutdown time 60 s out and the pod then goes. Test
    only: the TTL has no profile or Terraform setting, so it is set on the Deployment and put back."""
    log.step(f"Cutting the gateway's idle TTL to {IDLE_TTL_SECONDS} s and waiting for the analyst's pod to go...")
    with _people(cfg) as client:
        analyst, engineer = client.subject(ANALYST), client.subject(ENGINEER)
        strangers = [c.name for c in claims(cfg, client.stage) if c.subject not in (analyst, engineer)]
        if strangers:
            raise E2EError(
                f"claims {strangers} belong to nobody who queried; the viewer or a person with no team has one"
            )
        previous = _gateway_env_now(cfg, client.stage, IDLE_TTL_ENV)
        try:
            _set_gateway_env(cfg, client.stage, IDLE_TTL_ENV, str(IDLE_TTL_SECONDS))
            client.read_all(ANALYST, _submit_after_restart(client, "select 1"))
            claim = _only_claim(cfg, client.stage, analyst, "the analyst")
            remaining = (claim.shutdown - datetime.now(UTC)).total_seconds()
            if not 30 <= remaining <= IDLE_TTL_SECONDS + 5:
                raise E2EError(f"{claim.name} shuts down in {remaining:.0f} s, expected about {IDLE_TTL_SECONDS}")
            log.info(f"  {claim.name} shuts down in {remaining:.0f} s")
            _wait_for_pod_end(cfg, client.stage, claim)
        finally:
            _set_gateway_env(cfg, client.stage, IDLE_TTL_ENV, previous)


def _wait_for_pod_end(cfg: E2EConfig, stage: str, claim: Claim) -> None:
    deadline = time.monotonic() + POD_END_SECONDS
    while any(c.name == claim.name for c in claims(cfg, stage)) or _pod_exists(cfg, stage, claim.sandbox):
        if time.monotonic() > deadline:
            raise E2EError(f"claim {claim.name} or pod {claim.sandbox} still exists after {POD_END_SECONDS} s")
        time.sleep(5)
    log.info(f"  claim {claim.name} and its pod are gone")


def max_age_problem(claim: Claim, max_age: int, idle_ttl: timedelta, now: datetime) -> str | None:
    """None when a query left the claim's shutdown time at creation plus the maximum age, although the idle TTL alone
    would have put it later."""
    cap = claim.created + timedelta(seconds=max_age)
    if now + idle_ttl <= cap:
        return f"{claim.name}: the idle TTL ends before the maximum age, so the cap was not tried"
    if claim.shutdown != cap:
        return f"{claim.name} shuts down at {claim.shutdown:%H:%M:%S}, expected {cap:%H:%M:%S} (created + {max_age} s)"
    return None


@diagnosed
def check_duckdb_max_age(cfg: E2EConfig) -> None:
    """With the maximum age cut to shortly after now, a query leaves the shutdown time at creation plus that age, the
    pod goes although it was just queried, and the next query gets a new one. Set on the Deployment like the TTL."""
    log.step("Cutting the gateway's maximum pod age and querying up to it...")
    with _people(cfg) as client:
        analyst = client.subject(ANALYST)
        client.read_all(ANALYST, client.submit(ANALYST, "select 1"))
        before = _only_claim(cfg, client.stage, analyst, "the analyst")
        max_age = int((datetime.now(UTC) - before.created).total_seconds()) + MAX_AGE_LEFT_SECONDS
        previous = _gateway_env_now(cfg, client.stage, MAX_AGE_ENV)
        idle_ttl = timedelta(seconds=int(_gateway_env_now(cfg, client.stage, IDLE_TTL_ENV) or 900))
        try:
            _set_gateway_env(cfg, client.stage, MAX_AGE_ENV, str(max_age))
            for sql in ("select 1", "select 2"):
                client.read_all(ANALYST, _submit_after_restart(client, sql))
                claim = _only_claim(cfg, client.stage, analyst, "the analyst")
                if claim.name != before.name:
                    raise E2EError(f"{before.name} expired before the query; the restart took too long")
                if problem := max_age_problem(claim, max_age, idle_ttl, datetime.now(UTC)):
                    raise E2EError(problem)
            log.info(f"  {claim.name} shuts down {max_age} s after its creation, the maximum age, after two queries")
            _wait_for_pod_end(cfg, client.stage, claim)
            client.read_all(ANALYST, client.submit(ANALYST, "select 1"))
            after = _only_claim(cfg, client.stage, analyst, "the analyst")
            if after.name == before.name:
                raise E2EError(f"the query after the maximum age reused {before.name}")
        finally:
            _set_gateway_env(cfg, client.stage, MAX_AGE_ENV, previous)


# In the order they depend on each other: the pod starts first, and the two lifetime checks cut it short last.
DUCKDB_CHECKS: tuple[tuple[str, Callable[[E2EConfig], None]], ...] = (
    ("DuckDB query capabilities", check_duckdb_capabilities),
    ("DuckDB pod starts on request", check_duckdb_pod_start),
    ("DuckDB queries, paging, cancel and export", check_duckdb_queries),
    ("DuckDB schema and table listing", check_duckdb_listing),
    ("DuckDB pod reuse", check_duckdb_reuse),
    ("DuckDB pods are per person", check_duckdb_isolation_between_people),
    ("DuckDB query ids are private", check_duckdb_statement_privacy),
    ("DuckDB pod ends at its maximum age", check_duckdb_max_age),
    ("DuckDB pod ends after the idle TTL", check_duckdb_idle_ttl),
)
