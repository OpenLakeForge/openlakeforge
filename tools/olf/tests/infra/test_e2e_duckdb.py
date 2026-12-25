from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import e2e_cfg

from olf.common.profile import QueryEngine
from olf.infra.e2e import _duckdb, _runner
from olf.infra.e2e._shell import E2EError


def _cfg(tmp_path: Path, engine: QueryEngine):
    deployment = SimpleNamespace(topology=SimpleNamespace(query_engine=engine))
    return dataclasses.replace(e2e_cfg(tmp_path), deployment=deployment)


def test_the_duckdb_checks_run_only_for_a_duckdb_stack(tmp_path: Path) -> None:
    labels = {a.label for a in _runner.full_assertions(_cfg(tmp_path, QueryEngine.DUCKDB))}
    assert {label for label, _ in _duckdb.DUCKDB_CHECKS} <= labels
    assert not {label for label, _ in _duckdb.DUCKDB_CHECKS} & {
        a.label for a in _runner.full_assertions(_cfg(tmp_path, QueryEngine.TRINO))
    }
    assert not {label for label, _ in _duckdb.DUCKDB_CHECKS} & {
        a.label for a in _runner.full_assertions(e2e_cfg(tmp_path))
    }


def test_the_checks_are_skipped_where_dex_uses_the_real_github(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ran: list[bool] = []
    check = _duckdb.diagnosed(lambda _cfg: ran.append(True))
    monkeypatch.setattr(_duckdb, "dex_points_at_stub", lambda _cfg: False)
    check(e2e_cfg(tmp_path))
    assert ran == []
    monkeypatch.setattr(_duckdb, "dex_points_at_stub", lambda _cfg: True)
    check(e2e_cfg(tmp_path))
    assert ran == [True]


def test_claims_keep_the_subject_and_never_the_quack_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    listing = {
        "items": [
            {
                "metadata": {
                    "name": "duckdb-a-1",
                    "annotations": {
                        _duckdb.SUBJECT_ANNOTATION: "sub-a",
                        _duckdb.CREATED_ANNOTATION: "2026-12-22T02:00:00Z",
                    },
                },
                "spec": {
                    "env": [{"name": "QUACK_TOKEN", "value": "secret-token"}],
                    "lifecycle": {"shutdownTime": "2026-12-22T10:00:00Z"},
                },
                "status": {"sandbox": {"name": "box-a"}},
            },
            {
                "metadata": {"name": "duckdb-b-1", "deletionTimestamp": "2026-12-22T09:00:00Z"},
                "spec": {"lifecycle": {"shutdownTime": "2026-12-22T09:00:00Z"}},
            },
        ]
    }
    monkeypatch.setattr(_duckdb, "kubectl", lambda *_args, **_kwargs: json.dumps(listing))

    found = _duckdb.claims(e2e_cfg(tmp_path), "dev")

    assert [(c.name, c.subject, c.sandbox) for c in found] == [("duckdb-a-1", "sub-a", "box-a")]
    assert "secret-token" not in repr(found)


def test_after_a_restart_only_an_unreachable_gateway_is_waited_out(monkeypatch: pytest.MonkeyPatch) -> None:
    def client(*replies: tuple[int, str]) -> SimpleNamespace:
        left = [SimpleNamespace(status_code=code, text=text, json=lambda: {"id": "q"}) for code, text in replies]
        return SimpleNamespace(call=lambda *_a, **_k: left.pop(0), queries=lambda: "/queries")

    monkeypatch.setattr(_duckdb.time, "sleep", lambda _seconds: None)
    gone = (502, "the query gateway for stage 'dev' is unreachable")
    assert _duckdb._submit_after_restart(client(gone, (200, "")), "select 1") == {"id": "q"}
    for other in ((502, "the query gateway for stage 'dev' answered with an error"), (503, "unavailable")):
        with pytest.raises(E2EError, match=str(other[0])):
            _duckdb._submit_after_restart(client(other, (200, "")), "select 1")


def test_a_restart_is_over_only_once_no_gateway_pod_is_terminating(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = {"metadata": {"deletionTimestamp": "2026-12-23T13:42:04Z"}}
    listings = [{"items": [old, {"metadata": {}}]}, {"items": [{"metadata": {}}]}]
    monkeypatch.setattr(_duckdb, "kubectl", lambda *_args, **_kwargs: json.dumps(listings.pop(0)))
    monkeypatch.setattr(_duckdb.time, "sleep", lambda _seconds: None)

    _duckdb._wait_for_old_gateway(e2e_cfg(tmp_path), "olf-dev-query")

    assert listings == []
