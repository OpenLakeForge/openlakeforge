from __future__ import annotations

from pathlib import Path

import pytest
from _cloud_support import SCALEWAY_ENV, FakeCloudBackend, FakeObjectStore, scaleway_context
from _tooling_support import RecordingRunner

from olf.common import terraform_state
from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud import state
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.foundation import require_foundation_facts


def _toolkit(runner: RecordingRunner) -> Toolkit:
    from olf.common.tooling.docker import Docker
    from olf.common.tooling.helm import Helm
    from olf.common.tooling.kind import Kind
    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.terraform import Terraform

    tools = ("terraform", "docker", "kind", "kubectl", "helm")
    resolver = PathExecutableResolver(overrides={tool: Path(tool) for tool in tools})
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


def _scaleway(tmp_path: Path) -> CloudDeploymentConfig:
    config = CloudDeploymentConfig.from_environment({}, context=scaleway_context(tmp_path))
    for root in (config.paths.foundation_terraform_dir, config.paths.platform_terraform_dir):
        root.mkdir(parents=True, exist_ok=True)
        (root / "backend.tf").write_text('terraform {\n  backend "s3" {}\n}\n')
    return config


def _seed_bucket(config: CloudDeploymentConfig, store: FakeObjectStore) -> None:
    topology = config.context.topology
    backend = state.deployment_state_backend("scaleway", topology.profile_name, topology.region, SCALEWAY_ENV)
    store.buckets[backend.bucket] = "Enabled"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeObjectStore:
    fake = FakeObjectStore()
    monkeypatch.setattr(state, "s3_client", lambda backend, credentials: fake)
    monkeypatch.setattr(terraform_state, "scaleway_key_principal", lambda environ: "user_id:abc")
    return fake


def test_a_remote_root_is_initialised_from_a_backend_file_and_the_providers_keys(
    tmp_path: Path, store: FakeObjectStore
) -> None:
    config = _scaleway(tmp_path)
    _seed_bucket(config, store)
    runner = RecordingRunner()

    state.init_terraform(config, _toolkit(runner), config.paths.foundation_terraform_dir, env=SCALEWAY_ENV)

    (call,) = runner.calls
    (flag,) = [part for part in call.argv if part.startswith("-backend-config=")]
    assert "-reconfigure" not in call.argv
    backend_file = Path(flag.split("=", 1)[1])
    assert '"openlakeforge/legacy/foundation.tfstate"' in backend_file.read_text()
    assert SCALEWAY_ENV["SCW_SECRET_KEY"] not in backend_file.read_text()
    assert all(SCALEWAY_ENV["SCW_SECRET_KEY"] not in part for part in call.argv)
    env = call.kwargs["env"]
    assert env["AWS_SECRET_ACCESS_KEY"] == SCALEWAY_ENV["SCW_SECRET_KEY"]
    assert env["AWS_ACCESS_KEY_ID"] == f"{SCALEWAY_ENV['SCW_ACCESS_KEY']}@{SCALEWAY_ENV['SCW_DEFAULT_PROJECT_ID']}"


def test_the_platform_root_gets_its_own_state_key(tmp_path: Path, store: FakeObjectStore) -> None:
    config = _scaleway(tmp_path)
    _seed_bucket(config, store)
    runner = RecordingRunner()

    state.init_terraform(config, _toolkit(runner), config.paths.platform_terraform_dir, env=SCALEWAY_ENV)

    flag = next(part for part in runner.calls[0].argv if part.startswith("-backend-config="))
    assert "platform.tfstate" in Path(flag.split("=", 1)[1]).read_text()


def test_the_foundation_creates_a_versioned_owner_only_state_bucket(tmp_path: Path, store: FakeObjectStore) -> None:
    config = _scaleway(tmp_path)

    state.init_terraform(
        config,
        _toolkit(RecordingRunner()),
        config.paths.foundation_terraform_dir,
        env=SCALEWAY_ENV,
        create_bucket=True,
    )

    ((bucket, versioning),) = store.buckets.items()
    assert bucket.startswith("legacy-tfstate-")
    assert versioning == "Enabled"
    assert store.policies == {bucket}


def test_the_platform_never_creates_the_bucket_and_names_the_fix_when_it_is_missing(
    tmp_path: Path, store: FakeObjectStore
) -> None:
    config = _scaleway(tmp_path)
    runner = RecordingRunner()

    with pytest.raises(DeploymentPreconditionError, match="olf infra state init"):
        state.init_terraform(config, _toolkit(runner), config.paths.platform_terraform_dir, env=SCALEWAY_ENV)

    assert store.buckets == {}
    assert runner.calls == []


def test_a_bucket_that_cannot_keep_versions_is_refused_before_terraform_runs(
    tmp_path: Path, store: FakeObjectStore
) -> None:
    store.versioning_sticks = False
    config = _scaleway(tmp_path)
    runner = RecordingRunner()

    with pytest.raises(DeploymentPreconditionError, match="object versions"):
        state.init_terraform(
            config, _toolkit(runner), config.paths.foundation_terraform_dir, env=SCALEWAY_ENV, create_bucket=True
        )

    assert runner.calls == []


def test_a_root_without_a_remote_backend_is_initialised_as_before(tmp_path: Path) -> None:
    config = CloudDeploymentConfig.from_environment({}, context=DeploymentContext.aws(repo_root=tmp_path))
    runner = RecordingRunner()

    state.init_terraform(config, _toolkit(runner), config.paths.foundation_terraform_dir, env={})

    (call,) = runner.calls
    assert not any(part.startswith("-backend-config") for part in call.argv)


def test_a_remote_foundation_is_not_missing_for_want_of_a_local_state_file(tmp_path: Path) -> None:
    remote = _scaleway(tmp_path)
    local = CloudDeploymentConfig.from_environment({}, context=DeploymentContext.aws(repo_root=tmp_path))

    assert state.local_foundation_state_missing(remote) is False
    assert state.local_foundation_state_missing(local) is True


def test_a_remote_foundation_without_its_cluster_in_the_state_is_missing(
    tmp_path: Path, store: FakeObjectStore
) -> None:
    from olf.common.tooling.process import CommandResult

    config = _scaleway(tmp_path)
    _seed_bucket(config, store)
    absent = CommandResult(argv=(), returncode=1, stdout="", stderr="No instance found", duration_seconds=0.0)

    assert state.remote_foundation_missing(
        config, _toolkit(RecordingRunner(absent)), "scaleway_k8s_cluster.this", env=SCALEWAY_ENV
    )
    assert not state.remote_foundation_missing(
        config, _toolkit(RecordingRunner()), "scaleway_k8s_cluster.this", env=SCALEWAY_ENV
    )
    denied = CommandResult(argv=(), returncode=1, stdout="", stderr="AccessDenied", duration_seconds=0.0)
    with pytest.raises(DeploymentPreconditionError, match="AccessDenied"):
        state.remote_foundation_missing(
            config, _toolkit(RecordingRunner(denied)), "scaleway_k8s_cluster.this", env=SCALEWAY_ENV
        )


def test_resolving_the_foundation_initialises_both_roots_without_printing(
    tmp_path: Path, store: FakeObjectStore
) -> None:
    config = _scaleway(tmp_path)
    _seed_bucket(config, store)
    runner = RecordingRunner(CommandResult(("fake",), 0, "fake-cluster\n", "", 0.0))

    require_foundation_facts(config, _toolkit(runner), FakeCloudBackend(scope="scaleway"), env=SCALEWAY_ENV)

    inits = [call for call in runner.calls if "init" in call.argv]
    assert [call.argv[1] for call in inits] == [
        f"-chdir={config.paths.foundation_terraform_dir}",
        f"-chdir={config.paths.platform_terraform_dir}",
    ]
    assert not any(call.kwargs["stream_output"] for call in inits)  # `olf infra project build --json` reaches it
