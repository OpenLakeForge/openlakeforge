"""`olf infra state export|restore` for onprem's platform root (#1758): take a copy of the Terraform state and put it
back, which is also how local state moves into a remote backend. Never `-force`, never a force-unlock: a push takes the
backend's lock, so a held lock makes `restore` fail with nothing changed."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.local.platform import ensure_staged_platform, init_platform


def is_remote(config: LocalDeploymentConfig) -> bool:
    """Whether the platform state lives in a backend rather than in `platform.tfstate`."""
    return config.context.topology.remote_state


def describe(document: dict[str, Any]) -> dict[str, Any]:
    resources = sum(len(resource.get("instances", [])) for resource in document.get("resources", []))
    return {"lineage": document.get("lineage"), "serial": document.get("serial"), "resources": resources}


def _write_private(path: Path, text: str) -> None:
    """Create `path` with mode 0600 and refuse to replace a file that exists."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise DeploymentPreconditionError(f"{path} already exists; olf does not overwrite it.") from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)


def _remote_state(config: LocalDeploymentConfig, tools: Toolkit, env: dict[str, str], *, moving: bool) -> str:
    """The backend's state as JSON, empty when there is none. `moving` allows the local state file that a deploy
    refuses, since restoring over it is how it moves."""
    config.context.prepare_directories()
    if moving:
        init_platform(config, tools, env=env, stream_output=False, allow_local_state=True)
    else:
        ensure_staged_platform(config, tools, env=env, environ={})
    return tools.terraform.state_pull(config.paths.platform_terraform_dir, env=env)


def export_state(config: LocalDeploymentConfig, tools: Toolkit, env: dict[str, str], output: Path) -> dict[str, Any]:
    if output.exists():
        raise DeploymentPreconditionError(f"{output} already exists; olf does not overwrite it.")
    if is_remote(config):
        text = _remote_state(config, tools, env, moving=False)
    elif config.paths.platform_state_path.is_file():
        text = config.paths.platform_state_path.read_text(encoding="utf-8")
    else:
        text = ""
    if not text.strip():
        raise DeploymentPreconditionError("there is no platform Terraform state to export yet.")
    _write_private(output, text)
    return describe(json.loads(text))


def restore_state(
    config: LocalDeploymentConfig, tools: Toolkit, env: dict[str, str], source: Path
) -> tuple[dict[str, Any], Path | None]:
    """Push `source` to the backend. Returns what was pushed and the backup of the state it replaced, if any."""
    if not is_remote(config):
        raise DeploymentPreconditionError(
            "spec.state has no remote backend, so there is nothing to restore into. Export the local state, "
            "select the backend in spec.state, then restore the file."
        )
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
        lineage, serial = document["lineage"], int(document["serial"])
    except (OSError, ValueError, KeyError, TypeError):
        raise DeploymentPreconditionError(f"{source} is not a Terraform state file.") from None
    platform_dir = config.paths.platform_terraform_dir
    current_text = _remote_state(config, tools, env, moving=True)
    current = json.loads(current_text) if current_text.strip() else {}
    backup = None
    # `init` makes the Kubernetes backend write an empty state with a fresh lineage: that is an empty backend.
    empty = not current.get("resources") and not current.get("outputs")
    if current and not empty:
        if current["lineage"] != lineage:
            raise DeploymentPreconditionError(
                f"the backend's state has lineage {current['lineage']!r} but {source} has {lineage!r}; "
                "nothing was changed."
            )
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        backup = config.paths.work_root / "state-backups" / f"{stamp}.tfstate"
        backup.parent.mkdir(parents=True, exist_ok=True)
        _write_private(backup, current_text)
    if current:
        # Terraform refuses an unforced push at or below the current serial, or of another lineage: go one serial
        # past it, and into the empty state's lineage when it has one.
        document["serial"] = max(serial, int(current["serial"]) + 1)
        document["lineage"] = current["lineage"]
    with tempfile.TemporaryDirectory() as scratch:  # state holds secrets: private dir, removed at once
        pushed = Path(scratch) / "state.json"
        pushed.write_text(json.dumps(document), encoding="utf-8")
        tools.terraform.state_push(platform_dir, pushed, env=env)
    after = json.loads(tools.terraform.state_pull(platform_dir, env=env) or "{}")
    # Persisting may advance the serial past the one pushed. An empty backend (S3 with no state object pulls an
    # empty document whose lineage it never persisted) stores the push as a new state with its own lineage and
    # serial, so there only the content can be compared.
    local = config.paths.platform_state_path
    if (
        current
        and not empty
        and (after.get("lineage") != document["lineage"] or int(after.get("serial", -1)) < document["serial"])
    ) or describe(after)["resources"] != describe(document)["resources"]:
        kept = []
        if local.is_file():
            kept.append("the local state file was left in place")
        if backup:
            kept.append(f"the previous state is in {backup}")
        raise DeploymentPreconditionError(
            f"the backend does not hold the pushed state (found serial {after.get('serial')}, "
            f"{describe(after)['resources']} resource instances); {' and '.join(kept) or 'nothing else was changed'}."
        )
    if empty and local.is_file():
        local.rename(local.with_name(f"{local.name}.moved"))
    return describe(after), backup
