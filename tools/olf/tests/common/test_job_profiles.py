from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from openlakeforge_core import load_lakehouse_inventory
from openlakeforge_core.job_profiles import JobProfiles, JobResources, load_job_profiles

from olf.common.contracts_check._job_profiles import _check_job_profiles

ROOT = Path(__file__).parents[4]
_HEAD = "apiVersion: openlakeforge.io/v1beta1\nkind: JobProfiles\n"
_SIZE = '{resources: {cpu: "2", memory_mb: 4096, memory_limit_mb: 8192}}'


@pytest.fixture
def project(tmp_path: Path) -> Path:
    ignore = shutil.ignore_patterns("target", "dbt_packages", "logs", "__pycache__", "examples")
    shutil.copytree(ROOT / "lakehouse_code", tmp_path / "lakehouse_code", ignore=ignore)
    (tmp_path / "lakehouse_code/jobs.yml").unlink(missing_ok=True)
    return tmp_path


def _check(project: Path, text: str):
    (project / "lakehouse_code/jobs.yml").write_text(_HEAD + text, encoding="utf-8")
    return _check_job_profiles(project, schema_root=ROOT / "docs/schema")


def test_a_project_without_jobs_yml_sizes_nothing(project: Path) -> None:
    code = project / "lakehouse_code"

    assert load_job_profiles(code, load_lakehouse_inventory(code)) == JobProfiles()
    assert _check_job_profiles(project, schema_root=ROOT / "docs/schema").ok


def test_each_dlt_floe_and_dbt_job_has_its_own_size(project: Path) -> None:
    result = _check(
        project, f"sources:\n  crm: {_SIZE}\ndomains:\n  sales: {_SIZE}\nproducts:\n  order_revenue: {_SIZE}\n"
    )
    code = project / "lakehouse_code"
    profiles = load_job_profiles(code, load_lakehouse_inventory(code))

    assert result.ok, result.detail
    size = JobResources(cpu="2", memory_mb=4096, memory_limit_mb=8192)
    assert profiles == JobProfiles(sources={"crm": size}, domains={"sales": size}, products={"order_revenue": size})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (f"sources:\n  crm: {{stages: {{staging: {_SIZE}}}}}\n", r"crm.stages: unknown \['staging'\]"),
        ('sources:\n  crm: {stages: {prod: {resources: {cpu: "1"}}}}\n', "stages.prod.resources must set"),
        (f"products:\n  order_revenu: {_SIZE}\n", r"products: unknown \['order_revenu'\]"),
        (f"gold:\n  order_revenue: {_SIZE}\n", r"unknown \['gold'\]"),
        ("sources:\n  crm: {}\n", "crm must set resources"),
        ('sources:\n  crm: {resources: {cpu: "1"}}\n', "crm.resources must set"),
        ("sources:\n  crm: {resources: {cpu: 1, memory_mb: 1, memory_limit_mb: 1}}\n", "cpu must be a quoted"),
        ('sources:\n  crm: {resources: {cpu: "1", memory_mb: 2Gi, memory_limit_mb: 1}}\n', "memory_mb must be a pos"),
        ('sources:\n  crm: {resources: {cpu: "1", memory_mb: 2, memory_limit_mb: 1}}\n', "must not exceed"),
    ],
)
def test_a_size_that_could_not_apply_is_refused(project: Path, text: str, message: str) -> None:
    import re

    result = _check(project, text)

    assert not result.ok and re.search(message, result.detail), result.detail


def test_a_stage_overrides_a_jobs_size_and_the_others_keep_it(project: Path) -> None:
    prod = '{resources: {cpu: "8", memory_mb: 16384, memory_limit_mb: 32768}}'
    result = _check(
        project,
        f"domains:\n  sales:\n    resources: {{cpu: 500m, memory_mb: 1024, memory_limit_mb: 2048}}\n"
        f"    stages: {{prod: {prod}}}\nproducts:\n  order_revenue:\n    stages: {{prod: {prod}}}\n",
    )
    code = project / "lakehouse_code"
    dev, production = (load_job_profiles(code, load_lakehouse_inventory(code), stage) for stage in ("dev", "prod"))

    assert result.ok, result.detail
    assert (dev.domains["sales"].memory_limit_mb, production.domains["sales"].memory_limit_mb) == (2048, 32768)
    # Sized for PROD only: DEV keeps the platform's size.
    assert "order_revenue" not in dev.products and production.products["order_revenue"].cpu == "8"
