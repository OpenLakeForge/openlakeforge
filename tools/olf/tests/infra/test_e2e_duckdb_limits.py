from __future__ import annotations

import contextlib
import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import e2e_cfg

from olf.common.profile import QueryEngine
from olf.infra.e2e import _duckdb, _duckdb_limits, _duckdb_security, _runner

REFUSED = '{"detail":"Out of Memory Error: failed to allocate data of size 16.0 MiB"}'


def test_the_limit_checks_run_before_the_checks_that_end_the_pods(tmp_path: Path) -> None:
    deployment = SimpleNamespace(topology=SimpleNamespace(query_engine=QueryEngine.DUCKDB))
    labels = [a.label for a in _runner.full_assertions(dataclasses.replace(e2e_cfg(tmp_path), deployment=deployment))]
    first_ending = labels.index("DuckDB pod ends at its maximum age")
    for label, _ in (*_duckdb_limits.DUCKDB_LIMIT_CHECKS, *_duckdb_security.DUCKDB_SECURITY_CHECKS):
        assert labels.index(label) < first_ending


def test_the_shutdown_time_must_be_creation_plus_the_maximum_age() -> None:
    created = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    now, idle = created + timedelta(seconds=60), timedelta(seconds=900)

    def claim(after: int) -> _duckdb.Claim:
        return _duckdb.Claim("c", "s", created + timedelta(seconds=after), "box", created)

    assert _duckdb.max_age_problem(claim(150), 150, idle, now) is None
    # Pushed past the cap, by the idle TTL; and short of it.
    assert _duckdb.max_age_problem(claim(960), 150, idle, now)
    assert _duckdb.max_age_problem(claim(100), 150, idle, now)
    # An idle TTL that ends first proves nothing about the cap.
    assert _duckdb.max_age_problem(claim(150), 150, timedelta(seconds=30), now)


def test_only_duckdbs_own_refusal_in_time_and_without_a_restart_passes() -> None:
    before = {"restartCount": 0}
    check = _duckdb_limits.memory_refusal_problems
    assert check(400, REFUSED, 2.0, before, before) == []
    assert check(200, "", 2.0, before, before)
    assert check(400, '{"detail":"the query was stopped: it exceeded its pod\'s memory"}', 2.0, before, before)
    assert check(400, REFUSED, 600.0, before, before)
    killed = {"restartCount": 1, "lastState": {"terminated": {"reason": "OOMKilled"}}}
    assert "OOMKilled" in check(400, REFUSED, 2.0, before, killed)[0]


def test_the_three_formats_must_hold_the_rows_of_the_api() -> None:
    rows = [[1, "a"], [2, None]]
    outputs = {
        "json": '{"id": 1, "name": "a"}\n{"id": 2, "name": null}\n',
        "csv": "id,name\n1,a\n2,\n",
        "table": "id | name\n---+-----\n1  | a   \n2  | NULL\n(2 rows)\n",
    }
    assert _duckdb_limits.output_problems(outputs, rows) == []
    for name, wrong in (("json", '{"id": 1, "name": "a"}\n'), ("csv", "id,name\n1,a\n"), ("table", "id | name\n")):
        assert _duckdb_limits.output_problems({**outputs, name: wrong}, rows)
    # The right header and row count over wrong cells.
    for right, wrong in (("NULL", "None"), ("1  | a", "1  | b")):
        table = outputs["table"].replace(right, wrong)
        assert _duckdb_limits.output_problems({**outputs, "table": table}, rows) == [
            "--format table does not hold the rows of --format json"
        ]


def test_an_interrupted_query_exits_130_and_says_it_was_cancelled() -> None:
    assert _duckdb_limits.interrupt_problems(130, "query cancelled\n") == []
    assert _duckdb_limits.interrupt_problems(1, "query cancelled\n")
    assert _duckdb_limits.interrupt_problems(130, "interrupted before the query had an id to cancel")


def test_olf_query_gets_the_profile_file_the_run_was_given(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(_duckdb_limits, "load_provider_contracts_or_raise", lambda _cfg: {"shared": {"identity": {}}})
    monkeypatch.setattr(_duckdb_limits, "user_trust_environment", lambda _route: contextlib.nullcontext())
    monkeypatch.setattr(_duckdb_limits, "cli_instance", lambda _identity: None)
    monkeypatch.setattr(_duckdb_limits, "_sign_in", lambda *_args: None)
    monkeypatch.setattr(_duckdb_limits.ProcessRunner, "popen", lambda _self, argv, **_kwargs: commands.append(argv))
    client = SimpleNamespace(api=SimpleNamespace(route=None), stage="uat")
    project = SimpleNamespace(paths=SimpleNamespace(project=SimpleNamespace(root=tmp_path)))
    custom = tmp_path / "custom.yaml"

    for profile_file in (custom, None):
        cfg = dataclasses.replace(e2e_cfg(tmp_path), deployment=project, profile_file=profile_file)
        with _duckdb_limits._olf_query(cfg, client) as start:
            start("select 1", "csv")

    assert [argv[argv.index("--profile-file") + 1] for argv in commands] == [
        str(custom),
        str(tmp_path / "openlakeforge.yaml"),
    ]
    assert [argv[argv.index("--stage") + 1] for argv in commands] == ["uat", "uat"]


def test_cpu_and_memory_are_read_from_the_cgroup_files() -> None:
    cpu = "usage_usec 1000000\nuser_usec 1\nusage_usec 3000000\nuser_usec 2\n"
    assert _duckdb_limits.cores_used(cpu) == 2.0
    memory = f"{300 << 20}\n{900 << 20}\nanon {200 << 20}\nfile 1\n"
    assert _duckdb_limits.memory_reading(memory) == {"current": 300, "anon": 200, "peak": 900}
