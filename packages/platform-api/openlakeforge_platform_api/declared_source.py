"""A stage's declared project, read from the revision it runs (ADR 0012) and parsed with the core readers.

The API image carries no `lakehouse_code`, so the only declared truth it can read is the activated revision in the ops
bucket: `activations/<stage>/ACTIVE.json`, the activation it names, that revision's sidecar, then the `descriptors`
and `dbt` files, each checked against the sidecar's digest. They are written to a scratch directory, parsed by the same
loaders `olf` uses (so a term link, a metric's columns and a join path mean here what they mean in Git), and the
directory is removed. Only the parsed result is kept, per stage, until the stage's activation changes.
"""

from __future__ import annotations

import hashlib
import logging
import posixpath
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from botocore.exceptions import BotoCoreError, ClientError
from openlakeforge_core.descriptors import LakehouseDescriptorError
from openlakeforge_core.gold_roles import scan_gold_roles
from openlakeforge_core.inventory import LakehouseInventory, load_lakehouse_inventory
from openlakeforge_core.product_dependencies import ProductDependencies
from openlakeforge_core.project_activation import ProjectActivationError, read_active
from openlakeforge_core.project_revision import ProjectRevisionError, revision_prefix, sidecar_components, sidecar_key
from openlakeforge_core.semantic import SemanticInventory
from openlakeforge_core.semantic_validate import DbtModel, scan_dbt_models

log = logging.getLogger(__name__)

# A revision's descriptors and Gold models are a few dozen small YAML and SQL files. These keep a revision that is
# not one from filling the API's memory or disk.
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_FILES = 2000
_DBT_MODELS = "lakehouse_code/gold/models/"
_DBT_SUFFIXES = (".yml", ".yaml", ".sql")
# `+access` defaults and the package name that qualified `ref()`s resolve against live here, not in the models.
_DBT_PROJECT = "lakehouse_code/gold/dbt_project.yml"


class DeclaredUnavailable(Exception):
    """The stage's declared project cannot be read; the message is the reason and holds no bucket, key or path."""


class ObjectStore(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Any: ...  # noqa: N803 - boto3's names


@dataclass(frozen=True)
class DeclaredProject:
    stage: str
    project_revision: str
    activation_revision: str
    inventory: LakehouseInventory
    semantic: SemanticInventory
    dependencies: ProductDependencies
    dbt: Mapping[tuple[str, str], DbtModel]
    # product -> model -> Fact, Dimension or Mart
    roles: Mapping[str, Mapping[str, str]]


class _Reader:
    def __init__(self, store: ObjectStore, bucket: str) -> None:
        self._store = store
        self._bucket = bucket

    def read(self, key: str, *, limit: int = MAX_FILE_BYTES) -> bytes | None:
        try:
            body = self._store.get_object(Bucket=self._bucket, Key=key)["Body"]
            content: bytes = body.read(limit + 1)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            log.warning("the ops bucket refused a read of a project revision object: %s", exc)
            raise DeclaredUnavailable("the object store refused the read of the activated project") from exc
        except (BotoCoreError, OSError) as exc:
            log.warning("the ops bucket is unreachable for a project revision read: %s", exc)
            raise DeclaredUnavailable("the object store is unreachable") from exc
        if len(content) > limit:
            raise DeclaredUnavailable("a file of the activated project is larger than the API reads")
        return content


def active_activation(store: ObjectStore, bucket: str, stage: str) -> tuple[str, str] | None:
    """`(activation_revision, project_revision)` of the stage, or None when nothing was ever activated there."""
    try:
        active = read_active(_Reader(store, bucket), stage=stage)
    except ProjectActivationError as exc:
        raise DeclaredUnavailable(f"the stage's activation cannot be read: {exc}") from exc
    return None if active is None else (active.activation_revision, active.project_revision)


def load_declared(
    store: ObjectStore, bucket: str, stage: str, activation: str, project_revision: str
) -> DeclaredProject:
    reader = _Reader(store, bucket)
    sidecar = reader.read(sidecar_key(project_revision))
    if sidecar is None:
        raise DeclaredUnavailable("the activated revision's sidecar is missing")
    try:
        components = sidecar_components(sidecar.decode("utf-8", errors="replace"), project_revision)
    except ProjectRevisionError as exc:
        raise DeclaredUnavailable(f"the activated revision's sidecar is unusable: {exc}") from exc
    wanted: dict[tuple[str, str], str] = {}
    for component in components:
        if component.name == "descriptors":
            wanted.update({(component.name, path): digest for path, digest in component.entries.items()})
        elif component.name == "dbt":
            wanted.update(
                {
                    (component.name, path): digest
                    for path, digest in component.entries.items()
                    if path == _DBT_PROJECT or (path.startswith(_DBT_MODELS) and path.endswith(_DBT_SUFFIXES))
                }
            )
    if not any(name == "descriptors" for name, _ in wanted):
        raise DeclaredUnavailable("the activated revision has no descriptors")
    if len(wanted) > MAX_FILES:
        raise DeclaredUnavailable("the activated project has more files than the API reads")
    prefix = revision_prefix(project_revision)
    try:
        scratch = tempfile.TemporaryDirectory(prefix="olf-declared-")
    except OSError as exc:
        # The pod's root filesystem is read-only; a writable /tmp is a volume the deployment mounts.
        log.warning("no scratch space to read the activated project: %s", exc)
        raise DeclaredUnavailable("the platform API has no scratch space to read the activated project") from exc
    with scratch as scratch_path:
        root = Path(scratch_path)
        for (kind, path), digest in sorted(wanted.items()):
            _write(root, path, _checked(reader, f"{prefix}/{kind}/{path}", path, digest))
        try:
            inventory = load_lakehouse_inventory(root)
            semantic = inventory.semantic_inventory
            dependencies = inventory.product_dependencies
            products = [product.id for product in inventory.products]
            dbt = scan_dbt_models(root / "lakehouse_code" / "gold", products)
            roles, _ = scan_gold_roles(root / "lakehouse_code" / "gold", products)
        except (LakehouseDescriptorError, OSError, ValueError) as exc:
            raise DeclaredUnavailable(f"the activated project does not load: {_scrub(str(exc), root)}") from exc
    return DeclaredProject(
        stage=stage,
        project_revision=project_revision,
        activation_revision=activation,
        inventory=inventory,
        semantic=semantic,
        dependencies=dependencies,
        dbt=dbt,
        roles=roles,
    )


def _checked(reader: _Reader, key: str, path: str, digest: str) -> bytes:
    content = reader.read(key)
    if content is None:
        raise DeclaredUnavailable(f"{path} is missing from the activated revision")
    if hashlib.sha256(content).hexdigest() != digest:
        raise DeclaredUnavailable(f"{path} does not match the digest in the revision sidecar")
    return content


def _write(root: Path, path: str, content: bytes) -> None:
    normal = posixpath.normpath(path)
    if normal.startswith(("/", "..")) or normal != path:
        raise DeclaredUnavailable("the activated revision names a file outside the project")
    target = root / normal
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def _scrub(message: str, root: Path) -> str:
    """The scratch directory's name is no use to the caller; paths read relative to the project."""
    return message.replace(f"{root}/", "").replace(str(root), "project")
