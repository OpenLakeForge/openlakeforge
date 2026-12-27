"""The per-layer settings of the Iceberg maintenance job, which `olf` validates and the runtime applies."""

from __future__ import annotations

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
