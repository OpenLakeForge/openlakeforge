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


def test_filesystem_revision_store_reports_an_unreadable_key_as_a_store_error(tmp_path, monkeypatch) -> None:
    (tmp_path / "some").mkdir()
    (tmp_path / "some" / "key.json").write_bytes(b"{}")
    store = artifact_store.FilesystemRevisionStore(tmp_path)

    def _fail(_: object) -> bytes:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(artifact_store.Path, "read_bytes", _fail)

    with pytest.raises(artifact_store.ArtifactStoreError, match="some/key.json"):
        store.read("some/key.json")
