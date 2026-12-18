"""`lakehouse_code/jobs.yml` against its JSON Schema, the typed model, the project's own jobs and the size catalog."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import yaml
from openlakeforge_core import LakehouseDescriptorError, load_lakehouse_inventory
from openlakeforge_core.alert_policy import STAGES
from openlakeforge_core.job_profiles import JOB_PROFILES_FILE, load_job_profiles

from olf.common.contracts_check._report import CheckResult
from olf.common.job_sizing import load_size_catalog
from olf.common.profile import Size


def _check_job_profiles(repo_root: Path, *, distribution_root: Path) -> CheckResult:
    """A project without `jobs.yml` is valid: every job keeps the platform's size.

    The profile's `spec.jobs.size` is not known here, so a job without a size of its own must resolve from each one.
    """
    name = "job_profiles"
    code = repo_root / "lakehouse_code"
    path = code / JOB_PROFILES_FILE
    if not path.is_file():
        return CheckResult(name, ok=True, detail=f"no {JOB_PROFILES_FILE}")
    schema = json.loads((distribution_root / "docs/schema/job-profiles.schema.json").read_text("utf-8"))
    try:
        profiles = load_job_profiles(code, load_lakehouse_inventory(code, allow_incomplete=True))
        jsonschema.validate(yaml.safe_load(path.read_text("utf-8")), schema)
        for default in Size:
            catalog = load_size_catalog(distribution_root, default)
            for stage in STAGES:
                for job in profiles.jobs(stage):
                    try:
                        profiles.size(job, stage, catalog)
                    except LakehouseDescriptorError as exc:
                        raise LakehouseDescriptorError(f"{exc} (when spec.jobs.size is {default.value})") from exc
    except LakehouseDescriptorError as exc:
        return CheckResult(name, ok=False, detail=str(exc))
    except jsonschema.ValidationError as exc:
        return CheckResult(name, ok=False, detail=f"{JOB_PROFILES_FILE}: {exc.message}")
    return CheckResult(name, ok=True, detail=f"{JOB_PROFILES_FILE} valid")
