from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from _tooling_support import RecordedCall, RecordingRunner, _ok, _toolkit

from olf.common import image_build, source_images
from olf.common.deployment.context import DeploymentContext, Profile
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.profile import StageCapabilities, StageName
from olf.common.tooling.process import CommandResult
from olf.infra.deployment.local import images


def _config(tmp_path: Path, *, profile: Profile = Profile.FULL, environ: dict | None = None) -> LocalDeploymentConfig:
    context = DeploymentContext.local(repo_root=tmp_path, profile=profile)
    return LocalDeploymentConfig.from_environment(environ or {}, context=context)


_INSPECT = '[{"Id": "sha256:0123456789abcdef0123"}]'


class _ScriptedRunner(RecordingRunner):
    def __init__(
        self,
        *,
        image_exists: bool = True,
        cluster_exists: bool = True,
        arch: str = "amd64",
        nodes_with_image: tuple[str, ...] = (),
    ) -> None:
        super().__init__()
        self._nodes_with_image = nodes_with_image
        self._arch = arch
        self._image_exists = image_exists
        self._cluster_exists = cluster_exists

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[1:2] == ["version"]:
            return _ok(f"{self._arch}\n")
        if argv[1:3] == ["image", "inspect"]:
            code = 0 if self._image_exists else 1
            return CommandResult(argv=(), returncode=code, stdout=_INSPECT, stderr="", duration_seconds=0.0)
        if argv[1:3] == ["get", "clusters"]:
            stdout = "openlakeforge-local\n" if self._cluster_exists else ""
            return CommandResult(argv=(), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)
        if argv[1:3] == ["get", "nodes"]:
            return _ok("openlakeforge-local-control-plane\nopenlakeforge-local-worker\n")
        if "crictl" in argv and argv[2] not in self._nodes_with_image:
            return CommandResult(argv=(), returncode=1, stdout="", stderr="no such image", duration_seconds=0.0)
        return _ok()


def test_build_superset_image_builds_with_base_arg(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)

    image = image_build.build_superset_image(config, tools, env={})

    assert image == "ghcr.io/openlakeforge/superset:local"
    build_call = next(c for c in runner.calls if c.argv[1] == "build")
    assert "--build-arg" in build_call.argv
    assert f"SUPERSET_BASE_IMAGE={config.images.superset_base_image}" in build_call.argv
    assert build_call.argv[2] == str(config.paths.repo_root / "images/superset")


def test_build_project_code_image_bakes_no_stage_or_revision_binding(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)

    image = image_build.build_project_code_image(config, tools, env={})

    assert image == "ghcr.io/openlakeforge/openlakeforge/project-code:local"
    build_call = next(c for c in runner.calls if c.argv[1] == "build")
    # One image serves every stage: nothing stage- or revision-bound is baked in.
    assert not any("REVISION=" in arg or "STAGE=" in arg for arg in build_call.argv)
    assert build_call.argv[2] == str(config.paths.repo_root)
    assert not any(arg.startswith("COMPUTE_ENGINES=") for arg in build_call.argv)


def test_a_spark_profile_builds_the_image_with_spark(tmp_path: Path) -> None:
    from dataclasses import replace

    from olf.common.profile import ComputeEngine

    trino = DeploymentContext.local(repo_root=tmp_path, profile=Profile.FULL)
    spark = DeploymentContext.local(
        repo_root=tmp_path,
        profile=Profile.FULL,
        topology=replace(trino.topology, compute_engine=ComputeEngine.SPARK),
    )
    runner = RecordingRunner(_ok())

    image_build.build_project_code_image(
        LocalDeploymentConfig.from_environment({}, context=spark), _toolkit(runner), env={}
    )

    build_call = next(c for c in runner.calls if c.argv[1] == "build")
    assert "COMPUTE_ENGINES=spark" in build_call.argv


def test_the_image_command_reads_the_compute_engine_from_the_projects_profile(tmp_path: Path) -> None:
    from olf.common.profile import ComputeEngine

    profile = tmp_path / "openlakeforge.yaml"
    profile.write_text(
        "apiVersion: openlakeforge.io/v1beta1\nkind: DeploymentProfile\nmetadata:\n  name: acme\n"
        "spec:\n  provider:\n    type: local\n  preset: slim\n  stages:\n    dev:\n      enabled: true\n"
        "  compute:\n    engine: spark\n",
        encoding="utf-8",
    )

    settings, _ = image_build.local_image_config("openlakeforge-local", project_root=str(tmp_path))
    assert settings.context.topology.compute_engine is ComputeEngine.SPARK

    profile.unlink()
    settings, _ = image_build.local_image_config("openlakeforge-local", project_root=str(tmp_path))
    assert settings.context.topology.compute_engine is ComputeEngine.TRINO


def test_load_image_into_kind_raises_when_image_missing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tools = _toolkit(_ScriptedRunner(image_exists=False))

    with pytest.raises(DeploymentPreconditionError, match="does not exist"):
        images.load_image_into_kind("ghcr.io/openlakeforge/openlakeforge/project-code:local", config, tools, env={})


def test_load_image_into_kind_raises_when_cluster_missing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    tools = _toolkit(_ScriptedRunner(image_exists=True, cluster_exists=False))

    with pytest.raises(DeploymentPreconditionError, match="does not exist"):
        images.load_image_into_kind("ghcr.io/openlakeforge/openlakeforge/project-code:local", config, tools, env={})


def test_load_image_into_kind_loads_when_present(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _ScriptedRunner(image_exists=True, cluster_exists=True)
    tools = _toolkit(runner)

    images.load_image_into_kind("ghcr.io/openlakeforge/openlakeforge/project-code:local", config, tools, env={})

    assert any(c.argv[:3] == ["kind", "load", "docker-image"] for c in runner.calls)


_DIGEST = "sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("image", "tagged", "containerd_source", "containerd_target"),
    [
        (
            f"ghcr.io/acme/project-code@{_DIGEST}",
            f"ghcr.io/acme/project-code:sha256-{'a' * 64}",
            f"ghcr.io/acme/project-code:sha256-{'a' * 64}",
            f"ghcr.io/acme/project-code@{_DIGEST}",
        ),
        (
            f"acme/project-code:v1@{_DIGEST}",
            f"acme/project-code:sha256-{'a' * 64}",
            f"docker.io/acme/project-code:sha256-{'a' * 64}",
            f"docker.io/acme/project-code@{_DIGEST}",
        ),
        (
            f"project-code@{_DIGEST}",
            f"project-code:sha256-{'a' * 64}",
            f"docker.io/library/project-code:sha256-{'a' * 64}",
            f"docker.io/library/project-code@{_DIGEST}",
        ),
    ],
)
def test_private_digest_image_is_resolvable_on_every_node_without_a_registry(
    tmp_path: Path, image: str, tagged: str, containerd_source: str, containerd_target: str
) -> None:
    """Kubelet must find `repo@sha256:...` locally, or it pulls a private image with no credentials."""
    config = _config(tmp_path)
    runner = _ScriptedRunner()
    tools = _toolkit(runner)

    images.load_digest_image_into_kind(image, config, tools, env={})

    argvs = [c.argv for c in runner.calls]
    assert ["docker", "tag", image, tagged] in argvs
    assert ["kind", "load", "docker-image", tagged, "--name", "openlakeforge-local"] in argvs
    ctr_tag = ["ctr", "--namespace=k8s.io", "images", "tag", "--force", containerd_source, containerd_target]
    tagged_nodes = [argv[2] for argv in argvs if argv[1] == "exec" and argv[3:] == ctr_tag]
    assert tagged_nodes == ["openlakeforge-local-control-plane", "openlakeforge-local-worker"]
    assert not any("pull" in argv for argv in argvs)


@pytest.mark.parametrize(
    ("nodes_with_image", "loads"),
    [
        (("openlakeforge-local-control-plane", "openlakeforge-local-worker"), False),
        (("openlakeforge-local-worker",), True),
    ],
)
def test_a_digest_image_is_loaded_only_while_a_node_lacks_it(
    tmp_path: Path, nodes_with_image: tuple[str, ...], loads: bool
) -> None:
    runner = _ScriptedRunner(nodes_with_image=nodes_with_image)

    images.load_digest_image_into_kind(
        f"ghcr.io/acme/project-code@{_DIGEST}", _config(tmp_path), _toolkit(runner), env={}
    )

    assert any(c.argv[:2] == ["kind", "load"] for c in runner.calls) is loads


def test_prepare_superset_image_skips_when_analytics_disabled(tmp_path: Path) -> None:
    config = _config(tmp_path, profile=Profile.SLIM)
    runner = _ScriptedRunner()
    tools = _toolkit(runner)

    images.prepare_superset_image(config, tools, env={})

    assert runner.calls == []


def test_prepare_superset_image_uses_the_release_pin_on_amd64(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _ScriptedRunner()
    tools = _toolkit(runner)

    assert images.prepare_superset_image(config, tools, env={}) is None

    assert not any(c.argv[1] in ("build", "pull", "tag") for c in runner.calls)


def test_prepare_superset_image_builds_for_analytics_on_a_stage_that_is_not_the_selected_one(tmp_path: Path) -> None:
    """A slim DEV plus a full PROD runs Superset, so the opt-in must reach it."""
    context = DeploymentContext.local(repo_root=tmp_path, profile=Profile.SLIM)
    dev = context.topology.stage(StageName.DEV)
    full = StageCapabilities(analytics=True, governance=False)
    prod = replace(dev, name=StageName.PROD, enabled=True, capabilities=full)
    context = replace(context, topology=replace(context.topology, stages=(dev, prod)))
    config = LocalDeploymentConfig.from_environment({"BUILD_SUPERSET_IMAGE": "true"}, context=context)
    tools = _toolkit(_ScriptedRunner(image_exists=True, cluster_exists=True))

    assert images.prepare_superset_image(config, tools, env={}) == "local-0123456789ab"


def test_prepare_superset_image_builds_and_loads_when_a_maintainer_opts_in(tmp_path: Path) -> None:
    config = _config(tmp_path, environ={"BUILD_SUPERSET_IMAGE": "true"})
    runner = _ScriptedRunner(image_exists=True, cluster_exists=True)
    tools = _toolkit(runner)

    tag = images.prepare_superset_image(config, tools, env={})

    assert tag == "local-0123456789ab"
    argvs = [c.argv for c in runner.calls]
    repo = "ghcr.io/openlakeforge/superset"
    assert any(a[1] == "build" for a in argvs)
    assert ["docker", "tag", f"{repo}:local", f"{repo}:{tag}"] in argvs
    assert ["kind", "load", "docker-image", f"{repo}:{tag}", "--name", "openlakeforge-local"] in argvs


def test_prepare_superset_image_builds_on_an_engine_the_release_does_not_publish_for(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _ScriptedRunner(arch="arm64")

    tag = images.prepare_superset_image(config, _toolkit(runner), env={})

    assert tag == "local-0123456789ab"
    assert any(c.argv[1] == "build" for c in runner.calls)


_PIN = "ghcr.io/o/project-code:1.0.0-alpha.1@sha256:" + "a" * 64


def _published(tmp_path: Path) -> LocalDeploymentConfig:
    from dataclasses import replace

    from olf.common.deployment.local.config import ImageSettings

    return replace(_config(tmp_path), images=ImageSettings.from_environment({}, published=_PIN))


def test_an_explicit_build_never_uses_the_published_digest_as_its_tag(tmp_path: Path) -> None:
    runner = _ScriptedRunner()

    built = image_build.build_project_code_image(_published(tmp_path), _toolkit(runner), env={})

    assert built == "ghcr.io/o/project-code:local"
    argv = next(c.argv for c in runner.calls if c.argv[1] == "build")
    assert argv[argv.index("-t") + 1] == built


def test_build_platform_api_image_builds_from_the_repository_root_on_the_pinned_base(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner(_ok())
    tools = _toolkit(runner)

    image = image_build.build_platform_api_image(config, tools, env={})

    assert image == "ghcr.io/openlakeforge/openlakeforge/platform-api:local"
    build_call = next(c for c in runner.calls if c.argv[1] == "build")
    assert build_call.argv[2] == str(config.paths.repo_root)
    assert str(config.paths.repo_root / "images/platform-api/Dockerfile") in build_call.argv
    assert f"PYTHON_BASE_IMAGE={config.images.project_code_python_base_image}" in build_call.argv


def test_prepare_platform_api_image_loads_the_pin_into_kind_without_building(tmp_path: Path) -> None:
    runner = _ScriptedRunner()

    images.prepare_source_image("platform_api", _config(tmp_path), _toolkit(runner), _PIN, env={})

    assert not any(c.argv[1] == "build" for c in runner.calls)
    assert any("crictl" in c.argv and _PIN in c.argv for c in runner.calls)


def test_prepare_platform_api_image_builds_the_source_named_reference_into_kind(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _ScriptedRunner()
    reference = images.source_image("platform_api", config)

    images.prepare_source_image("platform_api", config, _toolkit(runner), reference, env={})

    repo = "ghcr.io/openlakeforge/openlakeforge/platform-api"
    assert reference.startswith(f"{repo}:local-")
    argvs = [c.argv for c in runner.calls]
    assert ["docker", "tag", f"{repo}:local", reference] in argvs
    assert ["kind", "load", "docker-image", reference, "--name", "openlakeforge-local"] in argvs


def test_the_platform_api_reference_names_its_sources_without_building(tmp_path: Path) -> None:
    config = _config(tmp_path)
    package = tmp_path / "packages/platform-api/openlakeforge_platform_api"
    package.mkdir(parents=True)
    (package / "app.py").write_text("first\n")

    before = images.source_image("platform_api", config)
    assert images.source_image("platform_api", config) == before
    (package / "app.py").write_text("second\n")

    assert images.source_image("platform_api", config) != before


def test_a_built_image_is_loaded_into_kind_under_a_reference_that_names_its_image_id(tmp_path: Path) -> None:
    """No registry holds this image, so kubelet must find it by name on every node and never pull it."""
    config = _config(tmp_path)
    runner = _ScriptedRunner()

    reference = images.load_local_image_into_kind("acme/project-code:local", config, _toolkit(runner), env={})

    image_id = "sha256:0123456789abcdef0123"
    assert reference == f"olf.local/project-code@{image_id}"
    argvs = [c.argv for c in runner.calls]
    tagged = f"olf.local/project-code:sha256-{image_id.removeprefix('sha256:')}"
    assert ["docker", "tag", "acme/project-code:local", tagged] in argvs
    assert ["kind", "load", "docker-image", tagged, "--name", "openlakeforge-local"] in argvs
    ctr_target = f"{reference}"
    assert any(argv[1] == "exec" and argv[-1] == ctr_target for argv in argvs)
    assert not any("pull" in argv or "push" in argv for argv in argvs)


def test_build_query_gateway_image_builds_from_the_repository_root_on_the_pinned_base(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner(_ok())

    image = image_build.build_query_gateway_image(config, _toolkit(runner), env={})

    assert image == "ghcr.io/openlakeforge/openlakeforge/query-gateway:local"
    build_call = next(c for c in runner.calls if c.argv[1] == "build")
    assert build_call.argv[2] == str(config.paths.repo_root)
    assert str(config.paths.repo_root / "images/query-gateway/Dockerfile") in build_call.argv
    assert f"PYTHON_BASE_IMAGE={config.images.project_code_python_base_image}" in build_call.argv


def test_build_duckdb_query_image_builds_its_directory_on_the_pinned_base(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = RecordingRunner(_ok())

    image = image_build.build_duckdb_query_image(config, _toolkit(runner), env={})

    assert image == "ghcr.io/openlakeforge/openlakeforge/duckdb-query:local"
    build_call = next(c for c in runner.calls if c.argv[1] == "build")
    assert build_call.argv[2] == str(config.paths.repo_root / "images/duckdb-query")
    assert f"PYTHON_BASE_IMAGE={config.images.project_code_python_base_image}" in build_call.argv


def test_prepare_duckdb_query_image_builds_the_source_named_reference_into_kind(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _ScriptedRunner()
    reference = images.source_image("duckdb_query", config)

    images.prepare_source_image("duckdb_query", config, _toolkit(runner), reference, env={})

    argvs = [c.argv for c in runner.calls]
    assert ["docker", "tag", "ghcr.io/openlakeforge/openlakeforge/duckdb-query:local", reference] in argvs
    assert ["kind", "load", "docker-image", reference, "--name", "openlakeforge-local"] in argvs


def test_prepare_duckdb_query_image_loads_another_reference_without_building(tmp_path: Path) -> None:
    runner = _ScriptedRunner()

    images.prepare_source_image("duckdb_query", _config(tmp_path), _toolkit(runner), _PIN, env={})

    assert not any(c.argv[1] == "build" for c in runner.calls)


def test_the_duckdb_query_reference_follows_its_sources(tmp_path: Path) -> None:
    config = _config(tmp_path)
    source = tmp_path / "images/duckdb-query/server.py"
    source.parent.mkdir(parents=True)
    source.write_text("first\n")

    before = images.source_image("duckdb_query", config)
    source.write_text("second\n")

    assert images.source_image("duckdb_query", config) != before


def test_prepare_query_gateway_image_builds_the_source_named_reference_into_kind(tmp_path: Path) -> None:
    config = _config(tmp_path)
    runner = _ScriptedRunner()
    reference = images.source_image("query_gateway", config)

    images.prepare_source_image("query_gateway", config, _toolkit(runner), reference, env={})

    argvs = [c.argv for c in runner.calls]
    assert ["docker", "tag", "ghcr.io/openlakeforge/openlakeforge/query-gateway:local", reference] in argvs
    assert ["kind", "load", "docker-image", reference, "--name", "openlakeforge-local"] in argvs


def test_the_query_gateway_reference_follows_the_package_the_image_copies(tmp_path: Path) -> None:
    config = _config(tmp_path)
    source = tmp_path / "packages/query-gateway/openlakeforge_query_gateway/app.py"
    source.parent.mkdir(parents=True)
    source.write_text("first\n")

    before = images.source_image("query_gateway", config)
    source.write_text("second\n")

    after = images.source_image("query_gateway", config)
    assert after != before
    venv = tmp_path / "packages/query-gateway/.venv/lib/site.py"
    venv.parent.mkdir(parents=True)
    venv.write_text("installed\n")
    assert images.source_image("query_gateway", config) == after


@pytest.mark.parametrize(
    ("name", "package"),
    [
        ("platform_api", "core/openlakeforge_core"),
        ("platform_api", "lakehouse-services/openlakeforge_services"),
        ("query_gateway", "core/openlakeforge_core"),
    ],
)
def test_a_reference_follows_the_shared_packages_the_image_copies(tmp_path: Path, name: str, package: str) -> None:
    config = _config(tmp_path)
    source = tmp_path / "packages" / package / "module.py"
    source.parent.mkdir(parents=True)
    source.write_text("first\n")

    before = images.source_image(name, config)
    source.write_text("second\n")

    assert images.source_image(name, config) != before


def test_the_published_and_the_local_platform_api_names_share_one_hash(tmp_path: Path) -> None:
    catalog = tmp_path / "release/component-catalog.yaml"
    catalog.parent.mkdir(parents=True)
    config = _config(tmp_path)
    base = config.images.project_code_python_base_image
    catalog.write_text(f"components:\n  images:\n    project_code_base: {base}\n")
    (tmp_path / "images/platform-api").mkdir(parents=True)
    (tmp_path / "images/platform-api/Dockerfile").write_text("FROM base\n")
    (tmp_path / ".git").mkdir()

    published = source_images.platform_api_source_image(tmp_path)

    assert published is not None
    assert published.rsplit(":src-", 1)[1] == images.source_image("platform_api", config).rsplit(":local-", 1)[1]
