"""The Iceberg maintenance job: its settings per layer, from the Deployment Profile, and its schedule, from the project.

The schedule is in the optional ``MaintenancePolicy`` descriptor at ``lakehouse_code/maintenance.yml``, which the runtime
reads from the image.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import yaml

from .descriptors import LakehouseDescriptorError
from .sla import validate_cron

MAINTENANCE_POLICY_API_VERSION = "openlakeforge.io/v1beta1"
MAINTENANCE_POLICY_KIND = "MaintenancePolicy"
MAINTENANCE_POLICY_FILE = "maintenance.yml"
MAINTENANCE_DEFAULT_SCHEDULE = "0 4 * * 0"

# JSON, layer to the settings the Deployment Profile gives it. Activation sets it; unset means the defaults.
MAINTENANCE_SETTINGS_ENV = "OPENLAKEFORGE_MAINTENANCE_SETTINGS"
MAINTENANCE_LAYERS = ("silver", "gold")
MAINTENANCE_MINIMUMS = {
    # Trino refuses `expire_snapshots` / `remove_orphan_files` below `iceberg.expire-snapshots.min-retention` /
    # `iceberg.remove-orphan-files.min-retention`, both 7d by default, and infra/terraform/modules/query/trino sets
    # neither.
    "older_than_days": 7,
    # Floe's own floor. Its retry guard reads the snapshots this recent to tell whether a dead run committed its inputs.
    "retain_last": 10,
    "orphan_delay_days": 7,
}
MAINTENANCE_DEFAULTS: dict[str, int | bool] = {**MAINTENANCE_MINIMUMS, "compact": False}


def load_maintenance_schedule(lakehouse_root: str | Path) -> str:
    """The cron of ``maintenance.yml``, else the default one."""
    path = Path(lakehouse_root) / MAINTENANCE_POLICY_FILE
    if not path.is_file():
        return MAINTENANCE_DEFAULT_SCHEDULE
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise LakehouseDescriptorError(f"{path}: {exc}") from exc
    if not isinstance(document, Mapping):
        raise LakehouseDescriptorError(f"{path} must be an object")
    allowed = {"apiVersion", "kind", "schedule"}
    if unknown := sorted(str(key) for key in document if key not in allowed):
        raise LakehouseDescriptorError(f"{path}: unknown {unknown}; expected {sorted(allowed)}")
    if (document.get("apiVersion"), document.get("kind")) != (MAINTENANCE_POLICY_API_VERSION, MAINTENANCE_POLICY_KIND):
        raise LakehouseDescriptorError(
            f"{path}: apiVersion must be {MAINTENANCE_POLICY_API_VERSION!r} and kind {MAINTENANCE_POLICY_KIND!r}"
        )
    schedule = document.get("schedule", MAINTENANCE_DEFAULT_SCHEDULE)
    if problem := validate_cron(schedule):
        raise LakehouseDescriptorError(
            f"{path}: schedule: not a valid 5-field cron expression ({problem}), got {schedule!r}"
        )
    return str(schedule)
