from __future__ import annotations

import json
import sys
from pathlib import Path

import hcl2
import pytest
import yaml
from conftest import E2E_REPO_ROOT
from openlakeforge_core.job_profiles import JobResources, SizeCatalog

from olf.common.deployment.context import DeploymentContext, job_variables
from olf.common.job_sizing import JOB_SIZES_PATH, JobSizingError, load_job_sizing, load_size_catalog
from olf.common.profile import Size, resolve_topology, validate_deployment_profile

sys.path.insert(0, str(E2E_REPO_ROOT / "packages/runtime"))

from openlakeforge_runtime.floe_profile import render_profile  # noqa: E402

_STAGE_ENV = {
    "OPENLAKEFORGE_STAGE": "dev",
    "OPENLAKEFORGE_STORAGE_BRONZE_BUCKET": "lakehouse-bronze",
    "OPENLAKEFORGE_STORAGE_SILVER_BUCKET": "lakehouse-silver",
    "OPENLAKEFORGE_ARTIFACT_BASE_URI": "s3://openlakeforge-ops/activations/dev",
    "OPENLAKEFORGE_CATALOG_REST_URI": "http://polaris:8181/api/catalog",
    "OPENLAKEFORGE_CATALOG_TOKEN_URI": "http://polaris:8181/api/catalog/v1/oauth/tokens",
    "OPENLAKEFORGE_CATALOG_NAME": "lakehouse_dev",
    "OPENLAKEFORGE_CATALOG_FLOE_CREDENTIALS_SECRET_NAME": "polaris-dev-floe-creds",
    "OPENLAKEFORGE_PROJECT_CODE_IMAGE": "ghcr.io/acme/project-code@sha256:" + "a" * 64,
    "OPENLAKEFORGE_KUBE_NAMESPACE": "olf-dev",
    "AWS_REGION": "us-east-1",
}


def _gibibytes(quantity: str) -> float:
    return float(quantity.removesuffix("Gi")) if quantity.endswith("Gi") else float(quantity.removesuffix("Mi")) / 1024


def test_small_is_exactly_the_defaults_a_root_keeps_when_it_passes_no_sizing() -> None:
    # A root passes nothing for `small`, so these defaults are what a small stack runs with.
    small = load_job_sizing(E2E_REPO_ROOT, Size.SMALL)
    dagster_values = yaml.safe_load((E2E_REPO_ROOT / "infra/helm/values/local/dagster.yaml").read_text())
    with (E2E_REPO_ROOT / "infra/terraform/modules/orchestration/dagster/variables.tf").open() as handle:
        module = {name: body for block in hcl2.load(handle)["variable"] for name, body in block.items()}
    floe = render_profile(_STAGE_ENV)["execution"]["runner"]

    assert small.max_run_seconds == dagster_values["dagsterDaemon"]["runMonitoring"]["maxRuntimeSeconds"]
    assert module["run_pod_resources"]["default"] == {
        "requests": {"cpu": small.run_pod.cpu_request, "memory": small.run_pod.memory_request},
        "limits": {"memory": small.run_pod.memory_limit},
    }
    assert floe["resources"] == {
        "cpu": small.floe_job.cpu_request,
        "memory_mb": small.floe_job.memory_request_mb,
        "memory_limit_mb": small.floe_job.memory_limit_mb,
    }
    assert floe["timeout_seconds"] == small.floe_job.timeout_seconds


def test_a_larger_size_gives_runs_and_floe_jobs_more_memory_and_time() -> None:
    sizing = [load_job_sizing(E2E_REPO_ROOT, size) for size in (Size.SMALL, Size.MEDIUM, Size.LARGE)]

    for smaller, larger in zip(sizing, sizing[1:], strict=False):
        assert larger.max_run_seconds > smaller.max_run_seconds
        assert larger.floe_job.timeout_seconds > smaller.floe_job.timeout_seconds
        assert larger.floe_job.memory_limit_mb > smaller.floe_job.memory_limit_mb
        assert _gibibytes(larger.run_pod.memory_limit) > _gibibytes(smaller.run_pod.memory_limit)


@pytest.mark.parametrize("size", list(Size))
def test_every_floe_job_leaves_room_above_floes_duckdb_cap_and_ends_before_its_run(size: Size) -> None:
    sizing = load_job_sizing(E2E_REPO_ROOT, size)

    # Floe caps DuckDB at 4 GB and asks for pods sized at that + 2 GiB.
    assert sizing.floe_job.memory_limit_mb >= 6 * 1024
    assert sizing.floe_job.timeout_seconds < sizing.max_run_seconds
    assert _gibibytes(sizing.run_pod.memory_request) <= _gibibytes(sizing.run_pod.memory_limit)


def _write_sizes(root: Path, mutate) -> Path:
    release = root / "release"
    release.mkdir(parents=True)
    document = yaml.safe_load((E2E_REPO_ROOT / JOB_SIZES_PATH).read_text())
    mutate(document["sizes"])
    (release / "job-sizes.yaml").write_text(yaml.safe_dump(document))
    return root


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda sizes: sizes.pop("medium"), "defines no size 'medium'"),
        (lambda sizes: sizes["medium"].update(replicas=3), "must set exactly"),
        (lambda sizes: sizes["medium"]["run_pod"].pop("memory_limit"), "run_pod must set exactly"),
        (lambda sizes: sizes["medium"]["floe_job"].update(memory_limit_mb="12Gi"), "must be a positive integer"),
        (lambda sizes: sizes["medium"]["floe_job"].update(memory_request_mb=99999), "more memory than its limit"),
        (lambda sizes: sizes["medium"].update(max_run_seconds=60), "must exceed floe_job.timeout_seconds"),
        (lambda sizes: sizes["medium"].pop("max_concurrent_runs"), "must set exactly"),
        (lambda sizes: sizes["medium"].update(max_concurrent_runs=0), "max_concurrent_runs must be a positive integer"),
        (lambda sizes: sizes["medium"].update(max_concurrent_runs=True), "max_concurrent_runs must be a positive integer"),
    ],
)
def test_a_malformed_mapping_is_refused_by_name(tmp_path: Path, mutate, message: str) -> None:
    with pytest.raises(JobSizingError, match=message):
        load_job_sizing(_write_sizes(tmp_path, mutate), Size.MEDIUM)


def test_each_size_carries_the_run_limit_of_its_query_size() -> None:
    runs = [load_job_sizing(E2E_REPO_ROOT, size).terraform_value()["max_concurrent_runs"] for size in Size]

    assert runs == [2, 4, 6]


def test_the_roots_receive_the_profiles_size_as_one_typed_variable(tmp_path: Path) -> None:
    document = yaml.safe_load((E2E_REPO_ROOT / "openlakeforge.yaml").read_text())
    document["spec"]["jobs"] = {"size": "large"}
    topology = resolve_topology(validate_deployment_profile(document))
    context = DeploymentContext.local(repo_root=tmp_path, distribution_root=E2E_REPO_ROOT, topology=topology)

    sizing = json.loads(job_variables(context)["job_sizing"])

    assert sizing == load_job_sizing(E2E_REPO_ROOT, Size.LARGE).terraform_value()
    assert sizing["size"] == "large"


def test_the_pods_get_every_size_in_the_units_a_jobs_yml_entry_uses() -> None:
    catalog = load_size_catalog(E2E_REPO_ROOT, Size.MEDIUM)

    assert catalog.default == "medium" and set(catalog.sizes) == {size.value for size in Size}
    # The same small as the run pod and the Floe Job get when the stage sizes nothing.
    assert catalog.sizes["small"].run == JobResources(cpu="250m", memory_mb=512, memory_limit_mb=2048)
    assert catalog.sizes["small"].floe == JobResources(cpu="500m", memory_mb=1024, memory_limit_mb=6144)
    assert SizeCatalog.from_json(catalog.to_json()) == catalog


def test_a_run_pod_quantity_the_catalog_cannot_read_is_refused_by_name(tmp_path: Path) -> None:
    root = _write_sizes(tmp_path, lambda sizes: sizes["large"]["run_pod"].update(memory_limit="8G"))

    with pytest.raises(JobSizingError, match=r"sizes.large.run_pod.memory_limit must be a whole number of Mi or Gi"):
        load_size_catalog(root, Size.SMALL)
