"""The optional ``JobProfiles`` descriptor at ``lakehouse_code/jobs.yml``: the Kubernetes size of each Dagster job.

A job is sized as a whole, because the data it moves goes through all its steps: a named size, from the platform's
catalog, sets every pod the job runs. CPU and memory can then be set per part of the job, since a job runs several
pods and one number would not say which one it is for. A stage can override any of it. A job that ``jobs.yml`` says
nothing about on a stage keeps the platform's size.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from .alert_policy import STAGES
from .descriptors import LakehouseDescriptorError
from .inventory import LakehouseInventory

JOB_PROFILES_API_VERSION = "openlakeforge.io/v1beta1"
JOB_PROFILES_KIND = "JobProfiles"
JOB_PROFILES_FILE = "jobs.yml"
# The size catalog activation hands the pods (`SizeCatalog.to_json`): the runtime reads `jobs.yml` from the image,
# but the sizes are the platform's.
JOB_SIZES_ENV = "OPENLAKEFORGE_JOB_SIZES"

SIZES = ("small", "medium", "large")
# `run`: the run pod (dlt, the dbt CLI, the maintenance ops). `floe`: each Floe Job the job launches. `dbt`: the dbt
# step's own pod, where an engine that computes in the pod (Polars, DuckDB, Spark) runs.
PARTS = ("run", "floe", "dbt")
MAINTENANCE_JOBS = ("silver_maintenance", "gold_maintenance")

_RESOURCE_FIELDS = ("cpu", "memory_mb", "memory_limit_mb")
_CPU = re.compile(r"[1-9][0-9]*m?")


def product_job_name(product: str) -> str:
    return f"{product}_pipeline"


def job_parts(inventory: LakehouseInventory) -> dict[str, tuple[str, ...]]:
    """Every Dagster job of the project, with the parts it runs. A maintenance op runs in its run pod."""
    jobs: dict[str, tuple[str, ...]] = {product_job_name(product.id): PARTS for product in inventory.products}
    jobs.update({name: ("run",) for name in MAINTENANCE_JOBS})
    return jobs


# Kubernetes' termination reason. Exit code 137 alone is any SIGKILL, so it proves nothing about memory.
OOM_KILLED = "OOMKilled"
_PART_PODS = {"run": "run pod", "floe": "Floe Job", "dbt": "dbt step"}


def is_sized_by_jobs_yml(job: str) -> bool:
    """Whether `jobs.yml` can size the job: the project's product pipelines and the maintenance jobs."""
    return job in MAINTENANCE_JOBS or job.endswith(product_job_name(""))


def out_of_memory_hint(job: str, part: str, *, stage: str | None = None, limit: str | None = None) -> str:
    """One line: which pod of which job ran out of memory, its limit where the caller knows it, and the setting to
    raise. It is served cut to 300 characters by the platform API, so it stays short."""
    where = f" on {stage}" if stage else ""
    at = f" at its {limit} limit" if limit else ""
    killed = f"out of memory: the {_PART_PODS[part]} of {job}{where} was {OOM_KILLED}{at}."
    if not is_sized_by_jobs_yml(job):
        return f"{killed} {JOB_PROFILES_FILE} sizes only the project's jobs, and this run has the platform's size."
    setting = ".".join(["pipelines", job, *(["stages", stage] if stage else []), part, "memory_limit_mb"])
    return f"{killed} Raise {setting} in lakehouse_code/{JOB_PROFILES_FILE}."


@dataclass(frozen=True)
class JobResources:
    """A CPU request, a memory request and a memory limit. There is no CPU limit: throttling only slows a job."""

    cpu: str
    memory_mb: int
    memory_limit_mb: int

    def kubernetes(self) -> dict[str, dict[str, str]]:
        return {
            "requests": {"cpu": self.cpu, "memory": f"{self.memory_mb}Mi"},
            "limits": {"memory": f"{self.memory_limit_mb}Mi"},
        }


@dataclass(frozen=True)
class JobSize:
    run: JobResources
    floe: JobResources
    dbt: JobResources


@dataclass(frozen=True)
class SizeCatalog:
    """The platform's named sizes, and the one a stage's jobs start from (`spec.jobs.size`)."""

    default: str
    sizes: Mapping[str, JobSize]

    def to_json(self) -> str:
        sizes = {name: asdict(size) for name, size in self.sizes.items()}
        return json.dumps({"default": self.default, "sizes": sizes}, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str) -> SizeCatalog:
        document = json.loads(text)
        sizes = {
            name: JobSize(**{part: JobResources(**size[part]) for part in PARTS})
            for name, size in document["sizes"].items()
        }
        if document["default"] not in sizes:
            raise ValueError(f"{JOB_SIZES_ENV} names no size {document['default']!r}")
        return cls(document["default"], sizes)


@dataclass(frozen=True)
class _Setting:
    size: str | None
    parts: Mapping[str, Mapping[str, Any]]


@dataclass(frozen=True)
class JobProfiles:
    """Each listed job's setting, on every stage (`base`) and per stage."""

    base: Mapping[str, _Setting] = field(default_factory=dict)
    stages: Mapping[str, Mapping[str, _Setting]] = field(default_factory=dict)

    def jobs(self, stage: str) -> tuple[str, ...]:
        """The jobs `jobs.yml` sizes on `stage`."""
        return tuple(sorted({*self.base, *self.stages.get(stage, {})}))

    def size(self, job: str, stage: str, catalog: SizeCatalog) -> JobSize | None:
        """The job's size on `stage`; None where `jobs.yml` says nothing of it, so the platform's applies."""
        settings = [s for s in (self.base.get(job), self.stages.get(stage, {}).get(job)) if s is not None]
        if not settings:
            return None
        name = next((s.size for s in reversed(settings) if s.size), catalog.default)
        size = catalog.sizes[name]
        for setting in settings:
            for part, keys in setting.parts.items():
                size = replace(size, **{part: replace(getattr(size, part), **keys)})
        for part in PARTS:
            resources = getattr(size, part)
            if resources.memory_mb > resources.memory_limit_mb:
                raise LakehouseDescriptorError(
                    f"{JOB_PROFILES_FILE}: {job} on {stage}: {part} requests {resources.memory_mb} MiB, "
                    f"above its {resources.memory_limit_mb} MiB limit"
                )
        return size


def load_job_profiles(lakehouse_root: str | Path, inventory: LakehouseInventory) -> JobProfiles:
    """Every job's setting; empty without a ``jobs.yml``. A job the project does not run is refused."""
    path = Path(lakehouse_root) / JOB_PROFILES_FILE
    if not path.is_file():
        return JobProfiles()
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise LakehouseDescriptorError(f"{path}: {exc}") from exc
    root = _object(document, {"apiVersion", "kind", "pipelines"}, where=str(path))
    if root.get("apiVersion") != JOB_PROFILES_API_VERSION or root.get("kind") != JOB_PROFILES_KIND:
        raise LakehouseDescriptorError(
            f"{path}: apiVersion must be {JOB_PROFILES_API_VERSION!r} and kind {JOB_PROFILES_KIND!r}"
        )
    jobs = job_parts(inventory)
    base: dict[str, _Setting] = {}
    stages: dict[str, dict[str, _Setting]] = {}
    for job, entry in _object(root.get("pipelines", {}), set(jobs), where=f"{path}: pipelines").items():
        where = f"{path}: pipelines.{job}"
        fields = _object(entry, {"size", "stages", *jobs[job]}, where=where)
        if not fields:
            raise LakehouseDescriptorError(f"{where} must set a size, a part's resources or stages")
        if set(fields) - {"stages"}:
            base[job] = _setting(fields, where)
        for stage, value in _object(fields.get("stages", {}), set(STAGES), where=f"{where}.stages").items():
            stage_fields = _object(value, {"size", *jobs[job]}, where=f"{where}.stages.{stage}")
            if not stage_fields:
                raise LakehouseDescriptorError(f"{where}.stages.{stage} must set a size or a part's resources")
            stages.setdefault(stage, {})[job] = _setting(stage_fields, f"{where}.stages.{stage}")
    return JobProfiles(base, stages)


def _setting(fields: Mapping[str, Any], where: str) -> _Setting:
    size = fields.get("size")
    if "size" in fields and size not in SIZES:
        raise LakehouseDescriptorError(f"{where}.size must be one of {list(SIZES)}")
    parts = {part: _resources(fields[part], f"{where}.{part}") for part in PARTS if part in fields}
    return _Setting(size, parts)


def _resources(document: object, where: str) -> dict[str, Any]:
    values = dict(_object(document, set(_RESOURCE_FIELDS), where=where))
    if not values:
        raise LakehouseDescriptorError(f"{where} must set at least one of {list(_RESOURCE_FIELDS)}")
    cpu = values.get("cpu")
    if "cpu" in values and (not isinstance(cpu, str) or not _CPU.fullmatch(cpu)):
        raise LakehouseDescriptorError(f'{where}.cpu must be a quoted number of cores or millicores ("2", "500m")')
    for key in ("memory_mb", "memory_limit_mb"):
        value = values.get(key)
        if key in values and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
            raise LakehouseDescriptorError(f"{where}.{key} must be a positive integer, in MiB")
    return values


def _object(document: object, allowed: set[str], *, where: str) -> Mapping[str, Any]:
    if not isinstance(document, Mapping):
        raise LakehouseDescriptorError(f"{where} must be an object")
    unknown = sorted(str(key) for key in document if key not in allowed)
    if unknown:
        raise LakehouseDescriptorError(f"{where}: unknown {unknown}; expected {sorted(allowed)}")
    return document
