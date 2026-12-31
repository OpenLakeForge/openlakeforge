"""Naming an image after what it is built from, so any checkout can compute the reference of its own sources."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

import requests

from olf.common import log, registry
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.project_code import release_stamped_image

# What images/platform-api/Dockerfile copies, hashed in this order: a changed list or order renames the image.
PLATFORM_API_SOURCES = (
    "images/platform-api/Dockerfile",
    "images/platform-api/requirements.lock",
    "packages/core/openlakeforge_core",
    "packages/lakehouse-services/openlakeforge_services",
    "packages/platform-api/openlakeforge_platform_api",
)
# Where `.github/workflows/platform-api-image.yml` publishes the image of every merge to main.
PLATFORM_API_SOURCE_PREFIX = "ghcr.io/openlakeforge/openlakeforge/platform-api:src-"


def source_hash(root: Path, sources: Iterable[str], base_image: str) -> str:
    """12 hex digits of what an image is built from, the same on every machine: files ordered by their posix path,
    LF line endings (a checkout with `core.autocrlf` holds CRLF), no bytecode caches and no hidden files."""
    digest = hashlib.sha256(base_image.encode())
    for source in sources:
        files = {}
        for path in [root / source, *(root / source).rglob("*")]:
            relative = path.relative_to(root)
            if path.is_file() and not any(part == "__pycache__" or part.startswith(".") for part in relative.parts):
                files[relative.as_posix()] = path
        for name in sorted(files):
            digest.update(name.encode() + b"\0" + files[name].read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:12]


def platform_api_source_image(root: Path) -> str | None:
    """The image main publishes for this checkout's platform API sources; None outside a source checkout."""
    if not (root / ".git").exists() or not (root / PLATFORM_API_SOURCES[0]).is_file():
        return None
    # The base the release and the publish workflow build with, not a PROJECT_CODE_PYTHON_BASE_IMAGE override.
    base_image = str(release_stamped_image(root, "project_code_base"))
    return PLATFORM_API_SOURCE_PREFIX + source_hash(root, PLATFORM_API_SOURCES, base_image)


def require_published(image: str | None) -> None:
    """Before an apply: a source-named image the registry says it does not have stops here, not in a pod that cannot
    pull it. Every other image passes unasked, and a registry that cannot answer only warns."""
    if image is None or not image.startswith(PLATFORM_API_SOURCE_PREFIX):
        return
    try:
        status: int | str = registry.anonymous_manifest_status(image, method="head")
    except (requests.RequestException, ValueError) as exc:
        status = str(exc)
    if status == 200:
        return
    if status == 404:
        raise DeploymentPreconditionError(
            f"{image} is not published. Main publishes the image of its platform API sources a few minutes after a "
            "merge (the 'Platform API image' workflow): wait and re-run. For sources that are not on main, set "
            "PLATFORM_API_IMAGE to an image the cluster can pull, or on kind BUILD_PLATFORM_API_IMAGE=true to build "
            "them."
        )
    log.warn(f"could not check that {image} is published ({status}); continuing.")
