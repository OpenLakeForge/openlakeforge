from __future__ import annotations

from pathlib import Path

import pytest
from conftest import E2E_REPO_ROOT

from olf.common.node_sizes import load_node_pool
from olf.common.profile import Size


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
@pytest.mark.parametrize("size", list(Size))
def test_every_provider_has_a_node_pool_for_every_size(provider: str, size: Size) -> None:
    pool = load_node_pool(E2E_REPO_ROOT, provider, size)

    assert pool.node_type
    assert pool.node_count >= 1


def test_a_missing_or_empty_row_is_reported_with_the_file(tmp_path: Path) -> None:
    (tmp_path / "release").mkdir()
    (tmp_path / "release/node-sizes.yaml").write_text("sizes: {small: {scaleway: {node_type: X, node_count: 0}}}")

    with pytest.raises(ValueError, match="node_count must be at least 1"):
        load_node_pool(tmp_path, "scaleway", Size.SMALL)
    with pytest.raises(ValueError, match="no valid ovhcloud node pool"):
        load_node_pool(tmp_path, "ovhcloud", Size.SMALL)
