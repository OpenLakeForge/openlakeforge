from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest
from openlakeforge_core import load_lakehouse_inventory
from openlakeforge_core.job_profiles import (
    JobProfiles,
    JobResources,
    SizeCatalog,
    load_job_profiles,
    out_of_memory_hint,
    product_job_name,
)

from olf.common.contracts_check._job_profiles import _check_job_profiles
from olf.common.job_sizing import load_size_catalog
from olf.common.profile import Size

ROOT = Path(__file__).parents[4]
_HEAD = "apiVersion: openlakeforge.io/v1beta1\nkind: JobProfiles\n"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    ignore = shutil.ignore_patterns("target", "dbt_packages", "logs", "__pycache__", "examples")
    shutil.copytree(ROOT / "lakehouse_code", tmp_path / "lakehouse_code", ignore=ignore)
    (tmp_path / "lakehouse_code/jobs.yml").unlink(missing_ok=True)
    return tmp_path


def _check(project: Path, text: str):
    (project / "lakehouse_code/jobs.yml").write_text(_HEAD + text, encoding="utf-8")
    return _check_job_profiles(project, distribution_root=ROOT)


def _profiles(project: Path) -> JobProfiles:
    code = project / "lakehouse_code"
    return load_job_profiles(code, load_lakehouse_inventory(code))


def _catalog(default: Size = Size.SMALL) -> SizeCatalog:
    return load_size_catalog(ROOT, default)


def test_a_project_without_jobs_yml_sizes_no_job(project: Path) -> None:
    assert _profiles(project).jobs("prod") == ()
    assert _check_job_profiles(project, distribution_root=ROOT).ok


def test_a_named_size_sets_every_part_of_the_job(project: Path) -> None:
    result = _check(project, "pipelines:\n  order_revenue_pipeline: {size: large}\n")

    assert result.ok, result.detail
    assert _profiles(project).size("order_revenue_pipeline", "dev", _catalog()) == _catalog().sizes["large"]


def test_a_stage_overrides_the_size_and_a_part_keeps_the_keys_it_does_not_set(project: Path) -> None:
    result = _check(
        project,
        "pipelines:\n"
        "  order_revenue_pipeline:\n"
        "    size: medium\n"
        "    stages:\n"
        "      prod: {size: large, floe: {memory_limit_mb: 32768}}\n",
    )
    profiles, catalog = _profiles(project), _catalog()

    assert result.ok, result.detail
    assert profiles.size("order_revenue_pipeline", "dev", catalog) == catalog.sizes["medium"]
    prod = profiles.size("order_revenue_pipeline", "prod", catalog)
    assert prod is not None and prod.run == catalog.sizes["large"].run
    assert prod.floe == JobResources(cpu="4", memory_mb=16384, memory_limit_mb=32768)


def test_a_job_without_a_size_starts_from_the_stages_default(project: Path) -> None:
    _check(project, 'pipelines:\n  customer_health_pipeline:\n    stages: {prod: {run: {cpu: "1"}}}\n')
    profiles = _profiles(project)

    prod = profiles.size("customer_health_pipeline", "prod", _catalog(Size.MEDIUM))

    assert prod is not None and prod.run == JobResources(cpu="1", memory_mb=1024, memory_limit_mb=4096)
    # Sized for PROD only: DEV keeps the platform's size.
    assert profiles.jobs("dev") == () and profiles.size("customer_health_pipeline", "dev", _catalog()) is None


def test_the_maintenance_jobs_are_sized_like_any_job(project: Path) -> None:
    result = _check(project, "pipelines:\n  iceberg_maintenance: {stages: {prod: {size: medium}}}\n")

    assert result.ok, result.detail
    assert _profiles(project).jobs("prod") == ("iceberg_maintenance",)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("pipelines:\n  order_revenue: {size: large}\n", r"pipelines: unknown \['order_revenue'\]"),
        ("pipelines:\n  order_revenue_pipeline: {size: huge}\n", "size must be one of"),
        ("pipelines:\n  order_revenue_pipeline: {}\n", "must set a size"),
        ("pipelines:\n  order_revenue_pipeline: {stages: {staging: {size: large}}}\n", "staging"),
        ("pipelines:\n  order_revenue_pipeline: {stages: {prod: {}}}\n", "prod"),
        ('pipelines:\n  iceberg_maintenance: {floe: {cpu: "2"}}\n', "floe"),
        ('pipelines:\n  iceberg_maintenance: {dbt: {cpu: "2"}}\n', "dbt"),
        ("pipelines:\n  order_revenue_pipeline: {run: {}}\n", "run"),
        ("pipelines:\n  order_revenue_pipeline: {run: {cpu: 2}}\n", "cpu"),
        ("pipelines:\n  order_revenue_pipeline: {run: {memory_mb: 2Gi}}\n", "memory_mb"),
        # The runtime loads jobs.yml without the schema, so the loader must refuse a null itself.
        ("pipelines:\n  order_revenue_pipeline: {size: null}\n", "size must be one of"),
        ("pipelines:\n  order_revenue_pipeline: {run: {cpu: null}}\n", "cpu must be a quoted"),
        ("pipelines:\n  order_revenue_pipeline: {run: {memory_mb: null}}\n", "memory_mb must be a positive"),
        ("pipelines:\n  order_revenue_pipeline: {run: {memory_limit_mb: null}}\n", "memory_limit_mb must be a pos"),
        ("sources:\n  crm: {size: large}\n", "sources"),
    ],
)
def test_a_setting_that_could_not_apply_is_refused(project: Path, text: str, message: str) -> None:
    result = _check(project, text)

    assert not result.ok and re.search(message, result.detail), result.detail


def test_a_request_above_the_limit_it_resolves_to_is_refused(project: Path) -> None:
    # small's run pod is limited to 2 GiB, so this request fits only a stage whose default is larger.
    result = _check(project, "pipelines:\n  order_revenue_pipeline: {run: {memory_mb: 3072}}\n")

    assert not result.ok and "spec.jobs.size is small" in result.detail, result.detail


@pytest.mark.parametrize(
    ("job", "stage", "setting"),
    [
        ("order_revenue_pipeline", "prod", "pipelines.order_revenue_pipeline.stages.prod.run.memory_limit_mb"),
        ("iceberg_maintenance", "dev", "pipelines.iceberg_maintenance.stages.dev.run.memory_limit_mb"),
        ("order_revenue_pipeline", None, "pipelines.order_revenue_pipeline.run.memory_limit_mb"),
    ],
)
def test_the_out_of_memory_hint_names_the_setting_to_raise(job: str, stage: str | None, setting: str) -> None:
    assert f"Raise {setting} in lakehouse_code/jobs.yml." in out_of_memory_hint(job, "run", stage=stage)


def test_the_out_of_memory_hint_fits_the_platform_apis_bound() -> None:
    job = product_job_name("a_rather_long_data_product_name_here")

    assert len(out_of_memory_hint(job, "floe", stage="prod", limit="24576Mi")) <= 300
