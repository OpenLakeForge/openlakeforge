"""`lakehouse_code/jobs.yml` against its JSON Schema, the typed model and the project's own sources and products."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import yaml
from openlakeforge_core import LakehouseDescriptorError, load_lakehouse_inventory
from openlakeforge_core.job_profiles import JOB_PROFILES_FILE, load_job_profiles

from olf.common.contracts_check._report import CheckResult


def _check_job_profiles(repo_root: Path, *, schema_root: Path | None = None) -> CheckResult:
    """A project without `jobs.yml` is valid: every job keeps the platform's size."""
    name = "job_profiles"
    code = repo_root / "lakehouse_code"
    path = code / JOB_PROFILES_FILE
    if not path.is_file():
        return CheckResult(name, ok=True, detail=f"no {JOB_PROFILES_FILE}")
    schema = json.loads(((schema_root or repo_root / "docs/schema") / "job-profiles.schema.json").read_text("utf-8"))
    try:
        load_job_profiles(code, load_lakehouse_inventory(code, allow_incomplete=True))
        jsonschema.validate(yaml.safe_load(path.read_text("utf-8")), schema)
    except LakehouseDescriptorError as exc:
        return CheckResult(name, ok=False, detail=str(exc))
    except jsonschema.ValidationError as exc:
        return CheckResult(name, ok=False, detail=f"{JOB_PROFILES_FILE}: {exc.message}")
    return CheckResult(name, ok=True, detail=f"{JOB_PROFILES_FILE} valid")
