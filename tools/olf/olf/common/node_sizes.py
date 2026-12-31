"""The node pool of a cloud cluster: `spec.cluster.nodes`, then what `release/node-sizes.yaml` or olf defaults to."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from olf.common.profile import NODE_KEYS, DeploymentTopology, NodesSpec, Provider, Size

NODE_SIZES_PATH = "release/node-sizes.yaml"
# The pool of the providers that do not follow `query.size`. A key absent here is left to the provider (the disk) or
# has no default (the azure type: subscription quotas differ).
_DEFAULTS: dict[Provider, dict[str, str | int]] = {
    Provider.AWS: {"type": "m7i.large", "count": 3, "min": 1, "max": 4},
    Provider.AZURE: {"count": 3},
}


@dataclass(frozen=True)
class NodePool:
    node_type: str
    node_count: int


@dataclass(frozen=True)
class NodeSetting:
    value: str | int | None
    source: str  # `profile`, `default` or `follows query=<size>`


def load_node_pool(distribution_root: Path, provider: str, size: Size) -> NodePool:
    path = distribution_root / NODE_SIZES_PATH
    try:
        row = yaml.safe_load(path.read_text(encoding="utf-8"))["sizes"][size.value][provider]
        pool = NodePool(str(row["node_type"]), int(row["node_count"]))
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{path} has no valid {provider} node pool for size {size.value!r}: {exc!r}") from exc
    if pool.node_count < 1:
        raise ValueError(f"{path}: {provider} {size.value} node_count must be at least 1")
    return pool


def resolve_nodes(distribution_root: Path, topology: DeploymentTopology) -> dict[str, NodeSetting]:
    """Each node pool key of a cloud provider with its value and where the value came from."""
    provider = topology.provider
    written = topology.nodes or NodesSpec()
    defaults = {key: NodeSetting(value, "default") for key, value in _DEFAULTS.get(provider, {}).items()}
    if provider in (Provider.SCALEWAY, Provider.OVHCLOUD):
        pool = load_node_pool(distribution_root, provider.value, topology.query_size)
        follows = f"follows query={topology.query_size.value}"
        defaults = {"type": NodeSetting(pool.node_type, follows), "count": NodeSetting(pool.node_count, follows)}
    resolved = {
        key: NodeSetting(value, "profile")
        if (value := getattr(written, key)) is not None
        else defaults.get(key, NodeSetting(None, "default"))
        for key in NODE_KEYS[provider]
    }
    if provider is Provider.AWS:
        # `count` pins the three sizes; `min` and `max` start the group at `min`.
        if written.count is not None:
            resolved["min"] = resolved["max"] = resolved["count"]
        elif written.min is not None:
            resolved["count"] = resolved["min"]
    return resolved
