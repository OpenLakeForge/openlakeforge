"""When the Iceberg maintenance job runs and what it keeps in each layer.

The project sets both in the optional ``MaintenancePolicy`` descriptor at ``lakehouse_code/maintenance.yml``, which the
runtime reads from the image.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .descriptors import LakehouseDescriptorError
from .sla import validate_cron

MAINTENANCE_POLICY_API_VERSION = "openlakeforge.io/v1beta1"
MAINTENANCE_POLICY_KIND = "MaintenancePolicy"
MAINTENANCE_POLICY_FILE = "maintenance.yml"
MAINTENANCE_DEFAULT_SCHEDULE = "0 4 * * 0"

# JSON, layer to its settings. olf 0.9.0-beta.1 sets it from the Deployment Profile; `maintenance.yml` replaced it.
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


@dataclass(frozen=True)
class MaintenancePolicy:
    schedule: str = MAINTENANCE_DEFAULT_SCHEDULE
    # Layer to the settings the project gives it, and nothing it leaves out: the job owns the defaults.
    layers: Mapping[str, Mapping[str, int | bool]] = field(default_factory=dict)


def load_maintenance_policy(lakehouse_root: str | Path) -> MaintenancePolicy:
    """``maintenance.yml``, or the defaults for a project without one."""
    path = Path(lakehouse_root) / MAINTENANCE_POLICY_FILE
    if not path.is_file():
        return MaintenancePolicy()
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise LakehouseDescriptorError(f"{path}: {exc}") from exc
    _check_object(document, {"apiVersion", "kind", "schedule", *MAINTENANCE_LAYERS}, where=str(path))
    if (document.get("apiVersion"), document.get("kind")) != (MAINTENANCE_POLICY_API_VERSION, MAINTENANCE_POLICY_KIND):
        raise LakehouseDescriptorError(
            f"{path}: apiVersion must be {MAINTENANCE_POLICY_API_VERSION!r} and kind {MAINTENANCE_POLICY_KIND!r}"
        )
    schedule = document.get("schedule", MAINTENANCE_DEFAULT_SCHEDULE)
    if problem := validate_cron(schedule):
        raise LakehouseDescriptorError(
            f"{path}: schedule: not a valid 5-field cron expression ({problem}), got {schedule!r}"
        )
    return MaintenancePolicy(
        schedule=str(schedule),
        layers={
            layer: _layer_settings(document[layer], where=f"{path}: {layer}")
            for layer in MAINTENANCE_LAYERS
            if layer in document
        },
    )


def _layer_settings(document: Any, *, where: str) -> dict[str, int | bool]:
    _check_object(document, set(MAINTENANCE_DEFAULTS), where=where)
    for name, value in document.items():
        minimum = MAINTENANCE_MINIMUMS.get(name)
        if minimum is None:
            if not isinstance(value, bool):
                raise LakehouseDescriptorError(f"{where}.{name} must be a boolean")
        elif not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise LakehouseDescriptorError(f"{where}.{name} must be an integer of at least {minimum}")
    return dict(document)


def _check_object(document: Any, allowed: set[str], *, where: str) -> None:
    if not isinstance(document, Mapping):
        raise LakehouseDescriptorError(f"{where} must be an object")
    if unknown := sorted(str(key) for key in document if key not in allowed):
        raise LakehouseDescriptorError(f"{where}: unknown {unknown}; expected {sorted(allowed)}")
