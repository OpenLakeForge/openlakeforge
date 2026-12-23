"""Local Superset and project-code image build/load.

There is no `kind`-less Docker-node fallback: the local provider already
hard-requires `kind` (kubeconfig export, `kind get nodes` during prefetch).
"""

from __future__ import annotations

import hashlib
import json
import platform
from collections.abc import Mapping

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
    repository, digest = split_digest_reference(image)
    tagged = f"{repository}:{digest.replace(':', '-')}"
    if not is_local_image(image):  # a local image was tagged this way when it was built
        tools.docker.tag(image, tagged, env=env)
    load_image_into_kind(tagged, config, tools, env=env)
    source, target = containerd_name(tagged), containerd_name(f"{repository}@{digest}")
    for node in tools.kind.get_nodes(config.cluster.name, env=env):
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
    if not config.features.analytics_enabled:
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


def platform_api_image(config: LocalDeploymentConfig) -> str:
    """The reference a kind deploy gives a platform API image built from source, named after what it is built from.

    Naming it after its sources rather than the built image ID lets `olf infra plan`
    resolve the same reference the apply loads without building anything, and
    a changed source still changes the pod spec, so the pod rolls.
    """
    root = config.paths.distribution_root
    digest = hashlib.sha256(config.images.project_code_python_base_image.encode())
    sources = [root / "images/platform-api/Dockerfile", root / "images/platform-api/requirements.lock"]
    sources += sorted((root / "packages/platform-api/openlakeforge_platform_api").rglob("*"))
    for path in sources:
        if path.is_file() and "__pycache__" not in path.parts:
            digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return f"{config.images.platform_api_repository}:local-{digest.hexdigest()[:12]}"


def prepare_platform_api_image(
    config: LocalDeploymentConfig, tools: Toolkit, image: str, *, env: Mapping[str, str]
) -> None:
    """Make the platform API `image` that `platform_api_variables` chose available to kind.

    The source-named reference is built from the checkout; any other (the catalog pin or `PLATFORM_API_IMAGE`) is
    loaded as it is.
    """
    reference = platform_api_image(config)
    if image != reference:
        from olf.infra.deployment.local import prefetch

        prefetch.load_image_into_nodes(config, tools, image, env=env)
        return
    log.step("Building the platform API image...")
    built = build_platform_api_image(config, tools, env=env)
    tools.docker.tag(built, reference, env=env)
    log.step("Ensuring the platform API image is available to kind...")
    load_image_into_kind(reference, config, tools, env=env)


def duckdb_query_image(config: LocalDeploymentConfig) -> str:
    """The reference a kind deploy gives the DuckDB query image built from `images/duckdb-query`, named after its
    sources so a plan and the apply after it agree and a changed source rolls the pods."""
    root = config.paths.distribution_root
    digest = hashlib.sha256(config.images.project_code_python_base_image.encode())
    for path in sorted((root / "images/duckdb-query").rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return f"{config.images.duckdb_query_repository}:local-{digest.hexdigest()[:12]}"


def prepare_duckdb_query_image(
    config: LocalDeploymentConfig, tools: Toolkit, image: str, *, env: Mapping[str, str]
) -> None:
    """Make the `image` that `duckdb_query_variables` chose available to kind: build or load it."""
    if image != duckdb_query_image(config):
        from olf.infra.deployment.local import prefetch

        prefetch.load_image_into_nodes(config, tools, image, env=env)
        return
    log.step("Building the DuckDB query image...")
    built = build_duckdb_query_image(config, tools, env=env)
    tools.docker.tag(built, image, env=env)
    log.step("Ensuring the DuckDB query image is available to kind...")
    load_image_into_kind(image, config, tools, env=env)


def query_gateway_image(config: LocalDeploymentConfig) -> str:
    """The reference a kind deploy gives the query gateway image, named after its sources like `duckdb_query_image`.
    The image copies `packages/query-gateway/openlakeforge_query_gateway` and `images/query-gateway`, so only those feed
    the name (not the package's `.venv` or test caches)."""
    root = config.paths.distribution_root
    digest = hashlib.sha256(config.images.project_code_python_base_image.encode())
    for source in ("images/query-gateway", "packages/query-gateway/openlakeforge_query_gateway"):
        for path in sorted((root / source).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                digest.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes())
    return f"{config.images.query_gateway_repository}:local-{digest.hexdigest()[:12]}"


def prepare_query_gateway_image(
    config: LocalDeploymentConfig, tools: Toolkit, image: str, *, env: Mapping[str, str]
) -> None:
    """Make the `image` that `query_gateway_variables` chose available to kind: build or load it."""
    if image != query_gateway_image(config):
        from olf.infra.deployment.local import prefetch

        prefetch.load_image_into_nodes(config, tools, image, env=env)
        return
    log.step("Building the query gateway image...")
    built = build_query_gateway_image(config, tools, env=env)
    tools.docker.tag(built, image, env=env)
    log.step("Ensuring the query gateway image is available to kind...")
    load_image_into_kind(image, config, tools, env=env)
