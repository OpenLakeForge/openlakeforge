"""The DuckDB engine's limits, `olf query` on it, and its measurements (ADR 0026).

Runs only when `_duckdb`'s checks run. A `DUCKDB` line is a measurement: the job log is where it is read from.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import signal
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from olf.common import log
from olf.common.tooling.process import PIPE, Popen, ProcessRunner
from olf.infra.e2e._cli_session import _sign_in, cli_instance
from olf.infra.e2e._duckdb import (
    ANALYST,
    ENGINEER,
    LOGINS,
    SLOW_SQL,
    Claim,
    Client,
    _gateway_env_now,
    _gold_name,
    _namespace,
    _only_claim,
    _people,
    _pod_exists,
    _set_gateway_env,
    _stage,
    _submit_after_restart,
    _wait_for_pod_end,
    claims,
    diagnosed,
)
from olf.infra.e2e._duckdb_security import NOT_GRANTED, _analyst_pod, _attempt, refusal_problem, require_no_silver
from olf.infra.e2e._person_access import layer_tables
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl, load_provider_contracts_or_raise, user_trust_environment

# A list cannot spill, so this needs more than DuckDB's `memory_limit` (60% of the pod's) and is refused.
OVER_MEMORY_SQL = "select len(list(range)) from range(200000000)"
OVER_MEMORY_SECONDS = 60
TIME_LIMIT_ENV = "OPENLAKEFORGE_QUERY_GATEWAY_TIME_LIMIT_SECONDS"
TIME_LIMIT_SECONDS = 30
TIME_LIMIT_GRACE_SECONDS = 20  # the gateway takes about 4 s to give up on a pod that is still computing
# Large enough to spill, small enough for the 1 GiB emptyDir it spills to.
HEAVY_GROUPS = 10_000_000
HEAVY_ROWS = 50_000_000
HEAVY_SQL = (
    "select count(*), sum(s) from "
    f"(select range % {HEAVY_GROUPS} as k, sum(range) as s from range({HEAVY_ROWS}) group by k)"
)
STREAM_SQL = "select range from range(100000000)"
# Cores of the DuckDB container: a computing statement takes about its two threads, an idle server almost nothing.
BUSY_CORES = 0.5
IDLE_CORES = 0.1
INTERRUPTED = 130
# Ctrl-C cancels only once `olf query` has the statement's id, and the Platform API holds the submit for up to 5 s
# (`query_wait_seconds`) while a statement computes: interrupt after twice that (each sample is over a second).
SUBMITTED_SAMPLES = 10
CGROUP = "/sys/fs/cgroup"


def cores_used(cpu_stats: str, seconds: float = 1.0) -> float:
    """Cores used between two reads of `cpu.stat`, `seconds` apart."""
    first, second = (int(line.split()[1]) for line in cpu_stats.splitlines() if line.startswith("usage_usec "))
    return (second - first) / 1e6 / seconds


def memory_reading(text: str) -> dict[str, int]:
    """MiB from `memory.current`, `memory.peak` and `memory.stat` printed one after the other."""
    current, peak, *stat = text.split("\n")
    anon = next(line.split()[1] for line in stat if line.startswith("anon "))
    return {"current": int(current) >> 20, "anon": int(anon) >> 20, "peak": int(peak) >> 20}


def memory_refusal_problems(
    status: int, message: str, seconds: float, before: Mapping[str, Any], after: Mapping[str, Any]
) -> list[str]:
    """DuckDB refuses at its own limit, in time, and its container lives on."""
    problems = []
    if problem := refusal_problem("the query past the memory limit", status, message, ("Out of Memory Error",), (400,)):
        problems.append(problem)
    if seconds > OVER_MEMORY_SECONDS:
        problems.append(f"the query past the memory limit took {seconds:.0f} s to fail")
    if after["restartCount"] != before["restartCount"]:
        reason = ((after.get("lastState") or {}).get("terminated") or {}).get("reason")
        problems.append(f"the DuckDB container restarted ({reason}) instead of refusing the query")
    return problems


def output_problems(outputs: Mapping[str, str], rows: Sequence[Sequence[Any]]) -> list[str]:
    """What `olf query` printed in each format against the rows the API returns for the same SQL."""
    objects = [json.loads(line) for line in outputs["json"].splitlines()]
    if [list(o.values()) for o in objects] != [list(row) for row in rows]:
        return [f"--format json does not hold the API's {len(rows)} rows"]
    columns = list(objects[0])
    problems = []
    cells = [["" if value is None else str(value) for value in row] for row in rows]
    if list(csv.reader(io.StringIO(outputs["csv"]))) != [columns, *cells]:
        problems.append("--format csv does not hold the header and the rows of --format json")
    table = outputs["table"].splitlines()
    header = [name.strip() for name in table[0].split("|")] if table else []
    count = f"({len(rows)} row{'' if len(rows) == 1 else 's'})"
    if header != columns or len(table) != len(rows) + 3 or table[-1] != count:
        problems.append(f"--format table does not show {columns} and {count}")
    shown = [[cell.strip() for cell in line.split("|")] for line in table[2:-1]]
    if shown != [["NULL" if value is None else str(value).strip() for value in row] for row in rows]:
        problems.append("--format table does not hold the rows of --format json")
    return problems


def interrupt_problems(returncode: int, stderr: str) -> list[str]:
    problems = []
    if returncode != INTERRUPTED:
        problems.append(f"olf query exited {returncode} on Ctrl-C, expected {INTERRUPTED}")
    if "query cancelled" not in stderr:
        problems.append(f"olf query did not say it cancelled the query: {stderr[-300:]!r}")
    return problems


def _raise(problems: Sequence[str]) -> None:
    if problems:
        raise E2EError("\n".join(problems))


def _exec(cfg: E2EConfig, stage: str, pod: str, container: str, script: str) -> str:
    return kubectl(cfg, ["exec", "-n", _namespace(stage), pod, "-c", container, "--", "sh", "-c", script], capture=True)


def _cores(cfg: E2EConfig, stage: str, pod: str) -> float:
    return cores_used(_exec(cfg, stage, pod, "duckdb", f"cat {CGROUP}/cpu.stat; sleep 1; cat {CGROUP}/cpu.stat"))


def _memory(cfg: E2EConfig, stage: str, pod: str, container: str) -> dict[str, int]:
    files = " ".join(f"{CGROUP}/memory.{name}" for name in ("current", "peak", "stat"))
    return memory_reading(_exec(cfg, stage, pod, container, f"cat {files}"))


def _wait_until_busy(
    cfg: E2EConfig, stage: str, pod: str, samples: int, running: Callable[[], bool] = lambda: True
) -> None:
    """Until `samples` one-second reads in a row show the pod computing."""
    busy, deadline = 0, time.monotonic() + 90
    while busy < samples:
        if not running() or time.monotonic() > deadline:
            raise E2EError(f"the statement never kept pod {pod} busy")
        busy = busy + 1 if _cores(cfg, stage, pod) >= BUSY_CORES else 0


def _settled_claim(cfg: E2EConfig, client: Client) -> Claim:
    """The analyst's one claim, once an ended predecessor is gone."""
    subject, deadline = client.subject(ANALYST), time.monotonic() + 60
    while sum(c.subject == subject for c in claims(cfg, client.stage)) > 1 and time.monotonic() < deadline:
        time.sleep(2)
    return _only_claim(cfg, client.stage, subject, "the analyst")


def _duckdb_container(cfg: E2EConfig, stage: str, pod: str) -> dict[str, Any]:
    out = kubectl(cfg, ["get", "pod", pod, "-n", _namespace(stage), "-o", "json"], capture=True, retry_transient=True)
    return next(c for c in json.loads(out)["status"]["containerStatuses"] if c["name"] == "duckdb")


@contextlib.contextmanager
def _olf_query(cfg: E2EConfig, client: Client) -> Iterator[Callable[[str, str], Popen[str]]]:
    """Sign the analyst in as `olf login` does, under a temporary home, and yield a starter of `olf query`."""
    route = client.api.route
    identity = load_provider_contracts_or_raise(cfg)["shared"]["identity"]
    command = str(Path(sys.executable).with_name("olf"))
    profile = str(cfg.profile_file or cfg.deployment.paths.project.root / "openlakeforge.yaml")
    with tempfile.TemporaryDirectory(prefix="olf-e2e-home-") as home, user_trust_environment(route):
        _sign_in(route, cfg, cli_instance(identity), LOGINS[ANALYST], Path(home))

        def start(sql: str, output_format: str) -> Popen[str]:
            return ProcessRunner().popen(
                [command, "query", sql, "--stage", client.stage, "--format", output_format, "--profile-file", profile],
                env={"OLF_HOME": home},
                stdout=PIPE,
                stderr=PIPE,
                text=True,
            )

        yield start


def _finish(process: Popen[str], timeout: float) -> tuple[str, str]:
    try:
        return process.communicate(timeout=timeout)
    finally:
        if process.poll() is None:
            process.kill()


@diagnosed
def check_duckdb_cli(cfg: E2EConfig) -> None:
    log.step("Running olf query as the signed-in analyst: a Gold table in each format, and a refused Silver read...")
    stage = _stage(cfg)
    contracts = load_provider_contracts_or_raise(cfg)
    require_no_silver(contracts["shared"]["identity"]["roles"]["data_access"][ANALYST].get(stage, {}), stage)
    schema, table = _gold_name(cfg)
    silver_schema, _, silver_table = layer_tables(cfg)["silver"].partition(".")
    sql = f'select * from lake."{schema}"."{table}" order by all limit 5'
    with _people(cfg) as client:
        rows, _ = client.read_all(ANALYST, client.submit(ANALYST, sql))
        if not rows:
            raise E2EError(f"{schema}.{table} is empty; olf query would have nothing to show")
        claim = _settled_claim(cfg, client)
        with _olf_query(cfg, client) as start:
            outputs = {}
            for output_format in ("table", "csv", "json"):
                process = start(sql, output_format)
                outputs[output_format], errors = _finish(process, 180)
                if process.returncode != 0:
                    raise E2EError(f"olf query --format {output_format} exited {process.returncode}: {errors[-300:]}")
            refused = start(f'select count(*) from lake."{silver_schema}"."{silver_table}"', "table")
            printed, errors = _finish(refused, 180)
        # The same claim: the CLI ran as the same person, on their pod.
        if (after := _settled_claim(cfg, client)).name != claim.name:
            raise E2EError(f"olf query ran on claim {after.name}, not the analyst's {claim.name}")
    problems = output_problems(outputs, rows)
    if refused.returncode != 1 or printed or not any(marker in errors for marker in NOT_GRANTED):
        problems.append(f"the Silver read: exit {refused.returncode}, not Polaris's refusal: {errors[-300:]}")
    _raise(problems)
    log.info(f"  table, csv and json of {len(rows)} rows of {schema}.{table}; Silver refused with exit 1")


def _wait_until_stopped(cfg: E2EConfig, stage: str, claim: Claim) -> str:
    """How the statement stopped on the server: its pod was ended, or the pod stopped computing."""
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        live = next((c for c in claims(cfg, stage) if c.name == claim.name), None)
        if live is None or live.shutdown <= datetime.now(UTC):
            _wait_for_pod_end(cfg, stage, claim)
            return "the gateway ended its pod"
        if _pod_exists(cfg, stage, claim.sandbox) and (used := _cores(cfg, stage, claim.sandbox)) < IDLE_CORES:
            return f"the pod is idle ({used:.2f} cores)"
    raise E2EError(f"pod {claim.sandbox} still computes 60 s after the cancel")


@diagnosed
def check_duckdb_cli_interrupt(cfg: E2EConfig) -> None:
    log.step("Interrupting a running olf query with SIGINT...")
    with _people(cfg) as client:
        _analyst_pod(cfg, client)
        claim = _settled_claim(cfg, client)
        with _olf_query(cfg, client) as start:
            process = start(SLOW_SQL, "table")
            try:
                _wait_until_busy(cfg, client.stage, claim.sandbox, SUBMITTED_SAMPLES, lambda: process.poll() is None)
                process.send_signal(signal.SIGINT)
            except BaseException:
                process.kill()
                raise
            _, errors = _finish(process, 60)
        _raise(interrupt_problems(process.returncode, errors))
        how = _wait_until_stopped(cfg, client.stage, claim)
        again, _ = client.read_all(ANALYST, client.submit(ANALYST, "select 2"))
        if again != [[2]]:
            raise E2EError(f"the query after Ctrl-C returned {again}")
    log.info(f"  exit {INTERRUPTED}, 'query cancelled'; {how}; the next query ran")


def _cancel_then_query(cfg: E2EConfig, client: Client, query_id: str, claim: Claim) -> str:
    """Seconds from DELETE to the same person's next answered query, and whether that took a new pod."""
    started = time.monotonic()
    client.expect(ANALYST, "DELETE", client.queries(f"/{query_id}"))
    again, _ = client.read_all(ANALYST, client.submit(ANALYST, "select 2"))
    seconds = time.monotonic() - started
    if again != [[2]]:
        raise E2EError(f"the query after a cancel returned {again}")
    kept = _settled_claim(cfg, client).name == claim.name
    return f"{seconds:.1f} s from DELETE to the next answered query ({'same pod' if kept else 'new pod'})"


@diagnosed
def check_duckdb_cancel_times(cfg: E2EConfig) -> None:
    log.step("Timing a cancel of a statement returning rows, and of one still computing...")
    with _people(cfg) as client:
        _analyst_pod(cfg, client)
        claim = _settled_claim(cfg, client)
        page = client.submit(ANALYST, STREAM_SQL)
        deadline = time.monotonic() + 90
        while not page["rows"] and page["next_cursor"] and time.monotonic() < deadline:
            time.sleep(0.5)
            page = client.expect(
                ANALYST, "GET", client.queries(f"/{page['id']}"), params={"cursor": page["next_cursor"]}
            )
        if not page["rows"] or not page["next_cursor"]:
            raise E2EError("the streaming statement is not part way through its rows; it cannot show a cancel")
        log.info(f"DUCKDB CANCEL, returning rows: {_cancel_then_query(cfg, client, page['id'], claim)}")

        claim = _settled_claim(cfg, client)
        slow = client.submit(ANALYST, SLOW_SQL)
        _wait_until_busy(cfg, client.stage, claim.sandbox, 2)
        log.info(f"DUCKDB CANCEL, still computing: {_cancel_then_query(cfg, client, slow['id'], claim)}")


@diagnosed
def check_duckdb_memory_use(cfg: E2EConfig) -> None:
    """Read from each container's cgroup v2: `memory.current` (page cache and the tmp volume included), `anon` of
    `memory.stat`, and `memory.peak` since the container started."""
    log.step("Reading the pod's memory idle, during and after a heavy aggregation...")
    with _people(cfg) as client:
        pod = _analyst_pod(cfg, client)
        time.sleep(10)
        idle = {name: _memory(cfg, client.stage, pod, name) for name in ("duckdb", "proxy")}
        started, during = time.monotonic(), []
        # The submit is held while the statement computes, so the query runs aside and the memory is read meanwhile.
        with ThreadPoolExecutor(max_workers=1) as pool:
            answer = pool.submit(lambda: client.read_all(ANALYST, client.submit(ANALYST, HEAVY_SQL)))
            while not answer.done():
                during.append(_memory(cfg, client.stage, pod, "duckdb"))
            rows, _ = answer.result()
        seconds = time.monotonic() - started
        if len(rows) != 1 or int(rows[0][0]) != HEAVY_GROUPS:
            raise E2EError(f"the heavy aggregation returned {rows}, expected {HEAVY_GROUPS} groups")
        after = {name: _memory(cfg, client.stage, pod, name) for name in ("duckdb", "proxy")}
    for name in ("duckdb", "proxy"):
        log.info(f"DUCKDB MEMORY, {name} container, MiB: idle {idle[name]}, after {after[name]}")
    log.info(
        f"DUCKDB MEMORY, aggregation: {seconds:.1f} s; highest of {len(during)} reads while it ran, MiB: "
        f"memory.current {max((r['current'] for r in during), default=None)}, "
        f"anon {max((r['anon'] for r in during), default=None)}; memory.peak {after['duckdb']['peak']} MiB"
    )


@diagnosed
def check_duckdb_memory_limit(cfg: E2EConfig) -> None:
    log.step("Running a query past DuckDB's memory limit...")
    with _people(cfg) as client:
        pod = _analyst_pod(cfg, client)
        claim = _settled_claim(cfg, client)
        before = _duckdb_container(cfg, client.stage, pod)
        started = time.monotonic()
        status, message = _attempt(client, OVER_MEMORY_SQL)
        seconds = time.monotonic() - started
        log.info(f"  HTTP {status} after {seconds:.1f} s: {message}")
        _raise(memory_refusal_problems(status, message, seconds, before, _duckdb_container(cfg, client.stage, pod)))
        again, _ = client.read_all(ANALYST, client.submit(ANALYST, "select 2"))
        if again != [[2]]:
            raise E2EError(f"the query after the refusal returned {again}")
        if (after := _settled_claim(cfg, client)).name != claim.name:
            raise E2EError(f"the refused query cost the analyst their pod: {claim.name} became {after.name}")


@diagnosed
def check_duckdb_time_limit(cfg: E2EConfig) -> None:
    """With the gateway's time limit cut to 30 s, a query still computing is stopped and its person told why, while
    another person's query answers. Set on the Deployment and put back, like the idle TTL."""
    log.step(f"Cutting the gateway's time limit to {TIME_LIMIT_SECONDS} s and running a query past it...")
    problems = []
    with _people(cfg) as client:
        previous = _gateway_env_now(cfg, client.stage, TIME_LIMIT_ENV)
        try:
            _set_gateway_env(cfg, client.stage, TIME_LIMIT_ENV, str(TIME_LIMIT_SECONDS))
            client.read_all(ANALYST, _submit_after_restart(client, "select 1"))
            client.subject(ENGINEER)  # signs in before the clock starts
            started = time.monotonic()
            with ThreadPoolExecutor(max_workers=1) as pool:
                answer = pool.submit(_attempt, client, SLOW_SQL)
                other, _ = client.read_all(ENGINEER, client.submit(ENGINEER, "select 1"))
                if other != [[1]] or answer.done():
                    problems.append(f"another person's query did not answer while the slow one ran: {other}")
                status, message = answer.result()
            seconds = time.monotonic() - started
            log.info(f"  HTTP {status} after {seconds:.1f} s: {message}")
            marker = f"it ran longer than {TIME_LIMIT_SECONDS / 60:g} minutes"
            if problem := refusal_problem("the query past the time limit", status, message, (marker,), (400,)):
                problems.append(problem)
            if not TIME_LIMIT_SECONDS <= seconds <= TIME_LIMIT_SECONDS + TIME_LIMIT_GRACE_SECONDS:
                problems.append(f"the query past the {TIME_LIMIT_SECONDS} s limit ended after {seconds:.0f} s")
            again, _ = client.read_all(ANALYST, client.submit(ANALYST, "select 2"))
            if again != [[2]]:
                problems.append(f"the query after the time limit returned {again}")
        finally:
            _set_gateway_env(cfg, client.stage, TIME_LIMIT_ENV, previous)
        # The next check queries at once: wait here for the restarted gateway and the replaced pod's claim.
        client.read_all(ANALYST, _submit_after_restart(client, "select 1"))
        _settled_claim(cfg, client)
    _raise(problems)


# The memory reading wants a pod that has run nothing large, so it follows the cancel that replaces the pod and
# precedes the check that fills its memory.
DUCKDB_LIMIT_CHECKS: tuple[tuple[str, Callable[[E2EConfig], None]], ...] = (
    ("DuckDB olf query: formats and a refused read", check_duckdb_cli),
    ("DuckDB olf query: Ctrl-C stops the statement", check_duckdb_cli_interrupt),
    ("DuckDB cancel times", check_duckdb_cancel_times),
    ("DuckDB pod memory", check_duckdb_memory_use),
    ("DuckDB memory limit refuses a large query", check_duckdb_memory_limit),
    ("DuckDB time limit stops a long query", check_duckdb_time_limit),
)
