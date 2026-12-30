"""Local Superset and project-code image build/load.

There is no `kind`-less Docker-node fallback: the local provider already
hard-requires `kind` (kubeconfig export, `kind get nodes` during prefetch).
"""

from __future__ import annotations

import hashlib
import json
import platform
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from olf.common import log
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.image_build import (
    build_duckdb_query_image,
    build_platform_api_image,
    build_query_gateway_image,
    build_superset_image,
)
from olf.common.tooling.toolkit import Toolkit
from olf.infra.project_revision import LOCAL_IMAGE_REPOSITORY, is_local_image


def load_image_into_kind(image: str, config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    if not tools.docker.image_exists(image, env=env):
        raise DeploymentPreconditionError(f"local image '{image}' does not exist. Build it first.")
    if config.cluster.name not in tools.kind.get_clusters(env=env):
        raise DeploymentPreconditionError(
            f"kind cluster '{config.cluster.name}' does not exist. Run the foundation phase first."
        )
    log.step(f"Loading {image} into kind cluster '{config.cluster.name}'")
    tools.kind.load_docker_image(image, cluster_name=config.cluster.name, env=env)
    log.step(f"Loaded {image}")


def containerd_name(reference: str) -> str:
    """The fully qualified name containerd and the CRI record for a Docker reference."""
    head, _, rest = reference.partition("/")
    if not rest:
        return f"docker.io/library/{reference}"
    if head == "docker.io" and "/" not in rest:
        return f"docker.io/library/{rest}"
    if "." in head or ":" in head or head == "localhost":
        return reference
    return f"docker.io/{reference}"


def split_digest_reference(image: str) -> tuple[str, str]:
    """`repo[:tag]@sha256:...` -> (`repo`, `sha256:...`). containerd's CRI drops the tag of a reference with both."""
    repository, digest = image.split("@", 1)
    prefix, _, name = repository.rpartition("/")
    repository = f"{prefix}/{name.split(':', 1)[0]}" if prefix else name.split(":", 1)[0]
    return repository, digest


def load_digest_image_into_kind(
    image: str, config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
) -> None:
    """Load a digest-pinned image so kubelet finds it under that digest reference.

    `docker save` of a `repo@sha256:...` reference writes no name, and the
    manifest it writes is not the registry's, so after a plain `kind load` the
    node holds the layers but nothing called `repo@sha256:...`. Kubelet then
    pulls from the registry with no credentials: a public image hides this,
    a private one fails `unauthorized`. Loading under a tag and naming
    the result after the digest in each node's containerd closes that gap
    without handing registry credentials to the cluster.
    """
    from olf.infra.deployment.local import prefetch

    repository, digest = split_digest_reference(image)
    nodes = tools.kind.get_nodes(config.cluster.name, env=env)
    # A deploy loads the image it builds, and activating the revision asks for it again.
    if nodes and prefetch.image_present_on_all_nodes(tools.docker, f"{repository}@{digest}", nodes, env=env):
        log.step(f"Image already present on every kind node: {image}")
        return
    tagged = f"{repository}:{digest.replace(':', '-')}"
    if not is_local_image(image):  # a local image was tagged this way when it was built
        tools.docker.tag(image, tagged, env=env)
    load_image_into_kind(tagged, config, tools, env=env)
    source, target = containerd_name(tagged), containerd_name(f"{repository}@{digest}")
    for node in nodes:
        tools.docker.exec_(node, ["ctr", "--namespace=k8s.io", "images", "tag", "--force", source, target], env=env)


def load_local_image_into_kind(
    image: str, config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
) -> str:
    """Load a built, unpushed image into kind and return the `LOCAL_IMAGE_REPOSITORY@<image ID>` reference to it.

    The image ID makes a rebuilt image a different reference, so a changed image is a changed pod spec and rolls.
    """
    image_id = json.loads(tools.docker.image_inspect(image, env=env, check=True).stdout)[0]["Id"]
    tools.docker.tag(image, f"{LOCAL_IMAGE_REPOSITORY}:{image_id.replace(':', '-')}", env=env)
    reference = f"{LOCAL_IMAGE_REPOSITORY}@{image_id}"
    load_digest_image_into_kind(reference, config, tools, env=env)
    return reference


def prepare_superset_image(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> str | None:
    """Build `images/superset` and load it into kind where the release-pinned image cannot be used.

    That is a maintainer opt-in (`BUILD_SUPERSET_IMAGE`) or a non-amd64 Docker engine. Returns the content tag to
    deploy instead of the pin, or None. `:local` never changes, so a rebuilt image would leave the pod spec
    identical and Helm would not roll the pods; re-tagging by image ID makes a changed image a changed spec.
    """
    if not config.platform_features.analytics_enabled:
        return None
    if not config.images.builds_superset(tools.docker.server_arch(env=env) or platform.machine()):
        return None
    log.step("Building local Superset platform image...")
    image = build_superset_image(config, tools, env=env)
    image_id = json.loads(tools.docker.image_inspect(image, env=env, check=True).stdout)[0]["Id"]
    tagged = f"{config.images.superset_repository}:local-{image_id.removeprefix('sha256:')[:12]}"
    tools.docker.tag(image, tagged, env=env)
    log.step("Ensuring local Superset platform image is available to kind...")
    load_image_into_kind(tagged, config, tools, env=env)
    return tagged.rsplit(":", 1)[1]


@dataclass(frozen=True)
class SourceImage:
    """A platform image a kind deploy builds from the checkout."""

    label: str
    # What the image copies, hashed in this order into its name: a changed list or order renames it and rolls the pods.
    sources: tuple[str, ...]
    build: Callable[..., str]


# The key names the image in `config.images` (`<key>_repository`) and in Terraform (`<key>_image`).
SOURCE_IMAGES = {
    "platform_api": SourceImage(
        "platform API",
        (
            "images/platform-api/Dockerfile",
            "images/platform-api/requirements.lock",
            "packages/core/openlakeforge_core",
            "packages/lakehouse-services/openlakeforge_services",
            "packages/platform-api/openlakeforge_platform_api",
        ),
        build_platform_api_image,
    ),
    "duckdb_query": SourceImage("DuckDB query", ("images/duckdb-query",), build_duckdb_query_image),
    # The package directory, not its parent, which holds a `.venv` and test caches the image does not copy.
    "query_gateway": SourceImage(
        "query gateway",
        (
            "images/query-gateway",
            "packages/core/openlakeforge_core",
            "packages/query-gateway/openlakeforge_query_gateway",
        ),
        build_query_gateway_image,
    ),
}


def source_image(name: str, config: LocalDeploymentConfig) -> str:
    """The reference a kind deploy gives the image `name` built from source, named after what it is built from.

    Naming it after its sources rather than the built image ID lets `olf infra plan`
    resolve the same reference the apply loads without building anything, and
    a changed source still changes the pod spec, so the pod rolls.
    """
    root = config.paths.distribution_root
    digest = hashlib.sha256(config.images.project_code_python_base_image.encode())
    for source in SOURCE_IMAGES[name].sources:
        for path in [root / source, *sorted((root / source).rglob("*"))]:
            if path.is_file() and "__pycache__" not in path.parts:
                digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return f"{getattr(config.images, f'{name}_repository')}:local-{digest.hexdigest()[:12]}"


def prepare_source_image(
    name: str, config: LocalDeploymentConfig, tools: Toolkit, image: str, *, env: Mapping[str, str]
) -> None:
    """Make the `image` the deploy chose for `name` available to kind.

    The source-named reference is built from the checkout; any other (a catalog pin or `<NAME>_IMAGE`) is loaded as
    it is.
    """
    if image != source_image(name, config):
        from olf.infra.deployment.local import prefetch

        prefetch.load_image_into_nodes(config, tools, image, env=env)
        return
    spec = SOURCE_IMAGES[name]
    log.step(f"Building the {spec.label} image...")
    tools.docker.tag(spec.build(config, tools, env=env), image, env=env)
    log.step(f"Ensuring the {spec.label} image is available to kind...")
    load_image_into_kind(image, config, tools, env=env)
