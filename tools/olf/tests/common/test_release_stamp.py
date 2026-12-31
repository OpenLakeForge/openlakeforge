from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from olf.common.release import _readiness
from olf.common.release._manifest import ReleaseError, load_catalog
from olf.common.release._stamp import stamp_superset_image

ROOT = Path(__file__).resolve().parents[4]
CATALOG = "release/component-catalog.yaml"
VALUES = "infra/helm/values/local/superset.yaml"
REFERENCE = "ghcr.io/openlakeforge/openlakeforge/superset:9.9.9@sha256:" + "d" * 64


def _package_tree(tmp_path: Path) -> Path:
    """The real catalog, values and image source, with an unpublished change recorded as pending."""
    for relative in (CATALOG, VALUES):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / relative, tmp_path / relative)
    shutil.copytree(ROOT / "images/superset", tmp_path / "images/superset")
    (tmp_path / "images/superset/new_module.py").write_text("import trino\n")
    base = load_catalog(tmp_path / CATALOG)["components"]["images"]["superset_base"]
    current = _readiness._image_source_fingerprint(tmp_path, "superset", {"superset_base": base})
    catalog = (tmp_path / CATALOG).read_text()
    pending = f"  image_sources_pending:\n    superset: {current}\n  actions:\n"
    (tmp_path / CATALOG).write_text(catalog.replace("  actions:\n", pending))
    return tmp_path


@pytest.mark.parametrize("header", ["", " # awaiting a release", "\n"], ids=["plain", "comment", "blank line"])
def test_stamping_pins_the_built_image_and_leaves_nothing_pending(tmp_path: Path, header: str) -> None:
    root = _package_tree(tmp_path)
    text = (root / CATALOG).read_text()
    (root / CATALOG).write_text(text.replace("  image_sources_pending:", f"  image_sources_pending:{header}"))

    stamp_superset_image(root, REFERENCE)

    catalog = load_catalog(root / CATALOG)
    image = yaml.safe_load((root / VALUES).read_text())["image"]
    assert catalog["components"]["images"]["superset"] == REFERENCE
    assert f"{image['repository']}:{image['tag']}" == REFERENCE
    assert "image_sources_pending" not in catalog["components"]
    assert catalog["components"]["actions"]
    # The fingerprint now describes the source in this tree, so the gate accepts it with nothing pending.
    result = _readiness._check_image_source_pins(root, catalog)
    assert result.ok, result.detail


@pytest.mark.parametrize(
    "reference",
    ["ghcr.io/openlakeforge/openlakeforge/superset@sha256:" + "d" * 64, "superset:9.9.9"],
)
def test_stamping_refuses_a_reference_without_a_tag_and_digest(tmp_path: Path, reference: str) -> None:
    root = _package_tree(tmp_path)

    with pytest.raises(ReleaseError):
        stamp_superset_image(root, reference)


def test_stamping_writes_nothing_when_the_values_file_holds_another_pin(tmp_path: Path) -> None:
    root = _package_tree(tmp_path)
    (root / VALUES).write_text((root / VALUES).read_text().replace("superset\n  tag:", "other\n  tag:"))
    before = (root / CATALOG).read_text()

    with pytest.raises(ReleaseError, match="superset.yaml"):
        stamp_superset_image(root, REFERENCE)

    assert (root / CATALOG).read_text() == before
