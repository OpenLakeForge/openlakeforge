"""Pin the images a release just built into the tree it packages.

The catalog cannot hold the digest of an image built from its own commit, so
the release edits its checkout before building the distribution. The edits are
textual, to keep the comments of both files.
"""

from __future__ import annotations

import re
from pathlib import Path

from olf.common.release._manifest import DEFAULT_CATALOG_PATH, ReleaseError, load_catalog
from olf.common.release._readiness import _IMAGE_SOURCE_PINS, _image_source_fingerprint

SUPERSET_VALUES_PATH = "infra/helm/values/local/superset.yaml"
_PINNED_REFERENCE = re.compile(r"^(?P<repository>[^@]+?):(?P<tag>[^:@/]+@sha256:[0-9a-f]{64})$")


def _replace_once(text: str, old: str, new: str, where: str) -> str:
    if text.count(old) != 1:
        raise ReleaseError(f"expected exactly one {old.strip()!r} in {where}, found {text.count(old)}")
    return text.replace(old, new)


def stamp_superset_image(repo_root: Path, reference: str) -> None:
    """Pin `reference` (`repository:version@sha256:...`), built from this checkout, as the Superset image.

    The catalog and the values file take the new digest, the catalog records the fingerprint of the source it was
    built from, and nothing stays pending.
    """
    new = _PINNED_REFERENCE.match(reference)
    if new is None:
        raise ReleaseError(f"{reference!r} is not <repository>:<version>@sha256:<digest>")
    components = load_catalog(repo_root / DEFAULT_CATALOG_PATH)["components"]
    old_reference = components["images"]["superset"]
    old = _PINNED_REFERENCE.match(old_reference)
    if old is None:
        raise ReleaseError(f"components.images.superset {old_reference!r} is not a tag and digest pin")
    fingerprint = _image_source_fingerprint(
        repo_root, "superset", {key: components["images"][key] for key in _IMAGE_SOURCE_PINS["superset"]}
    )

    catalog_path = repo_root / DEFAULT_CATALOG_PATH
    catalog = catalog_path.read_text()
    catalog = _replace_once(
        catalog, f"    superset: {old_reference}\n", f"    superset: {reference}\n", DEFAULT_CATALOG_PATH
    )
    catalog = _replace_once(
        catalog,
        f"    superset: {components['image_sources']['superset']}\n",
        f"    superset: {fingerprint}\n",
        DEFAULT_CATALOG_PATH,
    )
    catalog = re.sub(r"(?m)^  image_sources_pending:.*\n(?:(?:    .*)?\n)+", "", catalog)

    values_path = repo_root / SUPERSET_VALUES_PATH
    values = values_path.read_text()
    values = _replace_once(
        values,
        f'  repository: {old["repository"]}\n  tag: "{old["tag"]}"\n',
        f'  repository: {new["repository"]}\n  tag: "{new["tag"]}"\n',
        SUPERSET_VALUES_PATH,
    )

    catalog_path.write_text(catalog)
    values_path.write_text(values)
