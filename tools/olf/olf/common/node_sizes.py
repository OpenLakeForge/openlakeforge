"""The node pool a `query.size` needs, read from `release/node-sizes.yaml`."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from olf.common.profile import Size

NODE_SIZES_PATH = "release/node-sizes.yaml"


@dataclass(frozen=True)
class NodePool:
    node_type: str
    node_count: int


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
