"""The optional ``JobProfiles`` descriptor at ``lakehouse_code/jobs.yml``: the Kubernetes size of each job.

A source's dlt load, a domain's Floe Job and a product's dbt build grow with their own data, so each is sized on its
own, and a stage can override the size of any of them. The keys of ``resources`` are those of a Floe runner. A job with
no size on a stage keeps the platform's.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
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
# `run`: the run pod (dlt, the dbt CLI, the maintenance ops). `floe`: each Floe Job the job launches. `dbt`: the dbt
# step's own pod, where an engine that computes in the pod (Polars, DuckDB, Spark) runs.
PARTS = ("run", "floe", "dbt")

_SECTIONS = ("sources", "domains", "products")
_RESOURCE_FIELDS = {"cpu", "memory_mb", "memory_limit_mb"}
_CPU = re.compile(r"[1-9][0-9]*m?")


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
class JobProfiles:
    """One stage's sizes by source name (dlt), domain name (Floe) and product id (dbt)."""

    sources: Mapping[str, JobResources] = field(default_factory=dict)
    domains: Mapping[str, JobResources] = field(default_factory=dict)
    products: Mapping[str, JobResources] = field(default_factory=dict)


def load_job_profiles(lakehouse_root: str | Path, inventory: LakehouseInventory, stage: str = "") -> JobProfiles:
    """The job sizes of ``stage``; empty without a ``jobs.yml``.

    Every stage's sizes are validated whatever ``stage`` is, and a job the project does not declare is refused.
    """
    path = Path(lakehouse_root) / JOB_PROFILES_FILE
    if not path.is_file():
        return JobProfiles()
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise LakehouseDescriptorError(f"{path}: {exc}") from exc
    root = _object(document, {"apiVersion", "kind", *_SECTIONS}, where=str(path))
    if root.get("apiVersion") != JOB_PROFILES_API_VERSION or root.get("kind") != JOB_PROFILES_KIND:
        raise LakehouseDescriptorError(
            f"{path}: apiVersion must be {JOB_PROFILES_API_VERSION!r} and kind {JOB_PROFILES_KIND!r}"
        )
    declared = {
        "sources": {source.name for source in inventory.sources},
        "domains": {domain.name for domain in inventory.domains},
        "products": {product.id for product in inventory.products},
    }
    return JobProfiles(
        **{
            section: _section(root.get(section, {}), declared[section], stage, where=f"{path}: {section}")
            for section in _SECTIONS
        }
    )


def _section(document: object, declared: set[str], stage: str, *, where: str) -> dict[str, JobResources]:
    sizes = {}
    for name, job in _object(document, declared, where=where).items():
        job_where = f"{where}.{name}"
        fields = _object(job, {"resources", "stages"}, where=job_where)
        stages = {
            key: _resources(
                _object(value, {"resources"}, where=f"{job_where}.stages.{key}"), f"{job_where}.stages.{key}"
            )
            for key, value in _object(fields.get("stages", {}), set(STAGES), where=f"{job_where}.stages").items()
        }
        default = _resources(fields, job_where) if "resources" in fields else None
        if default is None and not stages:
            raise LakehouseDescriptorError(f"{job_where} must set resources, or a stage's under stages")
        size = stages.get(stage, default)
        if size is not None:
            sizes[name] = size
    return sizes


def _resources(job: Mapping[str, Any], where: str) -> JobResources:
    where = f"{where}.resources"
    values = _object(job.get("resources"), _RESOURCE_FIELDS, where=where)
    if set(values) != _RESOURCE_FIELDS:
        raise LakehouseDescriptorError(f"{where} must set {sorted(_RESOURCE_FIELDS)}")
    cpu = values["cpu"]
    if not isinstance(cpu, str) or not _CPU.fullmatch(cpu):
        raise LakehouseDescriptorError(f'{where}.cpu must be a quoted number of cores or millicores ("2", "500m")')
    for key in ("memory_mb", "memory_limit_mb"):
        if not isinstance(values[key], int) or isinstance(values[key], bool) or values[key] < 1:
            raise LakehouseDescriptorError(f"{where}.{key} must be a positive integer, in MiB")
    if values["memory_mb"] > values["memory_limit_mb"]:
        raise LakehouseDescriptorError(f"{where}.memory_mb must not exceed memory_limit_mb")
    return JobResources(cpu, values["memory_mb"], values["memory_limit_mb"])


def _object(document: object, allowed: set[str], *, where: str) -> Mapping[str, Any]:
    if not isinstance(document, Mapping):
        raise LakehouseDescriptorError(f"{where} must be an object")
    unknown = sorted(str(key) for key in document if key not in allowed)
    if unknown:
        raise LakehouseDescriptorError(f"{where}: unknown {unknown}; expected {sorted(allowed)}")
    return document
