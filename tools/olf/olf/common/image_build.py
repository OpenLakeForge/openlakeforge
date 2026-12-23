"""Local runtime image builds, which need Docker but no cluster or cloud credentials."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import replace

from olf.common import config, host_images, log
from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.deployment.project_code import project_code_build_args, project_code_build_context
from olf.common.deployment.project_dependencies import check_project_requirements
from olf.common.profile import load_deployment_profile
from olf.common.tooling.toolkit import Toolkit


def build_superset_image(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> str:
    images = config.images
    log.step(f"Pulling Superset base image: {images.superset_base_image}")
    tools.docker.pull(images.superset_base_image, env=env, retry_policy=images.pull_retry)

    log.step(f"Building Superset image: {images.superset_image}")
    tools.docker.build(
        config.paths.distribution_root / "images/superset",
        tag=images.superset_image,
        file=config.paths.distribution_root / "images/superset/Dockerfile",
        build_args={"SUPERSET_BASE_IMAGE": images.superset_base_image},
        env=env,
        retry_policy=images.build_retry,
    )
    host_images.record(config, images.superset_image)
    return images.superset_image


def build_platform_api_image(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> str:
    images = config.images
    log.step(f"Pulling platform API Python base image: {images.project_code_python_base_image}")
    tools.docker.pull(images.project_code_python_base_image, env=env, retry_policy=images.pull_retry)

    log.step(f"Building platform API image: {images.platform_api_build_image}")
    # The repository root is the context: the image copies packages/platform-api.
    tools.docker.build(
        config.paths.distribution_root,
        tag=images.platform_api_build_image,
        file=config.paths.distribution_root / "images/platform-api/Dockerfile",
        build_args={"PYTHON_BASE_IMAGE": images.project_code_python_base_image},
        env=env,
        retry_policy=images.build_retry,
    )
    host_images.record(config, images.platform_api_build_image)
    return images.platform_api_build_image


def build_duckdb_query_image(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> str:
    images = config.images
    log.step(f"Pulling DuckDB query Python base image: {images.project_code_python_base_image}")
    tools.docker.pull(images.project_code_python_base_image, env=env, retry_policy=images.pull_retry)

    log.step(f"Building DuckDB query image: {images.duckdb_query_build_image}")
    tools.docker.build(
        config.paths.distribution_root / "images/duckdb-query",
        tag=images.duckdb_query_build_image,
        file=config.paths.distribution_root / "images/duckdb-query/Dockerfile",
        build_args={"PYTHON_BASE_IMAGE": images.project_code_python_base_image},
        env=env,
        retry_policy=images.build_retry,
    )
    host_images.record(config, images.duckdb_query_build_image)
    return images.duckdb_query_build_image


def build_query_gateway_image(config: LocalDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> str:
    images = config.images
    log.step(f"Pulling query gateway Python base image: {images.project_code_python_base_image}")
    tools.docker.pull(images.project_code_python_base_image, env=env, retry_policy=images.pull_retry)

    log.step(f"Building query gateway image: {images.query_gateway_build_image}")
    # The repository root is the context: the image copies packages/query-gateway.
    tools.docker.build(
        config.paths.distribution_root,
        tag=images.query_gateway_build_image,
        file=config.paths.distribution_root / "images/query-gateway/Dockerfile",
        build_args={"PYTHON_BASE_IMAGE": images.project_code_python_base_image},
        env=env,
        retry_policy=images.build_retry,
    )
    host_images.record(config, images.query_gateway_build_image)
    return images.query_gateway_build_image


def build_project_code_image(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    *,
    env: Mapping[str, str],
) -> str:
    images = config.images
    log.step(f"Pulling project-code Python base image: {images.project_code_python_base_image}")
    tools.docker.pull(images.project_code_python_base_image, env=env, retry_policy=images.pull_retry)

    requirements = config.paths.project.code_root / "requirements.txt"
    if requirements.is_file():
        check_project_requirements(
            requirements, config.paths.distribution_root / "images/project-code/requirements.lock", tools=tools
        )

    log.step(f"Building project-code image: {images.project_code_build_image}")
    with project_code_build_context(config.paths) as build_context:
        tools.docker.build(
            build_context,
            tag=images.project_code_build_image,
            file=build_context / "images/project-code/Dockerfile",
            build_args=project_code_build_args(config.context, images.project_code_python_base_image),
            env=env,
            retry_policy=images.build_retry,
        )
    host_images.record(config, images.project_code_build_image)
    return images.project_code_build_image


def local_image_config(
    cluster_name: str, *, project_root: str = "", environ: Mapping[str, str] | None = None
) -> tuple[LocalDeploymentConfig, Toolkit]:
    from olf.common.distribution import runtime_layout

    layout_env = dict(os.environ if environ is None else environ)
    if project_root:
        layout_env["OPENLAKEFORGE_PROJECT_ROOT"] = project_root
    layout = runtime_layout(layout_env)
    context = DeploymentContext.for_provider(
        "local",
        repo_root=layout.project.root,
        distribution_root=layout.project.distribution_root,
        state_root=None if layout.is_source else layout.state_root,
        work_root=None if layout.is_source else layout.work_root,
        cache_root=None if layout.is_source else layout.cache_root,
        namespace=config.namespace(),
        cluster_name=cluster_name,
        profile=Profile.FULL,
    )
    profile_path = layout.project.root / "openlakeforge.yaml"
    if profile_path.is_file():
        # The project's compute engine decides what the image installs (COMPUTE_ENGINES); the rest stays local.
        engine = load_deployment_profile(
            profile_path, distribution_root=layout.project.distribution_root
        ).compute_engine
        context = replace(context, topology=replace(context.topology, compute_engine=engine))
    resolved_environ = os.environ if environ is None else environ
    return LocalDeploymentConfig.from_environment(resolved_environ, context=context), Toolkit.default()
