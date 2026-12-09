from __future__ import annotations

import base64
import gzip
import json
from pathlib import Path

import pytest
from _cloud_support import OVHCLOUD_ENV, SCALEWAY_ENV, FakeObjectStore
from _tooling_support import RecordingRunner
from typer.testing import CliRunner

from olf.common import terraform_state
from olf.common.tooling.docker import Docker
from olf.common.tooling.helm import Helm
from olf.common.tooling.kind import Kind
from olf.common.tooling.kubectl import Kubectl
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.terraform import Terraform
from olf.common.tooling.toolkit import Toolkit
from olf.infra.commands import state as state_command

_PROFILE = """\
apiVersion: openlakeforge.io/v1beta1
kind: DeploymentProfile
metadata:
  name: acme-data
spec:
  provider:
    type: {provider}
{region}  preset: slim
  stages:
    dev:
      enabled: true
"""


def _project(tmp_path: Path, provider: str) -> Path:
    region = "    region: fr-par\n" if provider == "scaleway" else ""
    (tmp_path / "openlakeforge.yaml").write_text(_PROFILE.format(provider=provider, region=region))
    return tmp_path


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeObjectStore:
    fake = FakeObjectStore()
    monkeypatch.setattr(terraform_state, "s3_client", lambda backend, credentials: fake)
    monkeypatch.setattr("olf.infra.deployment.cloud.state.s3_client", lambda backend, credentials: fake)
    monkeypatch.setattr(terraform_state, "scaleway_key_principal", lambda environ: "user_id:abc")
    for name, value in SCALEWAY_ENV.items():
        monkeypatch.setenv(name, value)
    return fake


@pytest.mark.parametrize("command", ["init", "status"])
def test_a_local_profile_says_its_state_is_local_and_succeeds(tmp_path: Path, command: str) -> None:
    result = CliRunner().invoke(state_command.app, [command, "--project-root", str(_project(tmp_path, "local"))])

    assert result.exit_code == 0
    assert "keeps its Terraform state locally" in result.output


def test_status_reports_a_missing_bucket_without_creating_it(tmp_path: Path, store: FakeObjectStore) -> None:
    result = CliRunner().invoke(state_command.app, ["status", "--project-root", str(_project(tmp_path, "scaleway"))])

    report = json.loads(result.output)
    assert (result.exit_code, report["bucket_exists"], report["provider"]) == (0, False, "scaleway")
    assert store.buckets == {}
    assert SCALEWAY_ENV["SCW_SECRET_KEY"] not in result.output


def test_init_creates_the_bucket_with_versioning_and_an_owner_policy(tmp_path: Path, store: FakeObjectStore) -> None:
    result = CliRunner().invoke(state_command.app, ["init", "--project-root", str(_project(tmp_path, "scaleway"))])

    report = json.loads(result.output)
    assert result.exit_code == 0
    assert (report["bucket_exists"], report["versioning"], report["policy"]) == (True, "Enabled", True)


def test_a_missing_credential_variable_is_reported_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SCALEWAY_ENV:
        monkeypatch.delenv(name, raising=False)

    result = CliRunner().invoke(state_command.app, ["status", "--project-root", str(_project(tmp_path, "scaleway"))])

    assert result.exit_code == 1
    assert "SCW_DEFAULT_PROJECT_ID" in result.output


def test_ovhcloud_state_status_needs_its_keys_and_hides_them(
    tmp_path: Path, store: FakeObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in OVHCLOUD_ENV.items():
        monkeypatch.setenv(name, value)
    (tmp_path / "openlakeforge.yaml").write_text(_PROFILE.format(provider="ovhcloud", region="    region: GRA11\n"))

    result = CliRunner().invoke(state_command.app, ["status", "--project-root", str(tmp_path)])

    report = json.loads(result.output)
    assert (result.exit_code, report["provider"], report["bucket_exists"]) == (0, "ovhcloud", False)
    assert OVHCLOUD_ENV["OVH_S3_SECRET_KEY"] not in result.output


_ONPREM = """\
apiVersion: openlakeforge.io/v1beta1
kind: DeploymentProfile
metadata:
  name: acme-data
spec:
  provider:
    type: onprem
    cluster:
      context: k3d-acme
  preset: slim
{state}  stages:
    dev:
      enabled: true
"""
_KUBERNETES_STATE = "  state:\n    backend: kubernetes\n    namespace: acme-state\n"
_STATE_BODY = {"version": 4, "serial": 7, "lineage": "abc-123", "outputs": {"db": {"value": "hunter2-state-secret"}}}


class _Cluster(RecordingRunner):
    """A cluster that answers the kubectl reads and `auth can-i` questions the state commands ask."""

    def __init__(self, *, namespace: bool = True, secret: bool = True, holder: str = "", denied: tuple[str, ...] = ()):
        super().__init__()
        self.namespace, self.secret, self.holder, self.denied = namespace, secret, holder, denied

    def run(self, command, **kwargs):  # type: ignore[override]
        super().run(command, **kwargs)
        argv = [str(part) for part in (command.argv if hasattr(command, "argv") else command)]
        found, out = True, ""
        if "auth" in argv:
            out = "no" if " ".join(argv[argv.index("can-i") + 1 : -2]) in self.denied else "yes"
        elif "namespace" in argv:
            found = self.namespace
        elif "secret" in argv:
            found = self.secret
            out = base64.b64encode(gzip.compress(json.dumps(_STATE_BODY).encode())).decode()
        else:
            out = self.holder
        return CommandResult(
            argv=tuple(argv),
            returncode=0 if found else 1,
            stdout=out,
            stderr="" if found else 'Error from server (NotFound): "x" not found',
            duration_seconds=0.0,
        )


def _toolkit(runner: RecordingRunner) -> Toolkit:
    resolver = PathExecutableResolver(overrides={"kubectl": Path("kubectl")})
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


def _onprem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cluster: _Cluster, *, state: str = _KUBERNETES_STATE):
    (tmp_path / "openlakeforge.yaml").write_text(_ONPREM.format(state=state))
    monkeypatch.setattr(Toolkit, "default", classmethod(lambda cls, **kw: _toolkit(cluster)))
    return ["--project-root", str(tmp_path)]


def test_onprem_status_reports_the_secret_serial_and_a_held_lease_but_no_state_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _onprem(tmp_path, monkeypatch, _Cluster(holder="lock-7"))

    result = CliRunner().invoke(state_command.app, ["status", *args])

    report = json.loads(result.output)
    assert result.exit_code == 0
    assert (report["namespace"], report["context"], report["secret"]) == (
        "acme-state",
        "k3d-acme",
        "tfstate-default-acme-data-platform",
    )
    assert (report["serial"], report["lineage"], report["lease_held"], report["lease_holder"]) == (
        7,
        "abc-123",
        True,
        "lock-7",
    )
    assert report["lease"] == "lock-tfstate-default-acme-data-platform"
    assert "hunter2-state-secret" not in result.output


def test_onprem_status_without_a_state_secret_or_a_lock_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _onprem(tmp_path, monkeypatch, _Cluster(secret=False))

    report = json.loads(CliRunner().invoke(state_command.app, ["status", *args]).output)

    assert (report["namespace_exists"], report["secret_exists"], report["serial"], report["lease_held"]) == (
        True,
        False,
        None,
        False,
    )


def test_onprem_init_names_a_missing_verb_and_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cluster = _Cluster(denied=("create leases.coordination.k8s.io",))
    args = _onprem(tmp_path, monkeypatch, cluster)

    result = CliRunner().invoke(state_command.app, ["init", *args])

    assert result.exit_code == 1
    assert "create leases.coordination.k8s.io" in result.output
    assert {call.argv[3] for call in cluster.calls} <= {"get", "auth"}


def test_onprem_init_names_the_missing_namespace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args = _onprem(tmp_path, monkeypatch, _Cluster(namespace=False))

    result = CliRunner().invoke(state_command.app, ["init", *args])

    assert result.exit_code == 1
    assert "acme-state" in result.output


def test_onprem_with_local_state_keeps_the_no_remote_state_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = _onprem(tmp_path, monkeypatch, _Cluster(), state="")

    result = CliRunner().invoke(state_command.app, ["status", *args])

    assert result.exit_code == 0
    assert "keeps its Terraform state locally" in result.output


_S3_STATE = "  state:\n    backend: s3\n    endpoint: https://s3.infra.example:9000\n    bucket: terraform-state\n"
_PROBE = "openlakeforge/acme-data/.olf-lock-probe"


class _ProbeStore:
    """A customer's bucket as `state init` sees it; `honours` says whether `If-None-Match: *` is enforced."""

    def __init__(self, *, honours: bool = True, exists: bool = True, versioning: str | None = "Enabled") -> None:
        self.honours, self.exists, self.versioning = honours, exists, versioning
        self.objects: set[str] = set()
        self.written: list[str] = []
        self.deleted: list[str] = []

    def head_bucket(self, Bucket: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        if not self.exists:
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")
        return {}

    def get_bucket_versioning(self, Bucket: str) -> dict:  # noqa: N803
        return {"Status": self.versioning} if self.versioning else {}

    def head_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    def put_object(self, Bucket: str, Key: str, Body: bytes, IfNoneMatch: str) -> dict:  # noqa: N803
        from botocore.exceptions import ClientError

        assert IfNoneMatch == "*"
        self.written.append(Key)
        if self.honours and Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects.add(Key)
        return {}

    def delete_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803
        self.deleted.append(Key)
        self.objects.discard(Key)
        return {}


def _s3_init(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: _ProbeStore):
    from olf.infra.deployment.local import platform

    (tmp_path / "openlakeforge.yaml").write_text(_ONPREM.format(state=_S3_STATE))
    monkeypatch.setattr(platform, "s3_client", lambda backend, credentials: fake)
    monkeypatch.setattr(terraform_state, "s3_client", lambda backend, credentials: fake)
    monkeypatch.setenv("OLF_STATE_ACCESS_KEY_ID", "state-id")
    monkeypatch.setenv("OLF_STATE_SECRET_ACCESS_KEY", "state-secret")
    return CliRunner().invoke(state_command.app, ["init", "--project-root", str(tmp_path)])


def test_s3_init_reports_a_store_that_honours_conditional_writes_and_removes_the_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _ProbeStore()

    result = _s3_init(tmp_path, monkeypatch, fake)

    assert result.exit_code == 0
    assert json.loads(result.output) == {
        "backend": "s3",
        "endpoint": "https://s3.infra.example:9000",
        "bucket": "terraform-state",
        "key": "openlakeforge/acme-data/platform.tfstate",
        "versioning": "Enabled",
        "conditional_writes": True,
    }
    assert (fake.written, fake.deleted, fake.objects) == ([_PROBE, _PROBE], [_PROBE], set())
    assert "state-secret" not in result.output


def test_s3_init_fails_a_store_that_ignores_if_none_match_and_still_removes_the_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _ProbeStore(honours=False)

    result = _s3_init(tmp_path, monkeypatch, fake)

    assert result.exit_code == 1
    assert '"conditional_writes": false' in result.output
    assert "would not stop two operators" in result.output
    assert (fake.written, fake.deleted, fake.objects) == ([_PROBE, _PROBE], [_PROBE], set())


@pytest.mark.parametrize(
    ("bucket", "message"),
    [({"exists": False}, "does not exist"), ({"versioning": None}, "does not have versioning enabled")],
)
def test_s3_init_checks_the_bucket_and_versioning_before_writing_anything(
    bucket: dict, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _ProbeStore(**bucket)

    result = _s3_init(tmp_path, monkeypatch, fake)

    assert result.exit_code == 1
    assert message in result.output
    assert fake.written == []
