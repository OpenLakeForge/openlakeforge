"""Hand-edited Terraform variables files are no longer read: find them, and say where each setting went."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path

from olf.common.deployment.errors import DeploymentPreconditionError

# The one variable per provider that named a file outside the default paths.
_ENV_VARIABLE = {"aws": "AWS_TFVARS_FILE", "azure": "AZURE_TFVARS_FILE"}
_NAME = re.compile(r"^[ \t]*(\w+)\s*=", re.MULTILINE)

_MOVED = {
    "default_tags": "spec.provider.tags",
    "tags": "spec.provider.tags",
    "public_access_cidrs": "spec.cluster.api_access_cidrs",
    "api_server_authorized_ip_ranges": "spec.cluster.api_access_cidrs",
    "kubernetes_version": "spec.cluster.kubernetes_version",
    "resource_group_name": "spec.provider.account.resource_group",
    "create_resource_group": "spec.provider.account.create_resource_group",
    "node_vm_size": "spec.cluster.nodes.type",
    "node_os_disk_size_gb": "spec.cluster.nodes.disk_gb",
    "node_count": "spec.cluster.nodes.count",
    "node_instance_types": "spec.cluster.nodes.type",
    "node_desired_size": "spec.cluster.nodes.count",
    "node_min_size": "spec.cluster.nodes.min",
    "node_max_size": "spec.cluster.nodes.max",
    "location": "spec.provider.region",
}
_UNSUPPORTED = (
    "vpc_cidr",
    "project_code_ecr_repository_name",
    "bucket_name_prefix",
    "bronze_bucket_name",
    "silver_bucket_name",
    "gold_bucket_name",
    "ops_bucket_name",
    "rds_instance_class",
    "acr_sku",
    "dns_prefix",
)

LegacyTfvars = tuple[tuple[str, Path], ...]


def find_legacy_tfvars(
    scope: str,
    environ: Mapping[str, str],
    *,
    repo_root: Path,
    foundation_dir: Path,
    platform_dir: Path,
    var_file: Path | None,
) -> LegacyTfvars:
    """The tfvars sources olf used to read for `scope`: `--var-file`, the provider's variable, the default files."""
    found: list[tuple[str, Path]] = []
    if var_file is not None:
        found.append(("--var-file", var_file if var_file.is_absolute() else repo_root / var_file))
    if name := _ENV_VARIABLE.get(scope):
        if raw := environ.get(name):
            found.append((name, Path(raw) if Path(raw).is_absolute() else repo_root / raw))
        roots = {"aws": (foundation_dir, platform_dir), "azure": (foundation_dir,)}[scope]
        defaults = (root / "sandbox.tfvars" for root in roots)
        found.extend(("sandbox.tfvars", path) for path in defaults if path.is_file())
    return tuple(found)


def _variable_names(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".json":
            document = json.loads(text)
            return list(document) if isinstance(document, dict) else []
    except (OSError, ValueError):
        return []
    return _NAME.findall(text)


def require_no_legacy_tfvars(found: LegacyTfvars) -> None:
    """Refuse a tfvars file, naming each one found and where its variables went."""
    if not found:
        return
    names = list(dict.fromkeys(name for _, path in found for name in _variable_names(path)))
    parts = [
        "Terraform variables files are no longer read. Found: "
        + ", ".join(f"{label} ({path})" for label, path in found)
        + "."
    ]
    if moved := [f"{name} -> {_MOVED[name]}" for name in names if name in _MOVED]:
        parts.append("Move into the profile or the environment: " + "; ".join(moved) + ".")
    if gone := [name for name in names if name in _UNSUPPORTED]:
        parts.append("No longer supported: " + ", ".join(gone) + ".")
    if other := [name for name in names if name not in _MOVED and name not in _UNSUPPORTED]:
        parts.append("Not read: " + ", ".join(other) + ".")
    fixes = [
        "drop --var-file"
        if label == "--var-file"
        else f"delete {path}"
        if label == "sandbox.tfvars"
        else f"unset {label}"
        for label, path in found
    ]
    parts.append(f"To continue, {', '.join(fixes)}, then rerun.")
    raise DeploymentPreconditionError(" ".join(parts))
