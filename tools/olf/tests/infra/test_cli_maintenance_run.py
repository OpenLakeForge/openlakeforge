from __future__ import annotations

import contextlib
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.common import log
from olf.infra import maintenance
from olf.infra.e2e._shell import E2EError

runner = CliRunner()
ROOT = Path(__file__).resolve().parents[4]

_RESULTS = [
    {
        "layer": "silver",
        "schema": "sales_silver",
        "table": "orders",
        "expired_snapshots": 3,
        "orphan_files": 2,
        "orphan_bytes": 2048,
    },
    {"layer": "gold", "schema": "sales_gold", "table": "daily", "expired_snapshots": 4},
]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    shutil.copytree(ROOT / "lakehouse_code", tmp_path / "lakehouse_code")
    profile = tmp_path / "openlakeforge.yaml"
    profile.write_text(
        "apiVersion: openlakeforge.io/v1beta1\nkind: DeploymentProfile\nmetadata:\n  name: run-test\n"
        "spec:\n  provider:\n    type: local\n  preset: slim\n  stages:\n    dev:\n      enabled: true\n"
        "    prod:\n      enabled: true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_a, **_k: None)
    monkeypatch.setattr("olf.infra.contracts.build_contract_env", lambda *_a, **_k: ({}, []))
    monkeypatch.setattr("olf.infra.e2e._runner.prepare_kube_context", lambda _cfg, _kubeconfig: None)
    monkeypatch.setattr(maintenance, "dagster_client", lambda _cfg: contextlib.nullcontext(object()))
    return profile


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Dagster: each launch's op config is recorded; the job answers with one table of each layer it was given."""
    seen: list[dict[str, Any]] = []

    def run_job(_cfg: object, _client: object, config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        log.info("iceberg_maintenance: launched (run-1)")
        seen.append(config)
        return "run-1", {"results": [result for result in _RESULTS if result["layer"] in config["layers"]]}

    monkeypatch.setattr(maintenance, "run_job", run_job)
    return seen


def test_a_dry_run_maintains_both_layers_and_prints_one_row_per_table(project: Path, launched: list) -> None:
    result = runner.invoke(app, ["infra", "maintenance", "run", "--dry-run", "--stage", "prod", "-f", str(project)])

    assert result.exit_code == 0, result.output
    assert launched == [{"dry_run": True, "layers": ["silver", "gold"]}]
    assert "iceberg_maintenance on prod (dry run, nothing deleted)" in result.output
    rows = [line.split() for line in result.output.splitlines() if line.startswith("sales_")]
    # Trino counts no orphan files: a dash, never zero.
    assert rows == [["sales_silver.orders", "3", "2"], ["sales_gold.daily", "4", "-"]]


def test_json_stdout_holds_only_the_report_and_has_a_stable_shape(project: Path, launched: list) -> None:
    result = runner.invoke(app, ["infra", "maintenance", "run", "--layer", "gold", "--json", "-f", str(project)])

    assert result.exit_code == 0, result.output
    assert launched == [{"dry_run": False, "layers": ["gold"]}]
    assert "launched" not in result.stdout
    assert json.loads(result.stdout) == {
        "stage": "dev",
        "job": "iceberg_maintenance",
        "run_id": "run-1",
        "dry_run": False,
        "tables": [
            {
                "layer": "gold",
                "table": "sales_gold.daily",
                "snapshots_expired": 4,
                "orphan_files": None,
                "orphan_bytes": None,
                "error": None,
            }
        ],
    }


def test_a_failed_run_exits_non_zero_with_the_reason(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*_args: object) -> tuple[str, dict[str, Any]]:
        raise E2EError("iceberg_maintenance run run-1 failed: Iceberg maintenance failed for 1 of 2 tables")

    monkeypatch.setattr(maintenance, "run_job", failing)

    result = runner.invoke(app, ["infra", "maintenance", "run", "--layer", "gold", "-f", str(project)])

    assert result.exit_code != 0
    assert "Iceberg maintenance failed for 1 of 2 tables" in result.output


def test_an_unknown_layer_launches_nothing(project: Path, launched: list) -> None:
    result = runner.invoke(app, ["infra", "maintenance", "run", "--layer", "bronze", "-f", str(project)])

    assert result.exit_code != 0
    assert "silver or gold" in result.output
    assert launched == []
