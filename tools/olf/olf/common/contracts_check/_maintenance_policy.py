"""`lakehouse_code/maintenance.yml` against the typed model and its JSON Schema."""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import yaml
from openlakeforge_core import LakehouseDescriptorError
from openlakeforge_core.maintenance import MAINTENANCE_POLICY_FILE, load_maintenance_schedule

from olf.common.contracts_check._report import CheckResult


def _check_maintenance_policy(repo_root: Path, *, schema_root: Path) -> CheckResult:
    """A project without `maintenance.yml` is valid: the job keeps its default schedule."""
    name = "maintenance_policy"
    code = repo_root / "lakehouse_code"
    path = code / MAINTENANCE_POLICY_FILE
    if not path.is_file():
        return CheckResult(name, ok=True, detail=f"no {MAINTENANCE_POLICY_FILE}")
    schema = json.loads((schema_root / "maintenance-policy.schema.json").read_text("utf-8"))
    try:
        load_maintenance_schedule(code)
        jsonschema.validate(yaml.safe_load(path.read_text("utf-8")), schema)
    except LakehouseDescriptorError as exc:
        return CheckResult(name, ok=False, detail=str(exc))
    except jsonschema.ValidationError as exc:
        return CheckResult(name, ok=False, detail=f"{MAINTENANCE_POLICY_FILE}: {exc.message}")
    return CheckResult(name, ok=True, detail=f"{MAINTENANCE_POLICY_FILE} valid")
