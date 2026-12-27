import json
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

pytest.importorskip("dagster")

from dagster import (
    AssetCheckResult,
    AssetCheckSeverity,
    AssetCheckSpec,
    AssetKey,
    AssetOut,
    DefaultScheduleStatus,
    Definitions,
    Failure,
    asset,
    define_asset_job,
    in_process_executor,
    materialize,
    multi_asset,
)
from openlakeforge_core import FULL_REFRESH_TAG, full_refresh_tags
from openlakeforge_core.job_profiles import JobResources, JobSize, SizeCatalog
from openlakeforge_core.quality import PipelineOutcome, QualityManifest, QualityOutcome, QualityResult
from openlakeforge_runtime import product_dagster, run_evidence
from openlakeforge_runtime.bronze_csv import BronzeLoadResult
from openlakeforge_runtime.dbt_quality import DbtRunEvidence
from openlakeforge_runtime.floe_quality import FloeCheckEvidence, FloeEntityEvidence
from openlakeforge_runtime.product_dagster import (
    ProductCadence,
    ProductDefinitionSpec,
    ResolvedProductInputs,
    SourceDefinitionSpec,
    build_source_definitions,
    build_stage_schedules,
)

_SPEC = ProductDefinitionSpec(
    domain="sales",
    product="revenue",
    silver_inputs=("orders",),
    bronze_inputs=(("shop", "orders"),),
    gold_assets=("daily",),
)


def test_spec_names_the_job_and_selects_its_folder_of_the_gold_project() -> None:
    assert _SPEC.job_name == "revenue_pipeline"
    assert _SPEC.dbt_project_dir.parts[-2:] == ("lakehouse_code", "gold")
    assert _SPEC.dbt_select == "group:revenue"


def test_only_prod_gets_a_daily_schedule_and_it_is_stopped() -> None:
    (schedule,) = build_stage_schedules(_SPEC, stage=" PROD ")

    assert (schedule.name, schedule.job_name, schedule.cron_schedule) == (
        "revenue_daily",
        "revenue_pipeline",
        "0 3 * * *",
    )
    assert schedule.default_status == DefaultScheduleStatus.STOPPED


def test_a_declared_cadence_sets_the_prod_schedule_and_it_is_still_stopped() -> None:
    spec = ProductDefinitionSpec(
        domain="sales", product="revenue", cadence=ProductCadence("0 * * * *", timezone="Europe/Paris")
    )

    (schedule,) = build_stage_schedules(spec, stage="prod")

    assert (schedule.cron_schedule, schedule.execution_timezone) == ("0 * * * *", "Europe/Paris")
    assert schedule.default_status == DefaultScheduleStatus.STOPPED
    assert build_stage_schedules(spec, stage="dev") == []


def test_a_cadence_that_is_enabled_in_prod_gets_a_running_schedule_there_only() -> None:
    spec = ProductDefinitionSpec(
        domain="sales", product="revenue", cadence=ProductCadence("0 * * * *", enabled_in_prod=True)
    )

    (schedule,) = build_stage_schedules(spec, stage="prod")

    assert schedule.default_status == DefaultScheduleStatus.RUNNING
    for stage in ("dev", "uat", ""):
        assert build_stage_schedules(spec, stage=stage) == []


def test_a_manual_only_cadence_cannot_be_enabled_in_prod() -> None:
    with pytest.raises(ValueError, match="manual-only"):
        ProductCadence(cron=None, enabled_in_prod=True)


def test_a_manual_cadence_defines_no_schedule_in_prod() -> None:
    spec = ProductDefinitionSpec(domain="sales", product="revenue", cadence=ProductCadence(cron=None))

    assert build_stage_schedules(spec, stage="prod") == []


def test_an_invalid_cadence_is_refused_when_the_schedule_is_built() -> None:
    spec = ProductDefinitionSpec(domain="sales", product="revenue", cadence=ProductCadence("not a cron"))

    with pytest.raises(Exception, match="cron"):
        build_stage_schedules(spec, stage="prod")


@pytest.mark.parametrize("stage", ["dev", "uat", "", "staging"])
def test_other_stages_get_no_schedule(stage: str) -> None:
    assert build_stage_schedules(_SPEC, stage=stage) == []


def test_the_stage_defaults_to_the_one_the_activation_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_STAGE", "prod")
    assert len(build_stage_schedules(_SPEC)) == 1

    monkeypatch.delenv("OPENLAKEFORGE_STAGE")
    assert build_stage_schedules(_SPEC) == []


def _source(loaded: list[tuple[str, ...]]) -> SourceDefinitionSpec:
    def loader(resources: tuple[str, ...]) -> dict[str, BronzeLoadResult]:
        loaded.append(resources)
        return {
            r: BronzeLoadResult(entity=r, rows=2, uri=f"s3://bronze/shop/{r}.csv", source_file=f"{r}.csv")
            for r in resources
        }

    return SourceDefinitionSpec(source="shop", resources=("orders", "customers"), bronze_loader=loader)


def test_materializing_a_source_loads_every_resource_and_restores_the_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DAGSTER_RUN_ID", raising=False)
    loaded: list[tuple[str, ...]] = []
    assets = list(build_source_definitions(_source(loaded)).assets)

    result = materialize(assets)

    assert result.success
    assert loaded == [("orders", "customers")]
    assert "DAGSTER_RUN_ID" not in os.environ


def test_a_subset_run_loads_only_the_selected_resources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DAGSTER_RUN_ID", "outer")
    loaded: list[tuple[str, ...]] = []
    assets = list(build_source_definitions(_source(loaded)).assets)

    result = materialize(assets, selection=["shop/orders"])

    assert result.success
    assert loaded == [("orders",)]
    assert os.environ["DAGSTER_RUN_ID"] == "outer"


def test_a_bronze_full_refresh_loads_incrementally_and_extracts_nothing_again() -> None:
    """A full refresh re-ingests the Bronze already landed; the loader is not asked to start over."""
    loaded: list[tuple[str, ...]] = []
    assets = list(build_source_definitions(_source(loaded)).assets)

    result = materialize(assets, tags=full_refresh_tags("bronze"))

    assert result.success
    assert loaded == [("orders", "customers")]


def test_malformed_refresh_tags_fail_before_anything_loads() -> None:
    loaded: list[tuple[str, ...]] = []
    assets = list(build_source_definitions(_source(loaded)).assets)

    result = materialize(assets, tags={FULL_REFRESH_TAG: "bronze"}, raise_on_error=False)

    assert not result.success
    assert loaded == []


class _Log:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def info(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        self.errors.append(message)


def test_dbt_artifacts_upload_only_the_files_the_run_produced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "manifest.json").write_text("{}")
    (tmp_path / "dbt.log").write_text("log")
    uploaded: list[tuple[str, str, str]] = []

    def upload(path: Path, *, base_uri: str, relative_key: str) -> str:
        uploaded.append((path.name, base_uri, relative_key))
        return f"{base_uri}/{relative_key}"

    monkeypatch.setenv("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI", "s3://ops/runs")
    monkeypatch.setattr(run_evidence, "upload_file_to_base_uri", upload)

    run_evidence._upload_dbt_artifacts(SimpleNamespace(run_id="r1", log=_Log()), _SPEC, tmp_path)

    assert sorted(uploaded) == [
        ("dbt.log", "s3://ops/runs", "dbt/sales/revenue/r1/logs/dbt.log"),
        ("manifest.json", "s3://ops/runs", "dbt/sales/revenue/r1/target/manifest.json"),
    ]


def test_dbt_artifacts_are_skipped_with_a_warning_when_no_destination_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI", raising=False)
    monkeypatch.setattr(run_evidence, "upload_file_to_base_uri", lambda *a, **k: pytest.fail("uploaded"))
    context = SimpleNamespace(run_id="r1", log=_Log())

    run_evidence._upload_dbt_artifacts(context, _SPEC, tmp_path)

    assert "OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI is not set" in context.log.warnings[0]


class _DbtBuildFailed(Exception):
    pass


def _failing_build():
    yield "materialized"
    raise _DbtBuildFailed("model orders failed")


def _ops_store(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> dict[str, str]:
    store: dict[str, str] = {}

    def upload(path: Path, *, base_uri: str, relative_key: str) -> str:
        if fail:
            raise OSError("ops store unreachable")
        store[relative_key] = path.read_text()
        return f"{base_uri}/{relative_key}"

    monkeypatch.setenv("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI", "s3://ops/runs")
    monkeypatch.setattr(run_evidence, "upload_file_to_base_uri", upload)
    return store


def _drain(target_paths: list[Path], context: SimpleNamespace) -> None:
    for _ in run_evidence._retaining_artifacts_on_failure(context, _SPEC, target_paths, _failing_build()):
        pass


def test_a_failed_dbt_build_still_uploads_its_artifacts_and_raises_the_dbt_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "run_results.json").write_text('{"results": []}')
    store = _ops_store(monkeypatch)

    with pytest.raises(_DbtBuildFailed, match="model orders failed"):
        _drain([tmp_path], SimpleNamespace(run_id="r1", log=_Log()))

    assert store == {"dbt/sales/revenue/r1/target/run_results.json": '{"results": []}'}


def test_a_failed_build_without_run_results_leaves_an_incomplete_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "dbt.log").write_text("boom")
    store = _ops_store(monkeypatch)

    with pytest.raises(_DbtBuildFailed):
        _drain([tmp_path], SimpleNamespace(run_id="r1", log=_Log()))

    marker = json.loads(store["dbt/sales/revenue/r1/artifacts_incomplete.json"])
    assert marker["status"] == "artifacts_incomplete"
    assert marker["dagster_run_id"] == "r1"
    assert store["dbt/sales/revenue/r1/logs/dbt.log"] == "boom"


def test_a_later_generation_failing_keeps_the_results_of_the_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "gen1", tmp_path / "gen2"
    first.mkdir()
    second.mkdir()
    (first / "run_results.json").write_text('{"results": [{"unique_id": "model.a"}]}')
    (second / "dbt.log").write_text("gen2 crashed")
    store = _ops_store(monkeypatch)

    with pytest.raises(_DbtBuildFailed):
        _drain([first, second], SimpleNamespace(run_id="r1", log=_Log()))

    assert json.loads(store["dbt/sales/revenue/r1/target/run_results.json"])["results"] == [{"unique_id": "model.a"}]
    assert store["dbt/sales/revenue/r1/logs/dbt.log"] == "gen2 crashed"
    marker = json.loads(store["dbt/sales/revenue/r1/artifacts_incomplete.json"])
    assert marker["generations_without_results"] == [2]


def test_a_build_that_failed_before_any_dbt_invocation_leaves_an_incomplete_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _ops_store(monkeypatch)

    with pytest.raises(_DbtBuildFailed):
        _drain([], SimpleNamespace(run_id="r1", log=_Log()))

    assert list(store) == ["dbt/sales/revenue/r1/artifacts_incomplete.json"]


def test_a_build_that_failed_before_any_dbt_invocation_leaves_the_baked_manifest_to_name_its_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    baked = tmp_path / "manifest.json"
    baked.write_text('{"nodes": {}}')
    store = _ops_store(monkeypatch)

    with pytest.raises(_DbtBuildFailed):
        for _ in run_evidence._retaining_artifacts_on_failure(
            SimpleNamespace(run_id="r1", log=_Log()), _SPEC, [], _failing_build(), baked_manifest=baked
        ):
            pass

    assert store["dbt/sales/revenue/r1/target/manifest.json"] == '{"nodes": {}}'
    assert "dbt/sales/revenue/r1/artifacts_incomplete.json" in store


def test_the_selected_tests_are_recorded_beside_the_dbt_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _ops_store(monkeypatch)

    run_evidence._upload_selected_tests(SimpleNamespace(run_id="r1", log=_Log()), _SPEC, ["test.shop.a", "test.shop.b"])

    assert json.loads(store["dbt/sales/revenue/r1/selected_tests.json"]) == {
        "selected_tests": ["test.shop.a", "test.shop.b"]
    }


def test_a_failing_selected_tests_upload_is_logged_and_does_not_stop_the_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ops_store(monkeypatch, fail=True)
    context = SimpleNamespace(run_id="r1", log=_Log())

    run_evidence._upload_selected_tests(context, _SPEC, ["test.shop.a"])

    assert "ops store unreachable" in context.log.errors[0]


def test_the_dbt_error_survives_a_failing_upload_and_the_upload_failure_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "run_results.json").write_text("{}")
    _ops_store(monkeypatch, fail=True)
    context = SimpleNamespace(run_id="r1", log=_Log())

    with pytest.raises(_DbtBuildFailed, match="model orders failed"):
        _drain([tmp_path], context)

    assert "ops store unreachable" in context.log.errors[0]


def test_a_successful_build_uploads_nothing_by_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _ops_store(monkeypatch)

    events = list(run_evidence._retaining_artifacts_on_failure(None, _SPEC, [], iter(["a", "b"])))

    assert events == ["a", "b"]
    assert store == {}


def _fake_maintain(monkeypatch: pytest.MonkeyPatch, results: list[dict]) -> list[dict]:
    calls: list[dict] = []

    def maintain(config_path: str, **kwargs: object) -> list[dict]:
        calls.append({"config_path": config_path, **kwargs})
        return results

    monkeypatch.setattr(product_dagster.floe, "maintain", maintain)
    monkeypatch.setattr(product_dagster, "_floe_profile", lambda: "/profile.yml")
    return calls


_MAINTAINED = [
    {"entity": "orders", "expired_snapshots": 2, "orphan_files": ["a", "b"], "orphan_bytes": 30},
    {"entity": "accounts", "expired_snapshots": 1, "orphan_files": [], "orphan_bytes": 0},
]


def test_maintenance_runs_floe_with_its_retention_defaults_and_reports_the_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_maintain(monkeypatch, _MAINTAINED)

    result = product_dagster._silver_maintenance_job().execute_in_process()

    assert result.success
    assert calls == [
        {
            "config_path": str(product_dagster.FLOE_PROJECT),
            "profile_path": "/profile.yml",
            "older_than_days": 7,
            "retain_last": 10,
            "orphan_delay_days": 3,
            "dry_run": False,
        }
    ]
    (output,) = (event for event in result.all_events if event.event_type_value == "STEP_OUTPUT")
    metadata = {key: value.value for key, value in output.step_output_data.metadata.items()}
    assert metadata["expired_snapshots"] == 3
    assert metadata["orphan_files"] == 2
    assert metadata["orphan_bytes"] == 30
    assert metadata["dry_run"] is False
    assert metadata["tables"] == _MAINTAINED


def test_run_config_sets_dry_run_and_the_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_maintain(monkeypatch, [])
    config = {"dry_run": True, "older_than_days": 14, "retain_last": 20, "orphan_delay_days": 5}

    result = product_dagster._silver_maintenance_job().execute_in_process(
        run_config={"ops": {"maintain_silver": {"config": config}}}
    )

    assert result.success
    assert {key: calls[0][key] for key in config} == config


def test_a_floe_refusal_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(config_path: str, **kwargs: object) -> list[dict]:
        raise RuntimeError("below the retention floor")

    monkeypatch.setattr(product_dagster.floe, "maintain", refuse)
    monkeypatch.setattr(product_dagster, "_floe_profile", lambda: "/profile.yml")

    assert not product_dagster._silver_maintenance_job().execute_in_process(raise_on_error=False).success


def test_the_maintenance_job_is_scheduled_only_in_prod_and_stopped() -> None:
    for stage in ("dev", "uat", ""):
        definitions = product_dagster.build_maintenance_definitions(stage=stage)
        assert definitions.resolve_job_def("silver_maintenance")
        assert not definitions.schedules

    (schedule,) = product_dagster.build_maintenance_definitions(stage="prod").schedules
    assert schedule.job_name == "silver_maintenance"
    assert schedule.default_status == DefaultScheduleStatus.STOPPED


class _FakeTrino:
    """Answers the table listing and counts; records every other statement; fails those matching `fail_on`."""

    def __init__(self, tables: list[str], *, fail_on: str = "") -> None:
        self.tables, self.fail_on, self.statements = tables, fail_on, []

    def cursor(self) -> "_FakeTrino":
        return self

    def execute(self, sql: str) -> None:
        self.statements.append(sql)
        self._sql = sql
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("trino unavailable")

    def fetchall(self) -> list[tuple]:
        if "information_schema.tables" in self._sql:
            return [(name,) for name in self.tables]
        return [(4,)] if "count(*)" in self._sql else []


def _gold(monkeypatch: pytest.MonkeyPatch, trino: _FakeTrino) -> None:
    monkeypatch.setattr(product_dagster.gold_maintenance, "connect", lambda: trino)
    monkeypatch.setattr(product_dagster.gold_maintenance, "gold_schemas", lambda root: ["sales_gold"])


def _gold_metadata(result) -> dict:
    (output,) = (event for event in result.all_events if event.event_type_value == "STEP_OUTPUT")
    return {key: value.value for key, value in output.step_output_data.metadata.items()}


def test_gold_maintenance_expires_then_removes_orphans_of_each_table(monkeypatch: pytest.MonkeyPatch) -> None:
    trino = _FakeTrino(["daily", "weekly"])
    _gold(monkeypatch, trino)

    result = product_dagster._gold_maintenance_job().execute_in_process()

    assert result.success
    assert trino.statements[1:] == [
        'ALTER TABLE "sales_gold"."daily" EXECUTE expire_snapshots(retention_threshold => \'7d\', retain_last => 10)',
        'ALTER TABLE "sales_gold"."daily" EXECUTE remove_orphan_files(retention_threshold => \'7d\')',
        'ALTER TABLE "sales_gold"."weekly" EXECUTE expire_snapshots(retention_threshold => \'7d\', retain_last => 10)',
        'ALTER TABLE "sales_gold"."weekly" EXECUTE remove_orphan_files(retention_threshold => \'7d\')',
    ]
    assert _gold_metadata(result)["tables"] == 2


def test_gold_dry_run_counts_snapshots_past_the_window_and_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    trino = _FakeTrino(["daily"])
    _gold(monkeypatch, trino)

    result = product_dagster._gold_maintenance_job().execute_in_process(
        run_config={"ops": {"maintain_gold": {"config": {"dry_run": True, "older_than_days": 14}}}}
    )

    assert result.success
    assert not any("EXECUTE" in statement for statement in trino.statements)
    assert "daily$snapshots" in trino.statements[1] and "INTERVAL '14' DAY" in trino.statements[1]
    metadata = _gold_metadata(result)
    assert metadata["snapshots_past_window"] == 4
    assert metadata["results"][0]["snapshots_past_window"] == 4


@pytest.mark.parametrize("key", ["older_than_days", "orphan_delay_days"])
def test_gold_retention_below_trinos_minimum_fails_before_touching_a_table(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    trino = _FakeTrino(["daily"])
    _gold(monkeypatch, trino)

    result = product_dagster._gold_maintenance_job().execute_in_process(
        run_config={"ops": {"maintain_gold": {"config": {key: 6}}}}, raise_on_error=False
    )

    assert not result.success
    assert trino.statements == []


def test_an_interrupted_gold_table_fails_the_run_after_the_other_tables_are_maintained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trino = _FakeTrino(["daily", "weekly"], fail_on='"daily" EXECUTE expire_snapshots')
    _gold(monkeypatch, trino)

    result = product_dagster._gold_maintenance_job().execute_in_process(raise_on_error=False)

    assert not result.success
    assert any('"weekly" EXECUTE remove_orphan_files' in statement for statement in trino.statements)
    assert not any('"daily" EXECUTE remove_orphan_files' in statement for statement in trino.statements)


def test_the_gold_job_is_scheduled_only_in_prod_and_stopped() -> None:
    for stage in ("dev", "uat", ""):
        definitions = product_dagster.build_gold_maintenance_definitions(stage=stage)
        assert definitions.resolve_job_def("gold_maintenance")
        assert not definitions.schedules

    (schedule,) = product_dagster.build_gold_maintenance_definitions(stage="prod").schedules
    assert (schedule.name, schedule.job_name) == ("gold_maintenance_weekly", "gold_maintenance")
    assert schedule.default_status == DefaultScheduleStatus.STOPPED


class _FakeCatalog:
    """Lists `tables` per namespace (a missing namespace raises); loading a table returns its identifier."""

    def __init__(self, tables: dict[str, list[str]]) -> None:
        self.tables = tables

    def list_tables(self, namespace: str) -> list[tuple[str, ...]]:
        from pyiceberg.exceptions import NoSuchNamespaceError

        if namespace not in self.tables:
            raise NoSuchNamespaceError(namespace)
        return [(namespace, name) for name in self.tables[namespace]]

    def load_table(self, identifier: tuple[str, ...]) -> tuple[str, ...]:
        return identifier


def _gold_pyiceberg(monkeypatch: pytest.MonkeyPatch, tables: dict[str, list[str]], *, fail_on: str = "") -> list[dict]:
    calls: list[dict] = []

    def maintain_table(table: tuple[str, ...], **kwargs: Any) -> dict:
        calls.append({"table": ".".join(table), **kwargs})
        if fail_on in table:
            raise RuntimeError("orphan scan missed the current metadata")
        return {"expired_snapshots": 3, "orphan_files": ["a", "b"], "orphan_bytes": 20}

    monkeypatch.setattr(product_dagster.floe, "maintain_table", maintain_table)
    monkeypatch.setattr(product_dagster.gold_maintenance, "open_catalog", lambda: _FakeCatalog(tables))
    monkeypatch.setattr(product_dagster.gold_maintenance, "storage_definition", lambda: "gold-store")
    monkeypatch.setattr(
        product_dagster.gold_maintenance, "connect", lambda: pytest.fail("a Polaris stage must not reach Trino")
    )
    monkeypatch.setattr(product_dagster.gold_maintenance, "gold_schemas", lambda root: ["sales_gold"])
    monkeypatch.setenv("OPENLAKEFORGE_CATALOG_IMPLEMENTATION", "catalog.iceberg_rest.polaris")
    return calls


@pytest.mark.parametrize(
    ("implementation", "expected"),
    [
        ("catalog.iceberg_rest.polaris", True),  # local, onprem, scaleway, ovhcloud
        ("catalog.iceberg_rest.polaris_on_aks", False),  # azure reports a Polaris provider too
        ("catalog.aws_glue", False),  # aws
        ("", False),
    ],
)
def test_pyiceberg_maintains_gold_only_on_the_polaris_catalog(
    monkeypatch: pytest.MonkeyPatch, implementation: str, expected: bool
) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_CATALOG_IMPLEMENTATION", implementation)

    assert product_dagster.gold_maintenance.uses_pyiceberg() is expected


def test_gold_on_polaris_is_maintained_with_floe_for_each_table_of_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _gold_pyiceberg(monkeypatch, {"sales_gold": ["weekly", "daily"]})

    result = product_dagster._gold_maintenance_job().execute_in_process()

    assert result.success
    assert [call["table"] for call in calls] == ["sales_gold.daily", "sales_gold.weekly"]
    assert calls[0] | {"table": None} == {
        "table": None,
        "storage": "gold-store",
        "older_than_days": 7,
        "retain_last": 10,
        "orphan_delay_days": 7,
        "dry_run": False,
    }
    assert _gold_metadata(result)["tables"] == 2
    assert _gold_metadata(result)["tool"] == "pyiceberg"


def test_gold_dry_run_on_polaris_reports_snapshots_orphan_files_and_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gold_pyiceberg(monkeypatch, {"sales_gold": ["daily"]})

    result = product_dagster._gold_maintenance_job().execute_in_process(
        run_config={"ops": {"maintain_gold": {"config": {"dry_run": True}}}}
    )

    assert result.success
    assert calls[0]["dry_run"] is True
    metadata = _gold_metadata(result)
    assert (metadata["snapshots_past_window"], metadata["orphan_files"], metadata["orphan_bytes"]) == (3, 2, 20)
    assert metadata["results"][0]["orphan_files"] == 2


def test_a_gold_namespace_not_created_yet_has_no_tables_to_maintain(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gold_pyiceberg(monkeypatch, {})

    result = product_dagster._gold_maintenance_job().execute_in_process()

    assert result.success
    assert calls == []
    assert _gold_metadata(result)["tables"] == 0


def test_a_failed_gold_table_on_polaris_fails_the_run_after_the_others_are_maintained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _gold_pyiceberg(monkeypatch, {"sales_gold": ["daily", "weekly"]}, fail_on="daily")

    result = product_dagster._gold_maintenance_job().execute_in_process(raise_on_error=False)

    assert not result.success
    assert [call["table"] for call in calls] == ["sales_gold.daily", "sales_gold.weekly"]


_COMPACT = {"ops": {"maintain_gold": {"config": {"compact": True}}}}


def test_gold_is_compacted_only_when_asked_and_before_floe_expires_snapshots(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gold_pyiceberg(monkeypatch, {"sales_gold": ["daily"]})
    floe_calls_before: list[int] = []

    def compact_gold(catalog: Any, schemas: list[str], *, dry_run: bool, log: Any) -> list[dict]:
        floe_calls_before.append(len(calls))
        return [{"schema": "sales_gold", "table": "daily", "dry_run": dry_run, "compaction": "succeeded"}]

    monkeypatch.setattr(product_dagster.gold_compaction, "compact_gold", compact_gold)

    default = product_dagster._gold_maintenance_job().execute_in_process()
    assert floe_calls_before == []
    assert "compaction" not in _gold_metadata(default)

    calls.clear()
    asked = product_dagster._gold_maintenance_job().execute_in_process(run_config=_COMPACT)
    assert asked.success
    assert floe_calls_before == [0]
    assert _gold_metadata(asked)["compaction"][0]["compaction"] == "succeeded"


def test_a_failed_compaction_fails_the_run_after_floe_maintained_the_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gold_pyiceberg(monkeypatch, {"sales_gold": ["daily"]})

    def compact_gold(*args: Any, **kwargs: Any) -> list[dict]:
        raise RuntimeError("bergman plan exited 1")

    monkeypatch.setattr(product_dagster.gold_compaction, "compact_gold", compact_gold)

    result = product_dagster._gold_maintenance_job().execute_in_process(run_config=_COMPACT, raise_on_error=False)

    assert not result.success
    assert [call["table"] for call in calls] == ["sales_gold.daily"]


def test_compaction_is_refused_where_polaris_does_not_catalog_gold(monkeypatch: pytest.MonkeyPatch) -> None:
    trino = _FakeTrino(["daily"])
    _gold(monkeypatch, trino)
    monkeypatch.setenv("OPENLAKEFORGE_CATALOG_IMPLEMENTATION", "catalog.aws_glue")

    result = product_dagster._gold_maintenance_job().execute_in_process(run_config=_COMPACT, raise_on_error=False)

    assert not result.success
    assert trino.statements == []


def test_gold_on_aws_still_goes_through_trino(monkeypatch: pytest.MonkeyPatch) -> None:
    trino = _FakeTrino(["daily"])
    _gold(monkeypatch, trino)
    monkeypatch.setenv("OPENLAKEFORGE_CATALOG_IMPLEMENTATION", "catalog.aws_glue")
    monkeypatch.setattr(
        product_dagster.gold_maintenance, "open_catalog", lambda: pytest.fail("Glue stages have no Polaris")
    )

    result = product_dagster._gold_maintenance_job().execute_in_process()
    assert result.success
    assert any("EXECUTE expire_snapshots" in statement for statement in trino.statements)
    assert _gold_metadata(result)["tool"] == "trino"


def test_gold_connects_with_the_dbt_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    trino = SimpleNamespace(
        dbapi=SimpleNamespace(connect=lambda **kwargs: seen.update(kwargs)),
        auth=SimpleNamespace(BasicAuthentication=lambda user, password: (user, password)),
    )
    monkeypatch.setitem(__import__("sys").modules, "trino", trino)
    monkeypatch.setattr(product_dagster.gold_maintenance, "mint_token", lambda: "polaris-token")
    for name, value in {
        "OPENLAKEFORGE_QUERY_TRINO_HOST": "trino",
        "OPENLAKEFORGE_QUERY_TRINO_PORT": "8080",
        "OPENLAKEFORGE_DBT_TRINO_USER": "olf-prod-runtime",
        "OPENLAKEFORGE_CATALOG_NAME": "prod_cat",
    }.items():
        monkeypatch.setenv(name, value)

    product_dagster.gold_maintenance.connect()

    assert seen == {
        "host": "trino",
        "port": 8080,
        "user": "olf-prod-runtime",
        "catalog": "prod_cat",
        "http_scheme": "http",
        "extra_credential": [("token", "polaris-token")],
    }


# What the example products listed by hand before the spec derived it.
_EXAMPLES = {
    ("sales", "order_revenue"): ProductDefinitionSpec(
        domain="sales",
        product="order_revenue",
        # Its marts read sales_core through ref(), so the product loads no Silver of its own.
        silver_inputs=(),
        bronze_inputs=(),
        gold_assets=(
            "mart_order_revenue_by_day",
            "mart_order_revenue_by_channel",
            "mart_order_revenue_margin_by_product",
            "mart_order_revenue_by_account_segment",
        ),
    ),
    ("sales", "customer_health"): ProductDefinitionSpec(
        domain="sales",
        product="customer_health",
        # Its facts read these Silver tables; the account dimension comes from sales_core through ref().
        silver_inputs=("subscriptions", "support_tickets", "nps_responses"),
        bronze_inputs=tuple(("crm", name) for name in ("subscriptions", "support_tickets", "nps_responses")),
        gold_assets=(
            "fct_support_tickets",
            "fct_nps_responses",
            "fct_subscriptions",
            "mart_customer_health_score",
            "mart_churn_risk_by_segment",
            "mart_support_sla_by_customer",
        ),
    ),
    ("supply_chain", "inventory_reliability"): ProductDefinitionSpec(
        domain="supply_chain",
        product="inventory_reliability",
        silver_inputs=(
            "warehouses",
            "suppliers",
            "inventory_snapshots",
            "purchase_orders",
            "shipments",
            "stockout_events",
        ),
        bronze_inputs=tuple(
            ("erp", name)
            for name in (
                "warehouses",
                "suppliers",
                "inventory_snapshots",
                "purchase_orders",
                "shipments",
                "stockout_events",
            )
        ),
        gold_assets=(
            "dim_warehouse",
            "dim_supplier",
            "fct_inventory_snapshots",
            "fct_purchase_order_receipts",
            "fct_stockout_events",
            "mart_inventory_position",
            "mart_supplier_delivery_reliability",
            "mart_stockout_risk",
        ),
    ),
}


@pytest.mark.parametrize(("domain", "product"), sorted(_EXAMPLES))
def test_a_spec_of_only_domain_and_product_selects_what_the_explicit_lists_did(domain: str, product: str) -> None:
    explicit = _EXAMPLES[(domain, product)]

    derived = ProductDefinitionSpec(domain=domain, product=product).resolve()
    listed = explicit.resolve()

    assert listed == ResolvedProductInputs(explicit.silver_inputs, explicit.bronze_inputs, explicit.gold_assets)
    assert set(derived.silver_inputs) == set(listed.silver_inputs)
    assert set(derived.bronze_inputs) == set(listed.bronze_inputs)
    assert set(derived.gold_assets) == set(listed.gold_assets)


def test_an_explicit_list_wins_and_the_bronze_inputs_follow_the_silver_ones() -> None:
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue", silver_inputs=("orders", "channels"))

    resolved = spec.resolve()

    assert resolved.silver_inputs == ("orders", "channels")
    assert resolved.bronze_inputs == (("crm", "orders"), ("crm", "channels"))
    assert "mart_order_revenue_by_day" in resolved.gold_assets


def test_a_dbt_source_that_is_not_a_silver_table_of_the_domain_is_refused() -> None:
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue", silver_inputs=("warehouses",))

    with pytest.raises(ValueError, match="not Floe entities of domain 'sales'"):
        spec.resolve()


def _model(name: str, product: str, *reads: str) -> dict:
    return {
        "unique_id": f"model.gold.{name}",
        "name": name,
        "resource_type": "model",
        "package_name": "gold",
        "fqn": ["gold", product, name],
        "depends_on": {"nodes": list(reads)},
    }


def _silver_source(domain: str, name: str) -> tuple[str, dict]:
    unique_id = f"source.gold.{domain}.{name}"
    return unique_id, {"name": name, "source_name": domain, "resource_type": "source", "package_name": "gold"}


def _manifest(tmp_path: Path, *, source: str, domain: str = "sales") -> Path:
    source_id, source_node = _silver_source(domain, source)
    unused_id, unused_node = _silver_source("sales", "promotions")
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "metadata": {"project_name": "gold"},
                "nodes": {
                    "model.gold.mart": _model("mart", "order_revenue", source_id),
                    "model.gold.other": _model("other", "customer_health", unused_id),
                },
                "sources": {source_id: source_node, unused_id: unused_node},
            }
        )
    )
    return path


def test_a_product_takes_its_own_folders_models_and_only_the_silver_they_read(tmp_path: Path) -> None:
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue")

    resolved = spec.resolve(_manifest(tmp_path, source="orders"))

    assert (resolved.silver_inputs, resolved.bronze_inputs, resolved.gold_assets) == (
        ("orders",),
        (("crm", "orders"),),
        ("mart",),
    )


def test_a_product_reading_another_domains_silver_is_refused(tmp_path: Path) -> None:
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue")

    with pytest.raises(ValueError, match=r"reads \['supply_chain.shipments'\]"):
        spec.resolve(_manifest(tmp_path, source="shipments", domain="supply_chain"))


def test_a_product_takes_the_silver_its_tests_read_but_not_other_products_tests(tmp_path: Path) -> None:
    orders_id, orders = _silver_source("sales", "orders")
    accounts_id, accounts = _silver_source("sales", "accounts")
    channels_id, channels = _silver_source("sales", "channels")
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "metadata": {"project_name": "gold"},
                "nodes": {
                    "model.gold.mart": _model("mart", "order_revenue", orders_id),
                    "model.gold.other": _model("other", "customer_health", orders_id),
                    # A relationships test reads a source no model of the product does.
                    "test.gold.mart_accounts": {
                        "resource_type": "test",
                        "depends_on": {"nodes": ["model.gold.mart", accounts_id]},
                    },
                    "test.gold.other_channels": {
                        "resource_type": "test",
                        "depends_on": {"nodes": ["model.gold.other", channels_id]},
                    },
                },
                "sources": {orders_id: orders, accounts_id: accounts, channels_id: channels},
            }
        )
    )

    resolved = ProductDefinitionSpec(domain="sales", product="order_revenue").resolve(path)

    assert resolved.silver_inputs == ("accounts", "orders")
    assert resolved.bronze_inputs == (("crm", "accounts"), ("crm", "orders"))


def test_a_product_reading_only_another_products_public_mart_needs_no_silver(tmp_path: Path) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            {
                "metadata": {"project_name": "gold"},
                "nodes": {
                    "model.gold.revenue": _model("revenue", "order_revenue"),
                    "model.gold.forecast": _model("forecast", "revenue_forecast", "model.gold.revenue"),
                },
                "sources": {},
            }
        )
    )
    spec = ProductDefinitionSpec(domain="sales", product="revenue_forecast")

    resolved = spec.resolve(path)

    assert (resolved.silver_inputs, resolved.bronze_inputs, resolved.gold_assets) == ((), (), ("forecast",))


def test_a_product_without_a_folder_of_models_is_refused(tmp_path: Path) -> None:
    spec = ProductDefinitionSpec(domain="sales", product="returns")

    with pytest.raises(ValueError, match="no models under models/returns/"):
        spec.resolve(_manifest(tmp_path, source="orders"))


def test_a_renamed_dbt_source_asks_for_explicit_silver_inputs(tmp_path: Path) -> None:
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue")

    with pytest.raises(ValueError, match="pass silver_inputs explicitly"):
        spec.resolve(_manifest(tmp_path, source="orders_renamed"))


def test_explicit_silver_inputs_cover_a_renamed_dbt_source(tmp_path: Path) -> None:
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue", silver_inputs=("orders",))

    resolved = spec.resolve(_manifest(tmp_path, source="orders_renamed"))

    assert (resolved.silver_inputs, resolved.bronze_inputs, resolved.gold_assets) == (
        ("orders",),
        (("crm", "orders"),),
        ("mart",),
    )


def test_a_missing_manifest_names_the_product(tmp_path: Path) -> None:
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue")

    with pytest.raises(ValueError, match="product 'order_revenue': no dbt manifest"):
        spec.resolve(tmp_path / "absent.json")


@pytest.mark.parametrize(("domain", "product"), sorted(_EXAMPLES))
def test_a_product_job_runs_its_steps_in_the_runs_own_process(
    domain: str, product: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_DBT_PROFILES_DIR", str(tmp_path))
    spec = ProductDefinitionSpec(domain=domain, product=product)

    # Unresolved: the job's Bronze and Silver assets come from the merged code location, not these definitions.
    (job,) = product_dagster.build_product_definitions(spec).jobs

    assert job.name == spec.job_name
    assert job.executor_def.name == "in_process"
    assert "execution" not in (job.config or {})


@pytest.mark.parametrize(("domain", "product"), sorted(_EXAMPLES))
def test_a_product_run_carries_its_silver_domain_for_the_run_queue(
    domain: str, product: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_DBT_PROFILES_DIR", str(tmp_path))

    (job,) = product_dagster.build_product_definitions(ProductDefinitionSpec(domain=domain, product=product)).jobs

    assert job.tags[product_dagster.SILVER_DOMAIN_TAG] == domain


@pytest.mark.parametrize(("domain", "product"), sorted(_EXAMPLES))
def test_a_product_job_names_its_product_beside_its_domain(
    domain: str, product: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_DBT_PROFILES_DIR", str(tmp_path))

    (job,) = product_dagster.build_product_definitions(ProductDefinitionSpec(domain=domain, product=product)).jobs

    assert job.tags[product_dagster.PRODUCT_TAG] == product


def test_the_run_queue_admits_one_run_per_silver_domain() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    values = yaml.safe_load((repo_root / "infra/helm/values/local/dagster.yaml").read_text(encoding="utf-8"))

    coordinator = values["dagsterDaemon"]["runCoordinator"]

    assert coordinator["enabled"] is True
    assert coordinator["type"] == "QueuedRunCoordinator"
    assert coordinator["config"]["queuedRunCoordinator"]["tagConcurrencyLimits"] == [
        {
            "key": product_dagster.SILVER_DOMAIN_TAG,
            "value": {"applyLimitPerUniqueValue": True},
            "limit": 1,
        }
    ]


def _product_defs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **spec_fields) -> Definitions:
    monkeypatch.setenv("OPENLAKEFORGE_DBT_PROFILES_DIR", str(tmp_path))
    spec = ProductDefinitionSpec(domain="sales", product="order_revenue", **spec_fields)
    return product_dagster.build_product_definitions(spec)


def test_a_product_job_carries_no_dagster_retry_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    defs = _product_defs(tmp_path, monkeypatch)
    (job,) = defs.jobs

    # A policy would make Dagster restart a step a terminated run interrupted, instead of stopping the run.
    assert job.op_retry_policy is None
    assert all(gold.op.retry_policy is None for gold in defs.assets)


def test_a_bronze_load_failing_transiently_succeeds_on_a_later_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openlakeforge_runtime.bronze_retry.time.sleep", lambda _s: None)
    attempts: list[tuple[str, ...]] = []

    def flaky(resources: tuple[str, ...]) -> dict[str, BronzeLoadResult]:
        attempts.append(resources)
        if len(attempts) == 1:
            raise ConnectionError("source reset the connection")
        return {
            r: BronzeLoadResult(entity=r, rows=1, uri=f"s3://bronze/shop/{r}.csv", source_file=r) for r in resources
        }

    source = SourceDefinitionSpec(source="shop", resources=("orders",), bronze_loader=flaky)
    defs = Definitions(assets=list(build_source_definitions(source).assets), jobs=[define_asset_job("bronze")])

    assert defs.resolve_job_def("bronze").execute_in_process().success
    assert len(attempts) == 2


def test_a_bronze_load_is_not_retried_when_the_source_turns_retries_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("openlakeforge_runtime.bronze_retry.time.sleep", lambda _s: None)
    attempts: list[int] = []

    def down(_resources: tuple[str, ...]) -> dict[str, BronzeLoadResult]:
        attempts.append(1)
        raise ConnectionError("down")

    source = SourceDefinitionSpec(source="shop", resources=("orders",), bronze_loader=down, bronze_retry_attempts=0)
    defs = Definitions(assets=list(build_source_definitions(source).assets), jobs=[define_asset_job("bronze")])

    assert not defs.resolve_job_def("bronze").execute_in_process(raise_on_error=False).success
    assert len(attempts) == 1


def test_a_silver_style_failure_runs_once_in_a_product_style_job() -> None:
    runs: list[int] = []

    @asset
    def silver_like() -> None:
        runs.append(1)
        raise Failure("floe contract failure")

    job = define_asset_job("product", executor_def=in_process_executor)
    defs = Definitions(assets=[silver_like], jobs=[job])

    assert not defs.resolve_job_def("product").execute_in_process(raise_on_error=False).success
    assert len(runs) == 1


def _local_dagster_values() -> dict:
    repo_root = Path(__file__).resolve().parents[4]
    return yaml.safe_load((repo_root / "infra/helm/values/local/dagster.yaml").read_text(encoding="utf-8"))


def test_a_run_whose_pod_is_lost_is_failed_by_the_daemon_within_a_bounded_time() -> None:
    monitoring = _local_dagster_values()["dagsterDaemon"]["runMonitoring"]

    assert monitoring["enabled"] is True
    assert monitoring["pollIntervalSeconds"] <= 60
    assert monitoring["startTimeoutSeconds"] <= 600
    assert 0 < monitoring["maxRuntimeSeconds"] <= 24 * 3600


def test_the_size_derived_run_limit_is_left_to_the_terraform_module() -> None:
    queue = _local_dagster_values()["dagsterDaemon"]["runCoordinator"]["config"]["queuedRunCoordinator"]

    # The module sets it from release/query-sizes.yaml; a value here would shadow the sized one.
    assert "maxConcurrentRuns" not in queue


_OPS = "s3://ops/activations/dev"


def _quality_store(monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> dict[tuple[str, str], str]:
    store: dict[tuple[str, str], str] = {}

    def upload(path: Path, *, bucket: str, key: str) -> str:
        if fail:
            raise OSError("ops store unreachable")
        store[(bucket, key)] = path.read_text()
        return f"s3://{bucket}/{key}"

    monkeypatch.setenv("OPENLAKEFORGE_STAGE", "dev")
    monkeypatch.setenv("OPENLAKEFORGE_ARTIFACT_BASE_URI", _OPS)
    monkeypatch.setenv("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI", f"{_OPS}/run-artifacts")

    def read(uri: str) -> dict[str, Any]:
        bucket, _, key = uri.removeprefix("s3://").partition("/")
        return json.loads(store[(bucket, key)])

    monkeypatch.setattr(run_evidence, "upload_file", upload)
    monkeypatch.setattr(run_evidence, "read_json_uri", read)
    monkeypatch.setattr(run_evidence, "read_dbt_evidence", lambda *a, **k: None)
    monkeypatch.setattr(run_evidence, "read_entity_report", lambda *a, **k: None)
    return store


def _floe_events(*checks: tuple[str, bool]) -> list[SimpleNamespace]:
    """The ASSET_CHECK_EVALUATION log entries of one `orders` Silver step."""
    return [
        SimpleNamespace(
            dagster_event=SimpleNamespace(
                event_specific_data=SimpleNamespace(
                    asset_key=AssetKey(["sales", "orders"]),
                    check_name=name,
                    passed=passed,
                    severity="ERROR",
                    metadata={"floe_run_status": "success" if passed else "aborted"},
                )
            )
        )
        for name, passed in checks
    ]


def _quality_context(run_id: str, events: list[SimpleNamespace]) -> SimpleNamespace:
    instance = SimpleNamespace(all_logs=lambda run, of_type=None: events)
    return SimpleNamespace(run_id=run_id, log=_Log(), instance=instance)


def _manifest_of(store: dict[tuple[str, str], str], run_id: str) -> QualityManifest:
    key = f"activations/dev/run-artifacts/quality/sales/revenue/{run_id}/manifest.json"
    return QualityManifest.from_json(store[("ops", key)])


def test_a_floe_abort_leaves_a_valid_quality_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _quality_store(monkeypatch)
    context = _quality_context("r1", _floe_events(("floe_cast_error", False), ("floe_not_null", True)))

    run_evidence._publish_quality_manifest(context, _SPEC, ("orders",))

    manifest = _manifest_of(store, "r1")
    assert (manifest.stage, manifest.dagster_run_id) == ("dev", "r1")
    assert {r.check_id: r.outcome for r in manifest.results}["floe_cast_error"] is QualityOutcome.ERROR
    assert context.log.errors == []


def test_a_failed_dbt_build_leaves_a_quality_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _quality_store(monkeypatch)
    node: dict[str, Any] = {
        "resource_type": "test",
        "package_name": "shop",
        "unique_id": "test.shop.not_null_daily_id.abc",
        "name": "not_null_daily_id",
        "attached_node": None,
        "column_name": "id",
        "config": {"severity": "ERROR"},
        "depends_on": {"nodes": []},
    }
    evidence = DbtRunEvidence(
        manifest={"metadata": {"project_name": "shop"}, "nodes": {node["unique_id"]: node}, "sources": {}},
        run_results={"results": [{"unique_id": node["unique_id"], "status": "fail", "failures": 2}]},
        incomplete_marker={"status": "artifacts_incomplete"},
    )
    read: list[str] = []

    def read_evidence(prefix: str, **_: object) -> DbtRunEvidence:
        read.append(prefix)
        return evidence

    monkeypatch.setattr(run_evidence, "read_dbt_evidence", read_evidence)

    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))

    (record,) = _manifest_of(store, "r1").results
    assert (record.engine, record.outcome, record.pipeline_outcome) == (
        "dbt",
        QualityOutcome.ERROR,
        PipelineOutcome.BLOCKED,
    )
    assert read == [f"{_OPS}/run-artifacts/dbt/sales/revenue/r1"]


def test_a_manifest_is_complete_only_once_the_dbt_evidence_has_been_read(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _quality_store(monkeypatch)
    context = _quality_context("r1", _floe_events(("floe_not_null", True)))

    run_evidence._publish_quality_manifest(context, _SPEC, ("orders",))
    assert _manifest_of(store, "r1").complete is False

    monkeypatch.setattr(
        run_evidence,
        "read_dbt_evidence",
        lambda *a, **k: DbtRunEvidence(
            manifest={"metadata": {"project_name": "shop"}, "nodes": {}, "sources": {}}, run_results={"results": []}
        ),
    )
    run_evidence._publish_quality_manifest(context, _SPEC, ("orders",))
    assert _manifest_of(store, "r1").complete is True

    monkeypatch.setattr(run_evidence, "read_dbt_evidence", lambda *a, **k: None)
    run_evidence._publish_quality_manifest(context, _SPEC, ("orders",))
    assert _manifest_of(store, "r1").complete is True


def test_two_runs_of_one_product_write_two_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _quality_store(monkeypatch)
    events = _floe_events(("floe_not_null", True))

    for run_id in ("r1", "r2"):
        run_evidence._publish_quality_manifest(_quality_context(run_id, events), _SPEC, ("orders",))

    assert {key for _, key in store} == {
        f"activations/dev/run-artifacts/quality/sales/revenue/{run}/manifest.json" for run in ("r1", "r2")
    }


def test_a_failing_quality_upload_is_logged_and_never_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    _quality_store(monkeypatch, fail=True)
    context = _quality_context("r1", _floe_events(("floe_not_null", True)))

    run_evidence._publish_quality_manifest(context, _SPEC, ("orders",))

    assert "ops store unreachable" in context.log.errors[0]


def test_a_step_with_no_quality_evidence_uploads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _quality_store(monkeypatch)

    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))

    assert store == {}


def test_a_failing_quality_upload_changes_no_steps_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    _quality_store(monkeypatch, fail=True)
    entities = [FloeEntityEvidence("orders", checks=(FloeCheckEvidence("floe_not_null", True, "ERROR", {}),))]
    monkeypatch.setattr(run_evidence, "_floe_entities", lambda *a: entities)

    @asset
    def passing() -> None: ...

    @asset(deps=[passing])
    def failing() -> None:
        raise Failure("floe aborted")

    job = define_asset_job("quality", hooks=run_evidence._quality_manifest_hooks(_SPEC, ("orders",)))
    defs = Definitions(assets=[passing, failing], jobs=[job])
    result = defs.get_job_def("quality").execute_in_process(raise_on_error=False)

    assert [e.step_key for e in result.get_step_success_events()] == ["passing"]
    assert [e.step_key for e in result.get_step_failure_events()] == ["failing"]


def _dbt_test_node(name: str) -> dict[str, Any]:
    return {
        "resource_type": "test",
        "package_name": "shop",
        "unique_id": f"test.shop.{name}",
        "name": name,
        "attached_node": None,
        "column_name": "id",
        "config": {"severity": "ERROR"},
        "depends_on": {"nodes": []},
    }


def test_the_quality_manifest_of_a_run_reads_the_selected_tests_the_build_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Generation 1's test failed and generation 2's never started: only the recorded selection can tell.
    store = _quality_store(monkeypatch)
    prefix = f"{_OPS}/run-artifacts/dbt/sales/revenue/r1"
    nodes = {n["unique_id"]: n for n in (_dbt_test_node("gen1_test"), _dbt_test_node("gen2_test"))}
    files = {
        f"{prefix}/target/manifest.json": {"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}},
        f"{prefix}/target/run_results.json": {"results": [{"unique_id": "test.shop.gen1_test", "status": "fail"}]},
        f"{prefix}/selected_tests.json": {"selected_tests": sorted(nodes)},
    }
    monkeypatch.setattr(run_evidence, "read_dbt_evidence", lambda p, **k: _read_with(files, p, **k))

    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))

    results = {r.check_id: r for r in _manifest_of(store, "r1").results}
    assert results["gen1_test"].pipeline_outcome is PipelineOutcome.BLOCKED
    assert results["gen2_test"].outcome is QualityOutcome.NOT_RUN


def _read_with(files: dict[str, Any], prefix: str, **kwargs: Any) -> Any:
    from openlakeforge_runtime.dbt_quality import read_dbt_evidence

    return read_dbt_evidence(prefix, read=lambda uri: files[uri], **kwargs)


def test_a_build_that_failed_before_run_results_leaves_every_selected_test_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _quality_store(monkeypatch)
    prefix = f"{_OPS}/run-artifacts/dbt/sales/revenue/r1"
    nodes = {n["unique_id"]: n for n in (_dbt_test_node("gen1_test"), _dbt_test_node("gen2_test"))}
    files = {
        f"{prefix}/target/manifest.json": {"metadata": {"project_name": "shop"}, "nodes": nodes, "sources": {}},
        f"{prefix}/artifacts_incomplete.json": {"status": "artifacts_incomplete"},
        f"{prefix}/selected_tests.json": {"selected_tests": sorted(nodes)},
    }
    monkeypatch.setattr(run_evidence, "read_dbt_evidence", lambda p, **k: _read_with(files, p, **k))

    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))

    results = _manifest_of(store, "r1").results
    assert {r.check_id for r in results} == {"gen1_test", "gen2_test"}
    assert {(r.outcome, r.pipeline_outcome) for r in results} == {(QualityOutcome.UNKNOWN, PipelineOutcome.UNKNOWN)}


def test_the_baked_fallback_manifest_names_the_selected_tests_but_not_their_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The baked manifest has an empty schema prefix while Glue adds one at run time, so its tables are not the run's.
    prefix = f"{_OPS}/run-artifacts/dbt/sales/revenue/r1"
    node = {**_dbt_test_node("gen1_test"), "attached_node": "model.shop.daily"}
    manifest = {
        "metadata": {"project_name": "shop"},
        "nodes": {node["unique_id"]: node, "model.shop.daily": {"name": "daily", "schema": "revenue_gold"}},
        "sources": {},
    }
    baked = tmp_path / "manifest.json"
    baked.write_text(json.dumps(manifest))
    ops = _ops_store(monkeypatch)
    with pytest.raises(_DbtBuildFailed):
        for _ in run_evidence._retaining_artifacts_on_failure(
            SimpleNamespace(run_id="r1", log=_Log()), _SPEC, [], _failing_build(), baked_manifest=baked
        ):
            pass
    store = _quality_store(monkeypatch)
    files = {
        f"{prefix}/target/manifest.json": manifest,
        f"{prefix}/artifacts_incomplete.json": json.loads(ops["dbt/sales/revenue/r1/artifacts_incomplete.json"]),
        f"{prefix}/selected_tests.json": {"selected_tests": [node["unique_id"]]},
    }
    monkeypatch.setattr(run_evidence, "read_dbt_evidence", lambda p, **k: _read_with(files, p, **k))

    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))

    (record,) = _manifest_of(store, "r1").results
    assert (record.check_id, record.table, record.column) == ("gen1_test", None, None)
    assert (record.outcome, record.pipeline_outcome) == (QualityOutcome.UNKNOWN, PipelineOutcome.UNKNOWN)


def test_a_dbt_process_that_died_before_writing_a_manifest_still_gets_the_baked_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The target dir is registered when dbt starts, so a profile or parse failure leaves it registered but empty.
    prefix = f"{_OPS}/run-artifacts/dbt/sales/revenue/r1"
    node = {**_dbt_test_node("gen1_test"), "attached_node": "model.shop.daily"}
    manifest = {
        "metadata": {"project_name": "shop"},
        "nodes": {node["unique_id"]: node, "model.shop.daily": {"name": "daily", "schema": "revenue_gold"}},
        "sources": {},
    }
    baked = tmp_path / "baked" / "manifest.json"
    baked.parent.mkdir()
    baked.write_text(json.dumps(manifest))
    empty_target = tmp_path / "target"
    empty_target.mkdir()
    ops = _ops_store(monkeypatch)
    with pytest.raises(_DbtBuildFailed):
        for _ in run_evidence._retaining_artifacts_on_failure(
            SimpleNamespace(run_id="r1", log=_Log()), _SPEC, [empty_target], _failing_build(), baked_manifest=baked
        ):
            pass
    assert "dbt/sales/revenue/r1/target/manifest.json" in ops
    marker = json.loads(ops["dbt/sales/revenue/r1/artifacts_incomplete.json"])
    assert marker["baked_manifest"] is True
    store = _quality_store(monkeypatch)
    files = {
        f"{prefix}/target/manifest.json": manifest,
        f"{prefix}/artifacts_incomplete.json": marker,
        f"{prefix}/selected_tests.json": {"selected_tests": [node["unique_id"]]},
    }
    monkeypatch.setattr(run_evidence, "read_dbt_evidence", lambda p, **k: _read_with(files, p, **k))

    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))

    (record,) = _manifest_of(store, "r1").results
    assert (record.check_id, record.table, record.column) == ("gen1_test", None, None)
    assert (record.outcome, record.pipeline_outcome) == (QualityOutcome.UNKNOWN, PipelineOutcome.UNKNOWN)


def test_a_later_publish_never_turns_a_known_floe_outcome_into_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _quality_store(monkeypatch)
    passed = _floe_entities_with_report(checks_passed=True)
    monkeypatch.setattr(run_evidence, "_floe_entities", lambda *a: passed)
    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))
    first = {r.check_id: r.outcome for r in _manifest_of(store, "r1").results}
    assert QualityOutcome.PASSED in first.values()

    # The next step's report read fails: the same checks now come back without evidence.
    monkeypatch.setattr(run_evidence, "_floe_entities", lambda *a: [FloeEntityEvidence("orders", checks=())])
    run_evidence._publish_quality_manifest(_quality_context("r1", []), _SPEC, ("orders",))

    assert {r.check_id: r.outcome for r in _manifest_of(store, "r1").results} == first


def _floe_entities_with_report(*, checks_passed: bool) -> list[FloeEntityEvidence]:
    names = ("floe_cast_error", "floe_not_null")
    checks = tuple(FloeCheckEvidence(n, checks_passed, "ERROR", {}) for n in names)
    return [FloeEntityEvidence("orders", checks=checks, report={"files": [{"name": "orders.csv"}]})]


def test_a_later_publish_replaces_an_unknown_outcome_and_keeps_a_record_it_lacks() -> None:
    def record(check: str, outcome: QualityOutcome) -> QualityResult:
        return QualityResult(
            engine="floe",
            stage="dev",
            domain="sales",
            product="revenue",
            check_id=check,
            engine_severity="reject",
            outcome=outcome,
            pipeline_outcome=PipelineOutcome.UNKNOWN,
            observed_at=datetime(2026, 11, 16, tzinfo=UTC),
            dagster_run_id="r1",
        )

    def manifest(*results: QualityResult) -> QualityManifest:
        return QualityManifest(stage="dev", domain="sales", product="revenue", dagster_run_id="r1", results=results)

    published = manifest(record("a", QualityOutcome.UNKNOWN), record("b", QualityOutcome.PASSED))
    fresh = manifest(record("a", QualityOutcome.PASSED), record("c", QualityOutcome.UNKNOWN))

    merged = run_evidence._without_regressions(fresh, published)

    assert {r.check_id: r.outcome for r in merged.results} == {
        "a": QualityOutcome.PASSED,
        "b": QualityOutcome.PASSED,
        "c": QualityOutcome.UNKNOWN,
    }


def test_a_rewritten_manifest_keeps_the_first_observation_time_of_an_execution() -> None:
    def manifest(at: datetime) -> QualityManifest:
        result = QualityResult(
            engine="floe",
            stage="dev",
            domain="sales",
            product="revenue",
            check_id="a",
            engine_severity="reject",
            outcome=QualityOutcome.PASSED,
            pipeline_outcome=PipelineOutcome.CONTINUED,
            observed_at=at,
            dagster_run_id="r1",
        )
        return QualityManifest(stage="dev", domain="sales", product="revenue", dagster_run_id="r1", results=(result,))

    first = datetime(2026, 11, 16, 10, tzinfo=UTC)
    merged = run_evidence._without_regressions(manifest(datetime(2026, 11, 16, 10, 9, tzinfo=UTC)), manifest(first))

    assert [r.observed_at for r in merged.results] == [first]


def test_a_product_job_attaches_the_quality_manifest_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (job,) = _product_defs(tmp_path, monkeypatch).jobs

    assert {hook.name for hook in job.hooks} == {
        "publish_quality_manifest_on_success",
        "publish_quality_manifest_on_failure",
    }


def test_the_hooks_publish_a_valid_manifest_when_a_silver_step_yields_checks_and_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _quality_store(monkeypatch)
    monkeypatch.setattr(run_evidence, "read_entity_report", lambda uri: {"files": [{"name": "orders.csv"}]})
    key = AssetKey(["sales", "orders"])

    @multi_asset(
        outs={"orders": AssetOut(key=key)},
        check_specs=[AssetCheckSpec(name, asset=key) for name in ("floe_cast_error", "floe_not_null")],
    )
    def silver():
        for name, passed in (("floe_cast_error", False), ("floe_not_null", True)):
            yield AssetCheckResult(
                asset_key=key,
                check_name=name,
                passed=passed,
                severity=AssetCheckSeverity.ERROR,
                metadata={"floe_run_status": "aborted", "entity_report_uri": "s3://ops/floe/orders/run.json"},
            )
        raise Failure("floe aborted")

    job = define_asset_job("quality_e2e", hooks=run_evidence._quality_manifest_hooks(_SPEC, ("orders",)))
    result = (
        Definitions(assets=[silver], jobs=[job]).get_job_def("quality_e2e").execute_in_process(raise_on_error=False)
    )

    assert not result.success
    manifest = _manifest_of(store, result.run_id)
    assert QualityManifest.from_json(manifest.to_json()) == manifest
    outcomes = {r.check_id: r.outcome for r in manifest.results}
    assert outcomes["floe_cast_error"] is QualityOutcome.ERROR
    assert outcomes["floe_not_null"] is QualityOutcome.PASSED


def _two_product_manifest(path: Path) -> Path:
    """A parsed Gold project of two products: `revenue_mart` of `consumer` refs `dim_account` of `sales_core`."""

    def model(name: str, product: str, parents: tuple[str, ...] = (), access: str = "private") -> dict[str, Any]:
        return {
            "unique_id": f"model.gold.{name}",
            "name": name,
            "resource_type": "model",
            "package_name": "gold",
            "path": f"{product}/{name}.sql",
            "original_file_path": f"models/{product}/{name}.sql",
            "fqn": ["gold", product, name],
            "config": {"materialized": "table", "group": product, "enabled": True},
            "depends_on": {"nodes": list(parents)},
            "description": "",
            "tags": [],
            "meta": {},
            "checksum": {"name": "sha256", "checksum": "x"},
            "schema": f"{product}_gold",
            "database": "catalog",
            "alias": name,
            "relation_name": f'"catalog"."{product}_gold"."{name}"',
            "group": product,
            "access": access,
            "columns": {},
            "unrendered_config": {},
        }

    nodes = {
        "model.gold.dim_account": model("dim_account", "sales_core", access="public"),
        "model.gold.revenue_mart": model("revenue_mart", "consumer", ("model.gold.dim_account",)),
    }
    groups = {
        f"group.gold.{name}": {
            "name": name,
            "resource_type": "group",
            "package_name": "gold",
            "path": "schema.yml",
            "original_file_path": "schema.yml",
            "unique_id": f"group.gold.{name}",
            "owner": {"name": name},
        }
        for name in ("sales_core", "consumer")
    }
    manifest = {
        "metadata": {"project_name": "gold", "dbt_version": "1.9.0"},
        "nodes": nodes,
        "sources": {},
        "exposures": {},
        "metrics": {},
        "semantic_models": {},
        "saved_queries": {},
        "unit_tests": {},
        "child_map": {"model.gold.dim_account": ["model.gold.revenue_mart"], "model.gold.revenue_mart": []},
        "parent_map": {"model.gold.dim_account": [], "model.gold.revenue_mart": ["model.gold.dim_account"]},
        "group_map": {"sales_core": ["model.gold.dim_account"], "consumer": ["model.gold.revenue_mart"]},
        "groups": groups,
        "macros": {},
        "docs": {},
        "disabled": {},
        "selectors": {},
        "files": {},
    }
    path.write_text(json.dumps(manifest))
    return path


def _consumer_defs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Definitions:
    manifest = _two_product_manifest(tmp_path / "manifest.json")
    monkeypatch.setenv("OPENLAKEFORGE_DBT_PROFILES_DIR", str(tmp_path))
    monkeypatch.setattr(product_dagster, "ensure_baked_manifest", lambda _project_dir: manifest)
    spec = ProductDefinitionSpec(domain="sales", product="consumer")
    return product_dagster.build_product_definitions(spec)


def test_a_ref_to_another_products_public_model_is_an_upstream_asset_the_job_does_not_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    defs = _consumer_defs(tmp_path, monkeypatch)

    (dbt_assets,) = defs.assets
    (spec,) = dbt_assets.specs
    job = defs.resolve_job_def("consumer_pipeline")

    assert spec.key == AssetKey(["consumer", "revenue_mart"])
    assert [dep.asset_key for dep in spec.deps] == [AssetKey(["sales_core", "dim_account"])]
    assert {tuple(key.path) for key in job.asset_layer.selected_asset_keys} == {("consumer", "revenue_mart")}


def test_the_dagster_graph_of_the_merged_location_carries_the_cross_product_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consumer = _consumer_defs(tmp_path, monkeypatch)

    @asset(key=AssetKey(["sales_core", "dim_account"]))
    def dim_account() -> None: ...

    graph = Definitions.merge(consumer, Definitions(assets=[dim_account])).resolve_asset_graph()

    assert graph.get(AssetKey(["consumer", "revenue_mart"])).parent_keys == {AssetKey(["sales_core", "dim_account"])}


def _noop_job() -> Any:
    @asset
    def nothing() -> None: ...

    return Definitions(assets=[nothing], jobs=[define_asset_job("noop")]).resolve_job_def("noop")


def _materialise(instance: Any, *path: str) -> None:
    @asset(key=AssetKey(list(path)))
    def built() -> None: ...

    materialize([built], instance=instance)


def test_a_consumer_fails_with_a_clear_message_when_its_producer_never_built() -> None:
    from dagster import DagsterInstance

    instance = DagsterInstance.ephemeral()

    with pytest.raises(
        product_dagster.UpstreamProductNotReady,
        match=r"consumer_pipeline cannot start: sales_core has never materialised dim_account on stage \w+; "
        r"run sales_core_pipeline first",
    ):
        product_dagster._require_upstream_products_ready(instance, "consumer", {"sales_core": ("dim_account",)})


def test_a_consumer_starts_once_its_producer_has_built() -> None:
    from dagster import DagsterInstance

    instance = DagsterInstance.ephemeral()
    _materialise(instance, "sales_core", "dim_account")

    product_dagster._require_upstream_products_ready(instance, "consumer", {"sales_core": ("dim_account",)})


def test_a_consumer_does_not_start_while_its_producer_is_running() -> None:
    from dagster import DagsterInstance, DagsterRunStatus

    instance = DagsterInstance.ephemeral()
    _materialise(instance, "sales_core", "dim_account")
    run = instance.create_run_for_job(job_def=_noop_job(), tags={product_dagster.PRODUCT_TAG: "sales_core"})
    assert run.status == DagsterRunStatus.NOT_STARTED

    with pytest.raises(
        product_dagster.UpstreamProductNotReady,
        match=rf"sales_core_pipeline run {run.run_id} is queued or in progress.*retry consumer_pipeline after it ends",
    ):
        product_dagster._require_upstream_products_ready(instance, "consumer", {"sales_core": ("dim_account",)})


def test_a_consumer_ignores_runs_of_other_products() -> None:
    from dagster import DagsterInstance

    instance = DagsterInstance.ephemeral()
    _materialise(instance, "sales_core", "dim_account")
    instance.create_run_for_job(job_def=_noop_job(), tags={product_dagster.PRODUCT_TAG: "unrelated"})

    product_dagster._require_upstream_products_ready(instance, "consumer", {"sales_core": ("dim_account",)})


def test_a_product_with_no_upstream_products_needs_no_check() -> None:
    product_dagster._require_upstream_products_ready(object(), "order_revenue", {})


def test_a_run_refused_by_the_readiness_guard_leaves_the_lineage_job_name_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dagster import DagsterInstance

    defs = _consumer_defs(tmp_path, monkeypatch)
    (dbt_assets,) = defs.assets
    (tmp_path / "profiles.yml").write_text("gold: {}\n", encoding="utf-8")
    # The resource checks its executable exists; the run is refused before dbt is ever started.
    monkeypatch.setenv("OPENLAKEFORGE_DBT_EXECUTABLE", sys.executable)
    monkeypatch.delenv("OPENLINEAGE_DBT_JOB_NAME", raising=False)

    result = materialize(
        [dbt_assets],
        instance=DagsterInstance.ephemeral(),
        resources={},
        raise_on_error=False,
    )

    assert not result.success
    assert "sales_core has never materialised dim_account" in str(
        [event.event_specific_data for event in result.get_step_failure_events()]
    )
    assert "OPENLINEAGE_DBT_JOB_NAME" not in os.environ


def test_a_run_refused_by_the_readiness_guard_leaves_its_incomplete_artifacts_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dagster import DagsterInstance

    defs = _consumer_defs(tmp_path, monkeypatch)
    (dbt_assets,) = defs.assets
    (tmp_path / "profiles.yml").write_text("gold: {}\n", encoding="utf-8")
    monkeypatch.setenv("OPENLAKEFORGE_DBT_EXECUTABLE", sys.executable)
    monkeypatch.setenv("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI", "s3://ops/run-artifacts")
    keys: list[str] = []

    def upload(path: Path, *, base_uri: str, relative_key: str) -> str:
        keys.append(relative_key)
        return f"{base_uri}/{relative_key}"

    monkeypatch.setattr(run_evidence, "upload_file_to_base_uri", upload)

    result = materialize([dbt_assets], instance=DagsterInstance.ephemeral(), raise_on_error=False)

    assert not result.success
    assert any(key.endswith("/artifacts_incomplete.json") for key in keys)


_LARGE = JobResources(cpu="2", memory_mb=4096, memory_limit_mb=8192)
_SIZE = JobSize(
    run=JobResources(cpu="1", memory_mb=2048, memory_limit_mb=4096),
    floe=_LARGE,
    dbt=JobResources(cpu="4", memory_mb=8192, memory_limit_mb=16384),
)
_BINDING_ENV = [{"name": "CRM_TOKEN", "valueFrom": {"secretKeyRef": {"name": "crm", "key": "token"}}}]


def _k8s_config(tags: Any) -> dict[str, Any]:
    value = tags.get("dagster-k8s/config", "{}")
    return json.loads(value) if isinstance(value, str) else value


def _sales_product(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sizes: dict[str, JobSize], engine: str = "trino"
) -> Definitions:
    monkeypatch.setenv("OPENLAKEFORGE_DBT_PROFILES_DIR", str(tmp_path))
    monkeypatch.setattr(product_dagster, "_job_sizes", lambda: sizes)
    monkeypatch.setattr(product_dagster, "compute_engine", lambda: engine)
    binding = {"dagster-k8s/config": json.dumps({"container_config": {"env": _BINDING_ENV}})}
    monkeypatch.setattr(product_dagster, "_bronze_source_binding_tags", lambda inputs: binding)
    return product_dagster.build_product_definitions(ProductDefinitionSpec(domain="sales", product="order_revenue"))


@pytest.mark.parametrize(
    ("sizes", "engine", "executor"),
    [
        ({}, "trino", "in_process"),
        # Sizing never changes how a job runs: on Trino the heavy work is outside the run pod.
        ({"order_revenue_pipeline": _SIZE}, "trino", "in_process"),
        ({}, "polars", "k8s"),
        ({}, "duckdb", "k8s"),
        ({}, "spark", "k8s"),
    ],
)
def test_only_an_engine_that_computes_in_the_dbt_step_gives_the_steps_their_own_pods(
    sizes: dict[str, JobSize], engine: str, executor: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (job,) = _sales_product(monkeypatch, tmp_path, sizes, engine).jobs

    assert job.executor_def.name == executor


def test_a_sized_job_sizes_its_run_pod_beside_the_source_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (job,) = _sales_product(monkeypatch, tmp_path, {"order_revenue_pipeline": _SIZE}).jobs

    assert _k8s_config(job.tags)["container_config"] == {"env": _BINDING_ENV, "resources": _SIZE.run.kubernetes()}


def test_another_jobs_size_leaves_this_job_at_the_platforms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (job,) = _sales_product(monkeypatch, tmp_path, {"sales_core_pipeline": _SIZE}).jobs

    assert _k8s_config(job.tags)["container_config"] == {"env": _BINDING_ENV}


def test_on_an_in_pod_engine_the_dbt_step_alone_takes_the_dbt_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definitions = _sales_product(monkeypatch, tmp_path, {"order_revenue_pipeline": _SIZE}, engine="polars")
    (job,), (gold,) = definitions.jobs, definitions.assets

    config = job.executor_def.config_schema.resolve_config({}).value["config"]

    step = config["step_k8s_config"]
    assert step["container_config"] == {"env": _BINDING_ENV, "resources": _SIZE.run.kubernetes()}
    # The NetworkPolicies select run pods by this label, and a step does a run pod's work.
    assert step["pod_template_spec_metadata"]["labels"] == {"app.kubernetes.io/component": "run_worker"}
    assert set(config["per_step_k8s_config"]) == {gold.op.name}
    assert config["per_step_k8s_config"][gold.op.name]["container_config"] == {"resources": _SIZE.dbt.kubernetes()}


def test_on_an_in_pod_engine_a_job_jobs_yml_leaves_out_sizes_its_dbt_step_from_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = SizeCatalog("small", {"small": _SIZE})
    monkeypatch.setattr(product_dagster, "_size_catalog", lambda: catalog)
    definitions = _sales_product(monkeypatch, tmp_path, {}, engine="polars")
    (job,), (gold,) = definitions.jobs, definitions.assets

    config = job.executor_def.config_schema.resolve_config({}).value["config"]

    assert config["step_k8s_config"]["container_config"] == {"env": _BINDING_ENV, "resources": _SIZE.run.kubernetes()}
    assert config["per_step_k8s_config"][gold.op.name]["container_config"] == {"resources": _SIZE.dbt.kubernetes()}


def test_a_job_jobs_yml_leaves_out_sizes_its_run_pod_from_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without resources of its own, the run pod would take the code server's request (includeConfigInLaunchedRuns).
    monkeypatch.setattr(product_dagster, "_size_catalog", lambda: SizeCatalog("small", {"small": _SIZE}))
    (job,) = _sales_product(monkeypatch, tmp_path, {}).jobs
    (silver,) = product_dagster.build_maintenance_definitions(stage="dev").jobs

    assert _k8s_config(job.tags)["container_config"] == {"env": _BINDING_ENV, "resources": _SIZE.run.kubernetes()}
    assert _k8s_config(silver.tags)["container_config"]["resources"] == _SIZE.run.kubernetes()


def test_without_the_catalog_an_unlisted_job_gets_no_step_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(product_dagster, "_size_catalog", lambda: None)
    (job,) = _sales_product(monkeypatch, tmp_path, {}, engine="polars").jobs

    assert not job.executor_def.config_schema.resolve_config({}).value["config"]["per_step_k8s_config"]


def test_an_in_pod_engines_steps_and_the_floe_jobs_carry_the_out_of_memory_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openlakeforge_runtime.oom_hint import OomHintRunner

    hinted: dict[str, str] = {}
    monkeypatch.setattr(product_dagster, "with_oom_hint", lambda executor, **kwargs: hinted.update(kwargs) or executor)
    monkeypatch.setattr(product_dagster, "load_floe_assets", lambda **kwargs: kwargs["runner"])
    monkeypatch.setattr(product_dagster, "_floe_profile", lambda: "profile.yml")
    monkeypatch.setenv("OPENLAKEFORGE_STAGE", "prod")

    (gold,) = _sales_product(monkeypatch, tmp_path, {}, engine="polars").assets

    assert hinted == {"stage": "prod", "dbt_op_name": gold.op.name}
    assert isinstance(product_dagster.build_silver_definitions(), OomHintRunner)


def test_a_sized_maintenance_job_sizes_its_run_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(product_dagster, "_job_sizes", lambda: {"silver_maintenance": _SIZE})

    (silver,) = product_dagster.build_maintenance_definitions(stage="dev").jobs
    (gold,) = product_dagster.build_gold_maintenance_definitions(stage="dev").jobs

    assert _k8s_config(silver.tags)["container_config"]["resources"] == _SIZE.run.kubernetes()
    assert "dagster-k8s/config" not in gold.tags


def test_a_job_is_sized_from_the_images_jobs_yml_and_the_catalog_activation_hands_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from olf.common.job_sizing import load_size_catalog
    from olf.common.profile import Size

    root = Path(__file__).parents[4]
    code = tmp_path / "lakehouse_code"
    ignore = shutil.ignore_patterns("target", "dbt_packages", "logs", "__pycache__", "examples")
    shutil.copytree(root / "lakehouse_code", code, ignore=ignore)
    (code / "jobs.yml").write_text(
        "apiVersion: openlakeforge.io/v1beta1\nkind: JobProfiles\n"
        "pipelines:\n  order_revenue_pipeline: {stages: {prod: {size: large}}}\n",
        encoding="utf-8",
    )
    catalog = load_size_catalog(root, Size.SMALL)
    monkeypatch.setattr(product_dagster, "_LAKEHOUSE_CODE_ROOT", code)
    monkeypatch.setenv("OPENLAKEFORGE_STAGE", "prod")

    product_dagster._size_catalog.cache_clear()
    product_dagster._job_sizes.cache_clear()
    unsized = product_dagster._job_sizes()  # no catalog: activation did not hand the pod one
    monkeypatch.setenv("OPENLAKEFORGE_JOB_SIZES", catalog.to_json())
    product_dagster._size_catalog.cache_clear()
    product_dagster._job_sizes.cache_clear()
    sized = product_dagster._job_sizes()
    product_dagster._size_catalog.cache_clear()
    product_dagster._job_sizes.cache_clear()

    assert unsized == {}
    assert sized == {"order_revenue_pipeline": catalog.sizes["large"]}


def test_a_sized_job_runs_its_floe_jobs_at_its_own_size(tmp_path: Path) -> None:
    from dataclasses import asdict

    from floe_dagster.kubernetes_runner import sized_for
    from floe_dagster.manifest import load_manifest_source
    from openlakeforge_runtime.floe_profile import write_profile

    environ = {
        "OPENLAKEFORGE_STORAGE_REGION": "us-east-1",
        "OPENLAKEFORGE_ARTIFACT_BASE_URI": "s3://ops/dev",
        "OPENLAKEFORGE_STORAGE_BRONZE_BUCKET": "bronze",
        "OPENLAKEFORGE_STORAGE_SILVER_BUCKET": "silver",
        "OPENLAKEFORGE_CATALOG_REST_URI": "http://polaris:8181/api/catalog",
        "OPENLAKEFORGE_CATALOG_TOKEN_URI": "http://polaris:8181/api/catalog/v1/oauth/tokens",
        "OPENLAKEFORGE_CATALOG_NAME": "lakehouse_dev",
        "OPENLAKEFORGE_CATALOG_FLOE_CREDENTIALS_SECRET_NAME": "polaris-floe-creds",
        "OPENLAKEFORGE_PROJECT_CODE_IMAGE": "example/project-code:test",
        "OPENLAKEFORGE_KUBE_NAMESPACE": "olf-dev",
    }
    profile = write_profile(environ, tmp_path, {"order_revenue_pipeline": asdict(_LARGE)})

    manifest, _ = load_manifest_source(None, str(product_dagster.FLOE_PROJECT), str(profile), "openlakeforge")

    runner = manifest.runners.definitions[manifest.runners.default]
    # The sales Floe Job takes the size of the job that launches it, whichever of the domain's jobs that is.
    assert sized_for(runner, "order_revenue_pipeline", "sales").resources == asdict(_LARGE)
    assert sized_for(runner, "sales_core_pipeline", "sales").resources["memory_limit_mb"] == 6144


def test_table_states_describes_what_the_catalog_holds_after_the_probe_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("sqlalchemy")  # PyIceberg's SQL catalog stands in for Polaris
    pa = pytest.importorskip("pyarrow")
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("test", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}")
    monkeypatch.setattr(product_dagster.gold_maintenance, "open_catalog", lambda: catalog)
    catalog.create_namespace("sales_gold")
    schema = pa.schema([("id", pa.int64()), ("note", pa.string())])
    orders = catalog.create_table("sales_gold.fct_orders", schema=schema, properties={"comment": "One per order."})
    with orders.update_schema() as update:
        update.update_column("id", doc="The order.")
    orders.append(pa.table({"id": [1, 2, 3], "note": ["a", "b", "c"]}, schema=schema))
    catalog.create_table("sales_gold.never_built", schema=schema)
    product_dagster.gold_maintenance.probe_write("zz_probe")
    product_dagster.gold_maintenance.probe_write("zz_probe")

    states = product_dagster.gold_maintenance.table_states(["sales_gold", "zz_probe", "missing"])

    assert states["missing"] is None
    assert (states["zz_probe"]["probe"]["snapshots"], states["zz_probe"]["probe"]["rows"]) == (2, 2)
    built = states["sales_gold"]["fct_orders"]
    current = catalog.load_table("sales_gold.fct_orders").current_snapshot()
    assert built == {
        "snapshots": 1,
        "rows": 3,
        "snapshot_id": str(current.snapshot_id),
        "committed_at": current.timestamp_ms / 1000,
        "comment": "One per order.",
        "columns": 2,
        "undocumented": ["note"],
    }
    empty = states["sales_gold"]["never_built"]
    assert (empty["rows"], empty["snapshot_id"], empty["committed_at"], empty["comment"]) == (0, "", None, "")
    json.dumps(states)


def test_table_states_scans_for_the_row_count_once_delete_files_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    # PyIceberg writes no delete files, so the merge-on-read summary another engine leaves is faked.
    summary = {"total-records": "120", "total-delete-files": "1"}
    snapshot = SimpleNamespace(snapshot_id=7, timestamp_ms=1000, summary=SimpleNamespace(additional_properties=summary))
    table = SimpleNamespace(
        metadata=SimpleNamespace(snapshots=[snapshot]),
        current_snapshot=lambda: snapshot,
        scan=lambda: SimpleNamespace(count=lambda: 100),
        properties={},
        schema=lambda: SimpleNamespace(fields=[]),
    )
    catalog = _FakeCatalog({"sales_gold": ["daily"]})
    monkeypatch.setattr(catalog, "load_table", lambda _identifier: table)
    monkeypatch.setattr(product_dagster.gold_maintenance, "open_catalog", lambda: catalog)

    assert product_dagster.gold_maintenance.table_states(["sales_gold"])["sales_gold"]["daily"]["rows"] == 100


def _isolation_catalog(monkeypatch: pytest.MonkeyPatch, *, succeeds: tuple[str, ...] = ()) -> list[tuple]:
    """A catalog that refuses every call but the own-catalog control and those named in `succeeds`."""
    from pyiceberg.exceptions import ForbiddenError, NoSuchTableError

    calls: list[tuple] = []
    made: set[str] = set()

    class Catalog:
        def __init__(self, warehouse: str, token: str | None) -> None:
            self.identity = (warehouse, token)

        def _do(self, operation: str, *args: Any) -> None:
            calls.append((operation, *self.identity, *args))
            own = self.identity == ("", None)
            if operation in succeeds or (own and operation == "list_namespaces"):
                made.update(args[:1])
                return
            raise ForbiddenError(f"refused {operation}")

        def list_namespaces(self) -> None:
            self._do("list_namespaces")

        def create_namespace_if_not_exists(self, _namespace: str) -> None:
            pass

        def create_table(self, identifier: str, *, schema: Any, location: str) -> None:
            self._do("create_table", identifier, location)

        def register_table(self, identifier: str, metadata_location: str) -> None:
            self._do("register_table", identifier, metadata_location)

        def purge_table(self, identifier: str) -> None:
            self._remove("purge_table", identifier)

        def drop_table(self, identifier: str) -> None:
            self._remove("drop_table", identifier)

        def _remove(self, operation: str, identifier: str) -> None:
            calls.append((operation, identifier))
            if identifier not in made:
                raise NoSuchTableError(identifier)
            made.discard(identifier)

    monkeypatch.setattr(
        product_dagster.gold_maintenance,
        "open_catalog",
        lambda warehouse="", token=None: Catalog(warehouse, token),
    )
    return calls


def test_the_isolation_probe_asks_as_this_stage_with_no_token_and_with_a_bad_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    calls = _isolation_catalog(monkeypatch)

    answers = product_dagster.gold_maintenance.probe_isolation("lakehouse_prod", "zz_probe", "s3://prod/x")

    assert answers["own_catalog"] is None
    refused = {name: answer["type"] for name, answer in answers.items() if answer}
    assert refused == dict.fromkeys(
        ["sibling_catalog", "no_token", "invalid_token", "create_table", "register_table"], "ForbiddenError"
    )
    listed = {call[1:] for call in calls if call[0] == "list_namespaces"}
    assert listed == {
        ("", None),
        ("lakehouse_prod", None),
        ("", ""),
        ("", product_dagster.gold_maintenance.INVALID_TOKEN),
    }


def test_the_isolation_probe_removes_a_table_it_should_not_have_been_able_to_make(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("pyarrow")
    calls = _isolation_catalog(monkeypatch, succeeds=("create_table", "register_table"))

    answers = product_dagster.gold_maintenance.probe_isolation("lakehouse_prod", "zz_probe", "s3://prod/x")

    assert (answers["create_table"], answers["register_table"]) == (None, None)
    assert ("purge_table", "zz_probe.location_probe") in calls
    # Purging a registered table would delete the files it names.
    assert ("drop_table", "zz_probe.register_probe") in calls
    assert ("purge_table", "zz_probe.register_probe") not in calls
    assert not [name for name in answers if name.endswith("_cleanup")]


def test_an_open_catalog_with_an_empty_token_sends_none(monkeypatch: pytest.MonkeyPatch) -> None:
    import pyiceberg.catalog

    loaded: list[dict] = []
    monkeypatch.setattr(pyiceberg.catalog, "load_catalog", lambda _name, **properties: loaded.append(properties))
    monkeypatch.setattr(product_dagster.gold_maintenance, "mint_token", lambda: "minted")
    for name, value in {
        "AWS_ACCESS_KEY_ID": "k",
        "AWS_SECRET_ACCESS_KEY": "s",
        "OPENLAKEFORGE_CATALOG_REST_URI": "http://polaris",
        "OPENLAKEFORGE_CATALOG_NAME": "lakehouse_dev",
    }.items():
        monkeypatch.setenv(name, value)

    product_dagster.gold_maintenance.open_catalog()
    product_dagster.gold_maintenance.open_catalog(warehouse="lakehouse_prod", token="")

    assert [(p["warehouse"], p.get("token")) for p in loaded] == [("lakehouse_dev", "minted"), ("lakehouse_prod", None)]


def test_data_files_lists_what_each_tables_current_snapshot_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("sqlalchemy")
    pa = pytest.importorskip("pyarrow")
    from pyiceberg.catalog.sql import SqlCatalog

    catalog = SqlCatalog("test", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}")
    monkeypatch.setattr(product_dagster.gold_maintenance, "open_catalog", lambda: catalog)
    catalog.create_namespace("sales_gold")
    schema = pa.schema([("id", pa.int64())])
    catalog.create_table("sales_gold.fct_orders", schema=schema).append(pa.table({"id": [1]}, schema=schema))
    catalog.create_table("sales_gold.never_built", schema=schema)

    files = product_dagster.gold_maintenance.data_files(["sales_gold"])["sales_gold"]

    assert files["never_built"] == []
    (path,) = files["fct_orders"]
    assert path.startswith(f"file://{tmp_path}") and path.endswith(".parquet")
