"""Per-person data access (ADR 0019 D1, D6): a person's Dex token, sent to Trino's query route
the way `olf query` sends it, reaches exactly what the role's `data_access` row grants, and Polaris decides.

Each role reads a table of every layer on the run's stage, lists every stage's schemas, and writes a probe
table on every stage. A role that may read but not write gets a read-only vended credential, so its write is
refused by storage rather than by Polaris; the check tells the two apart. On a store without STS (keyed mode,
ADR 0019 D4) nothing is vended and the engine's key can write, so Polaris refuses that write when Trino commits it.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable, Mapping
from typing import Any, Literal

from olf.common import log
from olf.infra import access, trino
from olf.infra.e2e._perimeter_bearer import CLI_CLIENT, issue_id_token
from olf.infra.e2e._shell import (
    E2EConfig,
    E2EError,
    kubectl,
    load_provider_contracts_or_raise,
    user_trust_environment,
)
from olf.infra.e2e._trino import PROBE_SCHEMA, list_tables, stage_catalog_name
from olf.platform import query, session

Outcome = Literal["ok", "refused", "read-only"]
LAYERS = ("silver", "gold")
PROBE_TABLE = f"{PROBE_SCHEMA}.person_probe"
SCOPE = "openid email profile groups federated:id"
# Dex's ID tokens last five minutes; a fresh one leaves the slowest query room to finish.
TOKEN_REUSE_SECONDS = 180


def expected(row: Mapping[str, str], layer: str | None, *, write: bool, keyed: bool = False) -> Outcome:
    """What a role's row on a stage allows on a table of `layer`; None is a namespace outside the layers, which
    only a row naming every layer reaches (Gold read alone is granted per Gold namespace). `keyed`: no credential
    is vended, so a write the row denies is Polaris's refusal."""
    access = row.get(layer) if layer else (row.get("gold") if len(row) == len(LAYERS) else None)
    if access is None:
        return "refused"
    return "ok" if not write or access == "write" else "refused" if keyed else "read-only"


def check_person_decisions(
    stages: list[str],
    data_access: Mapping[str, Mapping[str, Mapping[str, str]]],
    tables: Mapping[str, str],
    run: Callable[[str, str, str], Outcome],
    *,
    keyed_stages: frozenset[str] = frozenset(),
) -> None:
    """`tables` maps a layer to a `<schema>.<table>` on `stages[0]`; `run(role, stage, sql)` runs as that role.
    `keyed_stages`: the stages whose store has no STS (each stage's storage decides its own mode)."""
    roles = list(data_access)

    def require(role: str, stage: str, sql: str, want: Outcome) -> None:
        got = run(role, stage, sql)
        if got != want:
            raise E2EError(f"{role} on {stage}: {sql!r} expected {want}, got {got}")

    for stage in stages:
        writers = [
            role
            for role in roles
            if expected(data_access[role].get(stage, {}), None, write=True, keyed=stage in keyed_stages) == "ok"
        ]
        if not writers:
            raise E2EError(f"no role writes on {stage}; the write cases would pass on refusals alone")
        log.step(f"Creating {stage}.{PROBE_TABLE} as {writers[0]}...")
        require(writers[0], stage, f"CREATE SCHEMA IF NOT EXISTS {PROBE_SCHEMA}", "ok")
        require(writers[0], stage, f"CREATE TABLE IF NOT EXISTS {PROBE_TABLE} (probe integer)", "ok")
    for role in roles:
        log.step(f"Checking {role}'s data access as a person...")
        admitted = False
        for stage in stages:
            row = data_access[role].get(stage, {})
            require(role, stage, "SHOW SCHEMAS", "ok" if row else "refused")
            require(role, stage, f"SELECT count(*) FROM {PROBE_TABLE}", expected(row, None, write=False))
            insert = expected(row, None, write=True, keyed=stage in keyed_stages)
            require(role, stage, f"INSERT INTO {PROBE_TABLE} VALUES (1)", insert)
            admitted = admitted or bool(row)
        for layer, table in tables.items():
            allowed = expected(data_access[role].get(stages[0], {}), layer, write=False)
            require(role, stages[0], f"SELECT count(*) FROM {table}", allowed)
        if not admitted:
            # A deployment that enables only some stages can leave a role with no row on any of them (viewer reads
            # PROD alone). Its refusals were still checked; every stage has a writer, so not every case is one.
            log.info(f"{role} has no access on {', '.join(stages)}; checked only that it is refused.")


def check_claimed_user(
    stage: str,
    data_access: Mapping[str, Mapping[str, Mapping[str, str]]],
    run: Callable[..., Outcome],
    *,
    keyed: bool = False,
) -> None:
    """Trino has no authentication, so `X-Trino-User` is a claim: a person who names another gets only what their
    own token reaches. Needs two roles whose access to the probe table differs on `stage`."""
    probes = {
        "SHOW SCHEMAS": lambda row: "ok" if row else "refused",
        f"SELECT count(*) FROM {PROBE_TABLE}": lambda row: expected(row, None, write=False),
        f"INSERT INTO {PROBE_TABLE} VALUES (1)": lambda row: expected(row, None, write=True, keyed=keyed),
    }
    roles = list(data_access)
    for sql, want in probes.items():
        for role in roles:
            for other in roles:
                mine, theirs = want(data_access[role].get(stage, {})), want(data_access[other].get(stage, {}))
                if mine != theirs:
                    log.step(f"Checking {role} naming {other} as its Trino user on {stage} keeps {role}'s access...")
                    got = run(role, stage, sql, claim=other)
                    if got != mine:
                        raise E2EError(f"{role} claiming {other} on {stage}: {sql!r} expected {mine}, got {got}")
                    return
    log.info(f"Skipping the claimed-user check on {stage}: every role has the same access to the probe table.")


def failed_query_id(error: str) -> str | None:
    """The Trino queryId the client appended to a transport failure, None when the first POST never answered."""
    found = re.search(r"queryId: (\d\w*)", error)
    return found.group(1) if found else None


def dump_query_route_state(cfg: E2EConfig, stage: str, sql: str, error: str = "") -> None:
    """A person's query broke in transit: print what each hop saw, since the failure leaves no other trace.
    Best effort; the query's own error is what the run reports."""
    query_id = failed_query_id(error)
    log.error(
        f"The query to {stage}'s Trino broke in transit: {sql!r} ({error}). "
        f"Trino queryId: {query_id or 'no queryId received'}. State of each hop:"
    )
    probes = {
        "Trino pods (restarts, last state)": [
            "get",
            "pods",
            "-A",
            "-l",
            "app.kubernetes.io/name=trino",
            "-o",
            "custom-columns=NS:.metadata.namespace,POD:.metadata.name,"
            "RESTARTS:.status.containerStatuses[*].restartCount,"
            "LAST:.status.containerStatuses[*].lastState.terminated.reason",
        ],
        f"Trino log, last 3 minutes (namespace olf-{stage})": [
            "logs",
            "-n",
            f"olf-{stage}",
            "-l",
            "app.kubernetes.io/name=trino",
            "--since=3m",
            "--tail=80",
        ],
        "Traefik log, last 3 minutes": [
            "logs",
            "-n",
            "olf-system",
            "-l",
            "app.kubernetes.io/name=traefik",
            "--since=3m",
            "--tail=200",
        ],
        "Polaris log, last 3 minutes": [
            "logs",
            "-n",
            "olf-system",
            "-l",
            "app.kubernetes.io/name=polaris",
            "--since=3m",
            "--tail=60",
        ],
    }
    for label, args in probes.items():
        try:
            text = kubectl(cfg, args, capture=True)
        except Exception as exc:  # a probe that fails must not hide the others
            text = f"(unavailable: {exc})"
        log.info(f"--- {label}\n{text}")
    if query_id:
        # The coordinator logs a query when it ends, an abandoned one about five minutes after the break, so the
        # window is wider than the hop probes and a line may only appear when this is looked at again later.
        try:
            lines = kubectl(
                cfg,
                ["logs", "-n", f"olf-{stage}", "-l", "app.kubernetes.io/name=trino", "--since=15m", "--tail=-1"],
                capture=True,
            )
            text = "\n".join(line for line in lines.splitlines() if query_id in line) or "(no line yet)"
        except Exception as exc:
            text = f"(unavailable: {exc})"
        log.info(f"--- Trino log lines for {query_id}\n{text}")


def outcome(call: Callable[[], object]) -> Outcome:
    """Run `call`, telling a Polaris refusal from storage refusing a read-only credential. The markers are the
    upstream messages `olf query` quotes, not its own wording."""
    try:
        call()
    except session.PlatformError as exc:
        text = str(exc)
        if "Forbidden:" in text and "not authorized" in text:
            return "refused"
        # Trino's own rules also say "Access Denied" ("Cannot access catalog"); only a failed write to storage
        # is the read-only credential.
        if "Access Denied" in text and ("Put failed" in text or "Error committing write" in text):
            return "read-only"
        raise E2EError(f"the query failed for a reason other than an access decision: {text}") from exc
    return "ok"


def layer_tables(cfg: E2EConfig) -> dict[str, str]:
    """A table of each layer the run's pipelines filled, read through the workload path; Silver and Gold are
    required."""
    names = {
        "silver": cfg.inventory.silver_namespace_names,
        "gold": cfg.inventory.gold_namespace_names,
    }
    tables: dict[str, str] = {}
    for layer, schemas in names.items():
        for schema in sorted(schemas):
            found = list_tables(cfg, schema)
            if found:
                tables[layer] = f"{schema}.{found[0]}"
                break
    missing = [layer for layer in ("silver", "gold") if layer not in tables]
    if missing:
        raise E2EError(f"no {' or '.join(missing)} table to check people's reads against")
    return tables


def check_person_access(
    route: access.Route,
    cfg: E2EConfig,
    identity: Mapping[str, Any],
    stages: list[str],
    routes: Mapping[str, str],
    logins: Mapping[str | None, str],
) -> None:
    """Needs the stub users already running, one per mapped role (`logins`). `stages` are the contract's."""
    data_access = identity["roles"].get("data_access") or {}
    run = person_runner(route, cfg, identity, routes, logins)
    if run is None:
        log.info(
            "Skipping the person-access checks: the contract has no query route for people. A stage with no Trino "
            "has none: people query its DuckDB engine, whose grant checks are the engine's own (#1998)."
        )
        return
    roles = {role for role in logins if role is not None and role in data_access}
    run_stage = trino.stage_from_catalog(stage_catalog_name(cfg))
    ordered = [run_stage, *(stage for stage in stages if stage != run_stage)]
    # No sts_endpoint in a stage's storage: the store vends nothing and the engines read with the stage's key.
    contracts = load_provider_contracts_or_raise(cfg)
    keyed_stages = frozenset(stage for stage in stages if "sts_endpoint" not in contracts["stages"][stage]["storage"])
    access_rows = {role: data_access[role] for role in roles}
    check_person_decisions(ordered, access_rows, layer_tables(cfg), run, keyed_stages=keyed_stages)
    check_claimed_user(run_stage, access_rows, run, keyed=run_stage in keyed_stages)
    if keyed_stages:
        log.info("Keyed mode: a write the row denies is refused by Polaris at commit, not by a read-only credential.")
    else:
        log.info(
            "Not checking a vended credential against another table's location: SQL cannot address a path, and "
            "SeaweedFS enforcing the session policy is verification item 1."
        )


def person_runner(
    route: access.Route,
    cfg: E2EConfig,
    identity: Mapping[str, Any],
    routes: Mapping[str, str],
    logins: Mapping[str | None, str],
) -> Callable[..., Outcome] | None:
    """`run(role, stage, sql)` sends `sql` to Trino's query route as the stub user of `role`, the way `olf query`
    does, with `claim=<role>` naming that role's user instead; None when the contract gives people no query
    route."""
    client = identity.get("clients", {}).get(CLI_CLIENT)
    # The grant stays on a stage with no Trino; only the routes are gone.
    routed = any(ref.startswith("stage/") and ref.endswith("/query") for ref in routes)
    if "query_api" not in identity["roles"]["grants"] or not client or not routed:
        return None
    # RFC 8252 loopback redirect: Dex accepts any port, none is registered.
    loopback = f"http://127.0.0.1:{20000 + secrets.randbelow(40000)}/callback"
    tokens: dict[str, tuple[float, str]] = {}

    def bearer(role: str) -> str:
        if role not in tokens or time.monotonic() - tokens[role][0] > TOKEN_REUSE_SECONDS:
            token = issue_id_token(route, cfg, identity, logins[role], client["client_id"], loopback, scope=SCOPE)
            tokens[role] = (time.monotonic(), token)
        return tokens[role][1]

    def run(role: str, stage: str, sql: str, claim: str | None = None) -> Outcome:
        user = str(session.claims(bearer(claim or role))["email"])
        url = f"{routes[f'stage/{stage}/query'].rstrip('/')}/v1/statement"

        def statement() -> object:
            with user_trust_environment(route):
                try:
                    return query.run_statement(url, sql, bearer=lambda: bearer(role), user=user, stage=stage)
                except session.PlatformError as exc:
                    if "cannot reach Trino" in str(exc):
                        dump_query_route_state(cfg, stage, sql, str(exc))
                    raise

        return outcome(statement)

    return run
