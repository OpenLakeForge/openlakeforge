"""`olf infra project status` on a running stage.

The command had no coverage at all, which is how it came to call
`release_runs_activation` without an argument that had become required: the
break was a `TypeError` on the ordinary path, invisible because
`olf.infra.commands.project` carries `ignore_errors` in the mypy overrides.

The collaborators that need a cluster, an object store, or a profile on disk
are stubbed. `release_runs_activation` deliberately is not -- it is the call
under test.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from _local_support import _contract, _contract_topology
from typer.testing import CliRunner

from olf.cli import app
from olf.common.deployment.context import DeploymentContext
from olf.common.profile import StageName
from olf.common.tooling.process import ProcessRunner
from olf.infra.commands import project as project_cmd
from olf.infra.project_activation import ProjectActivation

FIXTURES = Path(__file__).parents[1] / "fixtures"
_IMAGE = "ghcr.io/openlakeforge/project-code@sha256:" + "a" * 64
_DIGEST = "sha256:" + "b" * 64
_ACTIVATION_LABEL = "openlakeforge.io/activation-revision"
# The platform release rebinds these onto the user deployment, so the
# activation compares them and treats a difference as drift.
_GLOBALS = {"postgresqlSecretName": "postgresql-dagster-olf-dev-creds"}

runner = CliRunner()


@pytest.fixture
def stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A DEV stage whose pointer and release agree, with the knobs to break either."""
    contract = _contract()
    topology = _contract_topology(contract)
    locations = contract["stages"]["dev"]["orchestration"]["code_locations"]
    context = DeploymentContext.local(
        repo_root=tmp_path,
        distribution_root=Path(__file__).resolve().parents[4],
        topology=topology,
        stage="dev",
        work_root=tmp_path / "work",
    )
    activation = ProjectActivation(
        deployment_profile="acceptance",
        provider="local",
        stage=StageName.DEV,
        project_name="acme",
        project_revision=_DIGEST,
        distribution_version="0.3.0-alpha.1",
        project_code_image=_IMAGE,
        provider_binding_digest=_DIGEST,
        capabilities={"analytics": False, "governance": False},
    ).resolved()

    state = SimpleNamespace(
        contract=contract,
        deployments=None,
        pull_secret=None,
        release_pull_secrets=[],
        buckets=[],
        live_images={entry["name"]: _IMAGE for entry in locations},
        kubectl_ok=True,
    )
    if state.deployments is None:
        state.deployments = [
            {
                "name": entry["name"],
                "image": dict(zip(("repository", "digest"), _IMAGE.split("@"), strict=True)),
                "deploymentLabels": {_ACTIVATION_LABEL: activation.activation_revision},
            }
            for entry in locations
        ]

    class _Helm:
        def status(self, release, **kwargs):
            return SimpleNamespace(ok=True, stdout=json.dumps({"info": {"status": "deployed"}}))

        def get_values(self, release, **kwargs):
            return SimpleNamespace(
                ok=True,
                stdout=json.dumps(
                    {
                        "deployments": state.deployments,
                        "global": _GLOBALS,
                        "imagePullSecrets": [{"name": name} for name in state.release_pull_secrets],
                    }
                ),
            )

    class _Kubectl:
        def get(self, kind, **kwargs):
            items = [
                {
                    "metadata": {"labels": {"deployment": name}},
                    "spec": {"template": {"spec": {"containers": [{"name": "dagster-user-deployments", "image": i}]}}},
                }
                for name, i in state.live_images.items()
            ]
            return SimpleNamespace(ok=state.kubectl_ok, stdout=json.dumps({"items": items}), stderr="")

    provider = SimpleNamespace(
        context=context,
        env={"KUBE_CONTEXT": context.kube_context},
        tools=SimpleNamespace(helm=_Helm(), kubectl=_Kubectl(), resolver=None),
    )

    monkeypatch.setattr(project_cmd, "deployment_context_for_profile", lambda *a, **k: context)
    monkeypatch.setattr(project_cmd, "_profile_provider", lambda *a, **k: provider)
    monkeypatch.setattr(project_cmd, "_artifact_transport", lambda *a, **k: object())
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *a, **k: state.contract)
    monkeypatch.setattr(
        "olf.common.profile.load_deployment_profile",
        lambda *a, **k: SimpleNamespace(
            project=SimpleNamespace(
                repository=None,
                image=SimpleNamespace(repository="ghcr.io/acme/code", pull_secret_name=state.pull_secret),
            ),
            provider=SimpleNamespace(type=SimpleNamespace(value="local")),
        ),
    )

    from olf.infra import artifact_store, project_activation
    from olf.infra.deployment import activation as activation_module
    from olf.infra.deployment import contract_env

    @contextmanager
    def _env(**kwargs):
        yield {
            "OPENLAKEFORGE_KUBE_NAMESPACE": kwargs["namespace"],
            "OPENLAKEFORGE_OPS_BUCKET_NAME": "ops-from-contract",
        }

    monkeypatch.setattr(contract_env, "applied_contract_environment", _env)
    monkeypatch.delenv("OPENLAKEFORGE_OPS_BUCKET_NAME", raising=False)
    monkeypatch.delenv("OPENLAKEFORGE_ARTIFACT_BUCKET_NAME", raising=False)

    @contextmanager
    def _client(_via, bucket, **k):
        state.buckets.append(bucket)
        yield object()

    monkeypatch.setattr(artifact_store, "artifact_storage_client", _client)
    monkeypatch.setattr(artifact_store, "S3RevisionStore", lambda *a, **k: object())
    monkeypatch.setattr(project_activation, "active", lambda *a, **k: activation)
    monkeypatch.setattr(activation_module, "read_platform_globals", lambda *a, **k: _GLOBALS)
    return SimpleNamespace(state=state, activation=activation, locations=locations)


def test_status_opens_the_bucket_the_contract_environment_names(stage) -> None:
    result = runner.invoke(app, ["infra", "project", "status", "-f", "openlakeforge.yaml", "--stage", "dev", "--json"])

    assert result.exit_code == 0, result.output
    assert stage.state.buckets == ["ops-from-contract"]


def test_status_reports_a_stage_whose_release_matches_its_pointer(stage) -> None:
    result = runner.invoke(app, ["infra", "project", "status", "-f", "openlakeforge.yaml", "--stage", "dev", "--json"])

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)["stages"][0]
    assert report["stage"] == "dev"
    assert report["state"] == "active"


def test_status_compares_the_release_with_the_profiles_pull_secret(stage) -> None:
    stage.state.pull_secret, stage.state.release_pull_secrets = "ghcr-pull", ["ghcr-pull"]
    args = ["infra", "project", "status", "-f", "openlakeforge.yaml", "--stage", "dev", "--json"]

    assert json.loads(runner.invoke(app, args).output)["stages"][0]["state"] == "active"

    stage.state.release_pull_secrets = []
    assert json.loads(runner.invoke(app, args).output)["stages"][0]["state"] == "drifted"


def test_status_reports_drift_when_a_contracted_location_is_missing(stage) -> None:
    """The release runs the recorded activation on the locations it still has.

    Reporting that as `active` would hide exactly the drift a redeploy exists
    to repair, so status has to compare against the contracted set rather than
    the release alone."""
    stage.state.contract["stages"]["dev"]["orchestration"]["code_locations"] = [
        *stage.locations,
        {"name": "acme-dagster", "definitions_module": "lakehouse_code.acme"},
    ]

    result = runner.invoke(app, ["infra", "project", "status", "-f", "openlakeforge.yaml", "--stage", "dev", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["stages"][0]["state"] == "drifted"


@pytest.mark.parametrize("edit", ["changed image", "missing Deployment", "failed read"])
def test_status_reports_drift_when_the_running_code_server_is_not_what_the_release_installed(stage, edit: str) -> None:
    name = stage.locations[0]["name"]
    if edit == "changed image":
        stage.state.live_images[name] = "busybox:1.28"
    elif edit == "missing Deployment":
        del stage.state.live_images[name]
    else:
        stage.state.kubectl_ok = False

    result = runner.invoke(app, ["infra", "project", "status", "-f", "openlakeforge.yaml", "--stage", "dev", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["stages"][0]["state"] == "drifted"


def test_status_fails_cleanly_on_an_unreadable_contract(stage, monkeypatch: pytest.MonkeyPatch) -> None:
    from olf.common.provider_contracts import ProviderContractError

    def _unreadable(*_a, **_k):
        raise ProviderContractError("OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE=/gone.json: No such file")

    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", _unreadable)

    result = runner.invoke(app, ["infra", "project", "status", "-f", "openlakeforge.yaml", "--stage", "dev"])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert "/gone.json" in result.output


def test_status_keeps_terraform_output_off_stdout_under_json(stage, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = project_cmd._profile_provider(None)

    def _provider_after_init(*_a, **_k):
        # How olf runs a streamed Terraform command: a child process whose output is teed to the terminal.
        ProcessRunner().run([sys.executable, "-c", "print('Initializing the backend...')"], stream_output=True)
        return provider

    monkeypatch.setattr(project_cmd, "_profile_provider", _provider_after_init)

    result = runner.invoke(app, ["infra", "project", "status", "-f", "openlakeforge.yaml", "--stage", "dev", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["stages"][0]["state"] == "active"
    assert "Initializing the backend..." in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["build", "--project", ".", "--image", _IMAGE],
        ["revision", "inspect", "--revision", _DIGEST],
    ],
    ids=["build", "inspect"],
)
def test_manifest_commands_keep_store_output_off_stdout_under_json(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    from olf.infra import project_revision
    from olf.infra.deployment import revision_build

    manifest = SimpleNamespace(to_json=lambda: "{}", revision=_DIGEST)

    @contextmanager
    def _store(*_a, **_k):
        print("Initializing the backend...")
        yield object()

    def _publish(*_a, open_store, **_k):
        with open_store(Path(".")):
            return manifest

    monkeypatch.setattr(project_cmd, "_build_store_for_project", _store)
    monkeypatch.setattr(revision_build, "publish_project_revision", _publish)
    monkeypatch.setattr(project_revision, "inspect", lambda *_a: manifest)

    result = runner.invoke(app, ["infra", "project", *args, "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {}
