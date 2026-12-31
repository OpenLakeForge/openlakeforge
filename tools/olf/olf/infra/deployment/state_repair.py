"""Repair of a platform state that a create which did not finish left unusable; every provider needs it."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from olf.common import log
from olf.common.deployment.context import DeploymentPaths
from olf.common.files import write_private_text
from olf.common.tooling.terraform import declares_remote_backend
from olf.common.tooling.toolkit import Toolkit


def resource_address(resource: Mapping[str, Any], instance: Mapping[str, Any]) -> str:
    """The Terraform address of one instance of a resource as the state file records it."""
    base = ".".join(part for part in (resource.get("module"), resource["type"], resource["name"]) if part)
    key = instance.get("index_key")
    return base if key is None else f"{base}[{json.dumps(key)}]"


def read_platform_state(paths: DeploymentPaths, tools: Toolkit, *, env: Mapping[str, str]) -> str | None:
    """The platform state as JSON; None without a local state file. A remote root has to be initialized."""
    # A local state is read as a file: `terraform state pull` and `push` take no `-state=`.
    if declares_remote_backend(paths.platform_terraform_dir):
        return tools.terraform.state_pull(paths.platform_terraform_dir, env=env)
    state_path = paths.platform_state_path
    return state_path.read_text() if state_path.is_file() else None


def drop_null_identities(state: Mapping[str, Any]) -> list[str]:
    """Remove, in place, every stored `kubernetes_*` identity whose fields are all null; returns their addresses.

    hashicorp/kubernetes 2.38 records an identity per resource, and a create that fails after the object exists
    (a rollout wait that times out) stores it with every field null. The next refresh reads the real identity,
    Terraform rejects it as an "Unexpected Identity Change", and every later apply aborts before planning.
    Terraform accepts a refreshed identity when none was stored. The rest of the entry stays, its `tainted` status
    included, so the next apply replaces the object and waits for it again. `terraform import` cannot do this repair:
    it reads no data source, and the providers and `for_each` keys of the root depend on some.
    """
    dropped = []
    for resource in state.get("resources", []):
        if resource.get("mode") != "managed" or not resource["type"].startswith("kubernetes_"):
            continue
        for instance in resource.get("instances", []):
            identity = instance.get("identity")
            if not isinstance(identity, dict) or any(value is not None for value in identity.values()):
                continue
            del instance["identity"]
            instance.pop("identity_schema_version", None)
            dropped.append(resource_address(resource, instance))
    return dropped


def repair_null_identities(paths: DeploymentPaths, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    """Run it after `terraform init` and before anything that refreshes the whole platform root."""
    state_path = paths.platform_state_path
    platform_dir = paths.platform_terraform_dir
    remote = declares_remote_backend(platform_dir)
    state_text = read_platform_state(paths, tools, env=env)
    if state_text is None:
        return
    state = json.loads(state_text or "{}")
    dropped = drop_null_identities(state)
    if not dropped:
        return
    log.warn(f"Repairing the state of {', '.join(dropped)}: an interrupted create stored a null identity.")
    state["serial"] = int(state.get("serial", 0)) + 1  # Terraform refuses an unforced push at or below the current one
    if not remote:
        write_private_text(state_path, json.dumps(state))
        return
    with tempfile.TemporaryDirectory() as scratch:  # state can hold secrets: private dir, removed at once
        repaired = Path(scratch) / "state.json"
        repaired.write_text(json.dumps(state))
        tools.terraform.state_push(platform_dir, repaired, env=env)
