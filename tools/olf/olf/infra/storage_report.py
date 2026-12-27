"""What a stage's Bronze, Silver, Gold and ops storage holds, listed by its user-code pod."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from olf.infra import storage_report_pod as pod_script
from olf.infra.e2e._shell import E2EConfig
from olf.infra.e2e._trino import _pod_json
from olf.infra.stage_run import StageError, cfg_environ


@dataclass(frozen=True)
class StorageReport:
    stage: str
    layers: list[dict[str, Any]]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_report(cfg: E2EConfig, *, stage: str) -> StorageReport:
    """Raises `StageError` when a bucket cannot be listed."""
    env = cfg_environ(cfg)
    # The bucket names come from the contract, not the pod's environment: an activated code server has no
    # variable for the Gold or the ops bucket (`olf.common.runtime_contract.RUNTIME_ENV`).
    targets = [
        {"layer": layer, "bucket": env[f"OPENLAKEFORGE_STORAGE_{layer.upper()}_BUCKET"], "prefix": "", "uploads": True}
        for layer in ("bronze", "silver", "gold")
    ]
    # Listing uploads is bucket-wide, and the ops bucket is every stage's: its identity may list its own prefix only.
    targets.append(
        {
            "layer": "ops",
            "bucket": env["OPENLAKEFORGE_OPS_BUCKET_NAME"],
            "prefix": f"activations/{stage}/",
            "uploads": False,
        }
    )
    script = Path(pod_script.__file__).read_text(encoding="utf-8")
    pod, answer = _pod_json(cfg, script, json.dumps(targets), what="storage report")
    if "error" in answer:
        raise StageError(f"{answer['error']} (from {pod})")
    return StorageReport(stage, answer["layers"])


def render(report: StorageReport) -> str:
    header = ("LAYER", "LOCATION", "OBJECTS", "BYTES", "<1 MiB", "1-16 MiB", "16-128 MiB", ">=128 MiB", "UPLOADS")
    rows = [
        (
            layer["layer"],
            f"s3://{layer['bucket']}/{layer['prefix']}",
            str(layer["objects"]),
            _size(layer["bytes"]),
            *(
                f"{layer['file_sizes'][name]['objects']} ({_size(layer['file_sizes'][name]['bytes'])})"
                for name, _ in pod_script.SIZE_RANGES
            ),
            "-" if layer["unfinished_uploads"] is None else str(layer["unfinished_uploads"]),
        )
        for layer in report.layers
    ]
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(len(header))]
    lines = [f"Object storage of stage {report.stage}"]
    for row in [header, *rows]:
        lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip())
    return "\n".join(lines)


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    value = count / 1024
    for unit in ("KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"
