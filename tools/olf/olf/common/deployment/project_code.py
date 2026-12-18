"""Docker build contexts for the project-code image."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

import yaml

from olf.common.deployment.context import DeploymentContext, DeploymentPaths
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.profile import ComputeEngine, resolve_declared_project


def project_code_build_args(context: DeploymentContext, base_image: str) -> dict[str, str]:
    """The project-code Dockerfile's build arguments. Spark (about 785 MB) is installed only for a profile using it."""
    args = {"PYTHON_BASE_IMAGE": base_image}
    if context.topology.compute_engine is ComputeEngine.SPARK:
        args["COMPUTE_ENGINES"] = ComputeEngine.SPARK.value
    return args


@contextmanager
def project_code_build_context(paths: DeploymentPaths) -> Iterator[Path]:
    """Yield a context with platform build assets and the selected project.

    The immutable distribution supplies the Dockerfile, dependency lock and
    shared libraries.  A writable ``--project-root`` supplies only product
    code, so its ``lakehouse_code`` must replace the bundled demo before the
    image is built.  Source mode has one tree already and needs no staging.
    """
    if paths.project.root == paths.project.distribution_root:
        yield paths.distribution_root
        return

    paths.work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="project-code-context-", dir=paths.work_root) as temporary:
        root = Path(temporary)
        for relative in ("images/project-code", "packages/core", "packages/runtime"):
            shutil.copytree(paths.distribution_root / relative, root / relative)
        shutil.copytree(paths.project.code_root, root / "lakehouse_code")
        yield root


_GENERATED_PARTS = frozenset({"__pycache__", "target", "dbt_packages", "logs"})


def _code_tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not _GENERATED_PARTS.intersection(path.relative_to(root).parts)
    }


def split_published_image(published: str) -> tuple[str, str]:
    """`repository:version@sha256:...` -> (repository, `version@sha256:...`); a pin without a digest is an error."""
    if "@sha256:" not in published:
        raise DeploymentPreconditionError(f"the pinned example project image {published!r} has no digest.")
    name, _, digest = published.partition("@")
    repository, _, version = name.rpartition(":")
    return repository, f"{version}@{digest}"


def release_stamped_image(distribution_root: Path, name: str) -> str | None:
    """A `components.images` pin, read from the catalog; `project_code` only a release stamps in (`release.yml`)."""
    catalog_path = distribution_root / "release/component-catalog.yaml"
    if not catalog_path.is_file():
        return None
    components = (yaml.safe_load(catalog_path.read_text()) or {}).get("components") or {}
    return (components.get("images") or {}).get(name)


def published_example_image(context: DeploymentContext, environ: Mapping[str, str]) -> str | None:
    """The release-pinned example project image, only when the project is the unmodified example.

    The catalog of a source checkout does not carry the pin: a release stamps its own digest in when it publishes the
    image (`release.yml`), so that image and the bundled `lakehouse_code/` come from the same commit. A checkout
    without one builds the example instead. The same goes for a declared project, an image override, an explicit
    `PROJECT_CODE_IMAGE_TAG` and a writable `lakehouse_code/` that differs from the bundled one: `olf init` writes no
    `spec.project`, and a user's edits must reach the cluster, never be replaced by the demo. A Spark profile builds
    too: the published image does not install Spark.
    """
    topology = context.topology
    if topology.compute_engine is ComputeEngine.SPARK:
        return None
    if resolve_declared_project(topology.project, topology.provider, environ).source != "public-example":
        return None
    if environ.get("PROJECT_CODE_IMAGE_TAG"):
        return None
    pinned = release_stamped_image(context.paths.distribution_root, "project_code")
    if pinned and not runs_bundled_example(context.paths):
        return None
    return pinned


def runs_bundled_example(paths: DeploymentPaths) -> bool:
    """Whether the project's `lakehouse_code/` is the distribution's own, unedited."""
    project_code = paths.repo_root / "lakehouse_code"
    bundled = paths.distribution_root / "lakehouse_code"
    return project_code == bundled or _code_tree(project_code) == _code_tree(bundled)
