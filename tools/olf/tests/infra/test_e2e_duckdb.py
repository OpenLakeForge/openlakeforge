import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import e2e_cfg

from olf.common.profile import QueryEngine
from olf.infra.e2e import _duckdb, _runner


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


def test_claims_keep_the_subject_and_never_the_quack_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    listing = {
        "items": [
            {
                "metadata": {"name": "duckdb-a-1", "annotations": {_duckdb.SUBJECT_ANNOTATION: "sub-a"}},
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
