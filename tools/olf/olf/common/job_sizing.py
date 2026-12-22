"""`spec.jobs.size` as run and Floe Job capacity, read from `release/job-sizes.yaml`.

The profile names a size and nothing else; this module is the one place a size
becomes resources and timeouts. `olf` hands the result to the local and
s3-cloud roots as the `job_sizing` Terraform variable.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml
from openlakeforge_core.job_profiles import JobResources, JobSize, SizeCatalog

from olf.common.profile import Size

JOB_SIZES_PATH = "release/job-sizes.yaml"

_SIZE_FIELDS = {"max_concurrent_runs", "max_run_seconds", "run_pod", "floe_job"}
_RUN_POD_FIELDS = ("cpu_request", "memory_request", "memory_limit")
_FLOE_JOB_FIELDS = ("cpu_request", "memory_request_mb", "memory_limit_mb", "timeout_seconds")


class JobSizingError(RuntimeError):
    """`release/job-sizes.yaml` is missing a size or malformed."""


@dataclass(frozen=True)
class RunPod:
    cpu_request: str
    memory_request: str
    memory_limit: str


@dataclass(frozen=True)
class FloeJob:
    cpu_request: str
    memory_request_mb: int
    memory_limit_mb: int
    timeout_seconds: int


@dataclass(frozen=True)
class JobSizing:
    size: str
    max_concurrent_runs: int
    max_run_seconds: int
    run_pod: RunPod
    floe_job: FloeJob

    def terraform_value(self) -> dict[str, Any]:
        """The `job_sizing` variable, which the local and s3-cloud roots declare field for field."""
        return asdict(self)


def load_job_sizing(distribution_root: Path, size: Size) -> JobSizing:
    path = distribution_root / JOB_SIZES_PATH
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise JobSizingError(f"cannot read {path}: {exc}") from exc
    sizes = document.get("sizes") if isinstance(document, Mapping) else None
    entry = sizes.get(size.value) if isinstance(sizes, Mapping) else None
    if not isinstance(entry, Mapping):
        raise JobSizingError(f"{path} defines no size {size.value!r}")
    where = f"{path}: sizes.{size.value}"
    if set(entry) != _SIZE_FIELDS:
        raise JobSizingError(f"{where} must set exactly {sorted(_SIZE_FIELDS)}")
    run_pod = _fields(entry["run_pod"], _RUN_POD_FIELDS, f"{where}.run_pod")
    floe_job = _fields(entry["floe_job"], _FLOE_JOB_FIELDS, f"{where}.floe_job")
    sizing = JobSizing(
        size=size.value,
        max_concurrent_runs=_positive(entry["max_concurrent_runs"], f"{where}.max_concurrent_runs"),
        max_run_seconds=_positive(entry["max_run_seconds"], f"{where}.max_run_seconds"),
        run_pod=RunPod(**{field: _text(run_pod[field], f"{where}.run_pod.{field}") for field in _RUN_POD_FIELDS}),
        floe_job=FloeJob(
            cpu_request=_text(floe_job["cpu_request"], f"{where}.floe_job.cpu_request"),
            memory_request_mb=_positive(floe_job["memory_request_mb"], f"{where}.floe_job.memory_request_mb"),
            memory_limit_mb=_positive(floe_job["memory_limit_mb"], f"{where}.floe_job.memory_limit_mb"),
            timeout_seconds=_positive(floe_job["timeout_seconds"], f"{where}.floe_job.timeout_seconds"),
        ),
    )
    if sizing.floe_job.memory_request_mb > sizing.floe_job.memory_limit_mb:
        raise JobSizingError(f"{where}.floe_job requests more memory than its limit")
    # The Floe Job runs inside a Dagster run; a run limit below it would end the run first.
    if sizing.floe_job.timeout_seconds >= sizing.max_run_seconds:
        raise JobSizingError(f"{where}.max_run_seconds must exceed floe_job.timeout_seconds")
    return sizing


def load_size_catalog(distribution_root: Path, default: Size) -> SizeCatalog:
    """Every size as the parts a `jobs.yml` entry sets, with `default` as the stage's.

    The dbt step takes the Floe Job's resources: an engine that computes in that pod holds the same tables in memory
    as Floe does. Not measured yet.
    """
    sizes = {}
    for size in Size:
        sizing = load_job_sizing(distribution_root, size)
        floe = JobResources(
            cpu=sizing.floe_job.cpu_request,
            memory_mb=sizing.floe_job.memory_request_mb,
            memory_limit_mb=sizing.floe_job.memory_limit_mb,
        )
        run = JobResources(
            cpu=sizing.run_pod.cpu_request,
            memory_mb=_mib(sizing.run_pod.memory_request, f"sizes.{size.value}.run_pod.memory_request"),
            memory_limit_mb=_mib(sizing.run_pod.memory_limit, f"sizes.{size.value}.run_pod.memory_limit"),
        )
        sizes[size.value] = JobSize(run=run, floe=floe, dbt=floe)
    return SizeCatalog(default.value, sizes)


def _mib(quantity: str, where: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]*)(Mi|Gi)", quantity)
    if match is None:
        raise JobSizingError(f"{JOB_SIZES_PATH}: {where} must be a whole number of Mi or Gi, not {quantity!r}")
    return int(match[1]) * (1024 if match[2] == "Gi" else 1)


def _fields(document: object, fields: tuple[str, ...], where: str) -> Mapping[str, Any]:
    if not isinstance(document, Mapping) or set(document) != set(fields):
        raise JobSizingError(f"{where} must set exactly {list(fields)}")
    return document


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise JobSizingError(f"{where} must be a non-empty string")
    return value


def _positive(value: object, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise JobSizingError(f"{where} must be a positive integer")
    return value
