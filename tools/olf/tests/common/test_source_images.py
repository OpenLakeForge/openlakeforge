from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from olf.common import source_images
from olf.common.deployment.errors import DeploymentPreconditionError

_IMAGE = source_images.PLATFORM_API_SOURCE_PREFIX + "0123456789ab"


def _hash(root: Path, base_image: str = "python:3") -> str:
    return source_images.source_hash(root, ["Dockerfile", "package"], base_image)


def _tree(root: Path, newline: bytes) -> Path:
    (root / "package").mkdir(parents=True)
    (root / "Dockerfile").write_bytes(b"FROM base" + newline)
    (root / "package/app.py").write_bytes(b"first" + newline + b"second" + newline)
    return root


def test_the_hash_is_the_same_whatever_a_machine_adds_to_the_tree(tmp_path: Path) -> None:
    expected = _hash(_tree(tmp_path / "ci", b"\n"))
    checkout = _tree(tmp_path / "windows", b"\r\n")
    for extra in ("package/__pycache__/app.pyc", "package/.DS_Store", "package/.pytest_cache/nodeids"):
        (checkout / extra).parent.mkdir(exist_ok=True)
        (checkout / extra).write_bytes(b"local")

    assert _hash(checkout) == expected


def test_the_hash_follows_the_files_and_the_base_image(tmp_path: Path) -> None:
    root = _tree(tmp_path, b"\n")
    before = _hash(root)
    assert _hash(root, "python:4") != before

    (root / "package/new.py").write_text("")

    assert _hash(root) != before


def _registry(monkeypatch: pytest.MonkeyPatch, answer: int | Exception) -> list[str]:
    """GHCR as an anonymous client sees it: a token challenge, then `answer` for the manifest."""
    asked: list[str] = []

    def head(_session, url, *, headers, timeout):
        asked.append(url)
        if isinstance(answer, Exception):
            raise answer
        if "Authorization" not in headers:
            challenge = 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'
            return SimpleNamespace(status_code=401, headers={"WWW-Authenticate": challenge})
        return SimpleNamespace(status_code=answer, headers={})

    def get(_session, url, **_):
        return SimpleNamespace(ok=True, status_code=200, json=lambda: {"token": "anonymous"})

    monkeypatch.setattr(requests.Session, "head", head)
    monkeypatch.setattr(requests.Session, "get", get)
    return asked


def test_a_published_image_passes_in_silence(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    asked = _registry(monkeypatch, 200)

    source_images.require_published(_IMAGE)

    assert asked[0] == "https://ghcr.io/v2/openlakeforge/openlakeforge/platform-api/manifests/src-0123456789ab"
    assert capsys.readouterr().err == ""


def test_a_missing_image_stops_the_apply_and_names_the_ways_out(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry(monkeypatch, 404)

    with pytest.raises(DeploymentPreconditionError) as error:
        source_images.require_published(_IMAGE)

    for text in (_IMAGE, "few minutes after a merge", "PLATFORM_API_IMAGE", "BUILD_PLATFORM_API_IMAGE"):
        assert text in str(error.value)


@pytest.mark.parametrize("answer", [503, requests.ConnectionError("no network")])
def test_a_registry_that_cannot_answer_only_warns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, answer: int | Exception
) -> None:
    _registry(monkeypatch, answer)

    source_images.require_published(_IMAGE)

    assert "could not check" in capsys.readouterr().err


def test_only_a_source_named_image_is_asked_about(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _registry(monkeypatch, 404)

    source_images.require_published("ghcr.io/openlakeforge/openlakeforge/platform-api:1.0.0@sha256:" + "a" * 64)
    source_images.require_published(None)

    assert asked == []
