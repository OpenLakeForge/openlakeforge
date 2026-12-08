from __future__ import annotations

import pytest

from olf.infra import artifact_store


def test_filesystem_revision_store_round_trips_content(tmp_path) -> None:
    store = artifact_store.FilesystemRevisionStore(tmp_path)

    assert store.read("some/key.json") is None

    store.write("some/key.json", b"hello", content_type="application/json")

    assert store.read("some/key.json") == b"hello"


def test_publish_immutable_rejects_a_changed_object() -> None:
    store = artifact_store.FilesystemRevisionStore.__new__(artifact_store.FilesystemRevisionStore)
    written: dict[str, bytes] = {}
    store.read = lambda key: written.get(key)  # type: ignore[method-assign]
    store.write = lambda key, content, *, content_type: written.__setitem__(key, content)  # type: ignore[method-assign]

    artifact_store.publish_immutable(store, "k", b"first", content_type="application/json")
    artifact_store.publish_immutable(store, "k", b"first", content_type="application/json")

    with pytest.raises(artifact_store.ArtifactStoreError, match="collision"):
        artifact_store.publish_immutable(store, "k", b"second", content_type="application/json")


def test_read_required_fails_closed_on_missing_key() -> None:
    store = artifact_store.FilesystemRevisionStore.__new__(artifact_store.FilesystemRevisionStore)
    store.read = lambda key: None  # type: ignore[method-assign]

    with pytest.raises(artifact_store.ArtifactStoreError, match="missing"):
        artifact_store.read_required(store, "missing-key")


def test_s3_revision_store_reports_a_body_that_fails_mid_read_as_a_store_error() -> None:
    from botocore.exceptions import ResponseStreamingError

    class _Body:
        def read(self) -> bytes:
            raise ResponseStreamingError(error="connection reset")

    class _Client:
        def get_object(self, **_: object) -> dict[str, object]:
            return {"Body": _Body()}

    store = artifact_store.S3RevisionStore(_Client(), "bucket")

    with pytest.raises(artifact_store.ArtifactStoreError, match="s3://bucket/some/key.json"):
        store.read("some/key.json")


def test_a_customer_s3_store_is_reached_directly_with_the_operators_key() -> None:
    from types import SimpleNamespace

    from olf.common.deployment.errors import DeploymentPreconditionError
    from olf.infra.deployment.revision_build import artifact_transport

    external = SimpleNamespace(
        context=SimpleNamespace(topology=SimpleNamespace(storage_endpoint="http://s3.test:9000"))
    )
    in_cluster = SimpleNamespace(context=SimpleNamespace(topology=SimpleNamespace(storage_endpoint=None)))
    assert artifact_transport(external) == "direct"
    assert artifact_transport(in_cluster) == "port-forward"

    environ = {
        "OPENLAKEFORGE_STORAGE_PROVIDER": "onprem",
        "OPENLAKEFORGE_STORAGE_REGION": "us-east-1",
        "AWS_ENDPOINT_URL_S3": "http://s3.test:9000",
    }
    with pytest.raises(DeploymentPreconditionError, match="ONPREM_S3_ACCESS_KEY_ID"):
        with artifact_store.artifact_storage_client("direct", "bucket", environ=environ):
            pass

    keys = {"ONPREM_S3_ACCESS_KEY_ID": "AKIAtest", "ONPREM_S3_SECRET_ACCESS_KEY": "secret"}
    with artifact_store.artifact_storage_client("direct", "bucket", environ=environ | keys) as client:
        assert client.meta.endpoint_url == "http://s3.test:9000"
        assert client.meta.config.s3["addressing_style"] == "path"
        assert client.meta.config.response_checksum_validation == "when_required"


@pytest.mark.parametrize("provider", ["scaleway", "ovhcloud"])
def test_a_scaleway_or_ovhcloud_store_is_reached_with_required_checksums_only(provider: str) -> None:
    environ = {
        "OPENLAKEFORGE_STORAGE_PROVIDER": provider,
        "OPENLAKEFORGE_STORAGE_REGION": "gra",
        "AWS_ENDPOINT_URL_S3": "https://s3.test",
        "SCW_ACCESS_KEY": "k",
        "SCW_SECRET_KEY": "s",
        "OVH_S3_ACCESS_KEY": "k",
        "OVH_S3_SECRET_KEY": "s",
    }

    with artifact_store.artifact_storage_client("direct", "bucket", environ=environ) as client:
        assert client.meta.config.request_checksum_calculation == "when_required"
        assert client.meta.config.response_checksum_validation == "when_required"


def _cloud_environ(provider: str) -> dict[str, str]:
    return {
        "OPENLAKEFORGE_STORAGE_PROVIDER": provider,
        "OPENLAKEFORGE_STORAGE_REGION": "gra",
        "AWS_ENDPOINT_URL_S3": "https://s3.test",
        "OPENLAKEFORGE_OPS_STORAGE_CREDENTIALS_SECRET_NAME": "ovhcloud-platform-s3-creds",
        "OPENLAKEFORGE_SHARED_NAMESPACE": "olf-shared",
        "OVH_S3_ACCESS_KEY": "operator-key",
        "OVH_S3_SECRET_KEY": "operator-secret",
        "SCW_ACCESS_KEY": "operator-key",
        "SCW_SECRET_KEY": "operator-secret",
    }


def _record_session_keys(monkeypatch) -> dict[str, str]:
    """Captures the keys artifact_store hands boto3.Session, so tests observe them through a public seam."""
    import boto3

    captured: dict[str, str] = {}
    real_session = boto3.Session

    def recording_session(**kwargs):
        captured.update(kwargs)
        return real_session(**kwargs)

    monkeypatch.setattr(boto3, "Session", recording_session)
    return captured


def test_ovhcloud_direct_client_uses_the_platform_identitys_cluster_key(monkeypatch) -> None:
    from olf.infra import k8s

    reads: list[tuple[str, str, str]] = []

    def fake_secret_value(name, key, namespace, **_):
        reads.append((name, key, namespace))
        return "platform-" + key

    monkeypatch.setattr(k8s, "secret_value", fake_secret_value)
    captured = _record_session_keys(monkeypatch)
    with artifact_store.artifact_storage_client("direct", "bucket", environ=_cloud_environ("ovhcloud")):
        pass
    assert captured["aws_access_key_id"] == "platform-AWS_ACCESS_KEY_ID"
    assert captured["aws_secret_access_key"] == "platform-AWS_SECRET_ACCESS_KEY"
    assert {r[:2] for r in reads} == {
        ("ovhcloud-platform-s3-creds", "AWS_ACCESS_KEY_ID"),
        ("ovhcloud-platform-s3-creds", "AWS_SECRET_ACCESS_KEY"),
    }


def test_ovhcloud_direct_client_names_the_secret_it_cannot_read(monkeypatch) -> None:
    from olf.infra import k8s

    def unreadable(*_args, **_kwargs):
        raise RuntimeError("not found")

    monkeypatch.setattr(k8s, "secret_value", unreadable)
    with pytest.raises(
        artifact_store.ArtifactStoreError, match="ovhcloud-platform-s3-creds.*olf-shared.*--phase platform"
    ):
        with artifact_store.artifact_storage_client("direct", "bucket", environ=_cloud_environ("ovhcloud")):
            pass


def test_scaleway_direct_client_still_uses_the_operators_key(monkeypatch) -> None:
    from olf.infra import k8s

    monkeypatch.setattr(k8s, "secret_value", lambda *a, **k: pytest.fail("scaleway must not read the cluster"))
    captured = _record_session_keys(monkeypatch)
    with artifact_store.artifact_storage_client("direct", "bucket", environ=_cloud_environ("scaleway")):
        pass
    assert captured["aws_access_key_id"] == "operator-key"
    assert captured["aws_secret_access_key"] == "operator-secret"


def test_filesystem_revision_store_reports_an_unreadable_key_as_a_store_error(tmp_path, monkeypatch) -> None:
    (tmp_path / "some").mkdir()
    (tmp_path / "some" / "key.json").write_bytes(b"{}")
    store = artifact_store.FilesystemRevisionStore(tmp_path)

    def _fail(_: object) -> bytes:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(artifact_store.Path, "read_bytes", _fail)

    with pytest.raises(artifact_store.ArtifactStoreError, match="some/key.json"):
        store.read("some/key.json")
