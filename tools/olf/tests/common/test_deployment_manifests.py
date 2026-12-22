from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path

import pytest
import yaml
from conftest import E2E_REPO_ROOT

from olf.common.deployment.context import DeploymentContext
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.deployment.manifests import AGENT_SANDBOX, manifest_path, prepare_manifest
from olf.common.profile import QueryEngine, resolve_topology, validate_deployment_profile
from olf.common.toolchain.errors import ToolchainVerificationError
from olf.infra.deployment.local import platform

_CONTENT = b"kind: Namespace\n"


def _catalog(tmp_path: Path, content: bytes = _CONTENT) -> Path:
    path = tmp_path / "component-catalog.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "components": {
                    "manifests": {
                        AGENT_SANDBOX: {
                            "url": "https://example.invalid/v1/sandbox.yaml",
                            "version": "v1",
                            "sha256": hashlib.sha256(content).hexdigest(),
                        }
                    }
                }
            }
        )
    )
    return path


class _Downloader:
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.urls: list[str] = []

    def fetch(self, url: str, *, destination: Path) -> None:
        self.urls.append(url)
        destination.write_bytes(self.content)


def test_the_manifest_is_downloaded_once_and_left_at_its_content_address(tmp_path: Path) -> None:
    catalog, downloader = _catalog(tmp_path), _Downloader(_CONTENT)

    first = prepare_manifest(catalog, AGENT_SANDBOX, cache_root=tmp_path, downloader=downloader)
    second = prepare_manifest(catalog, AGENT_SANDBOX, cache_root=tmp_path, downloader=downloader)

    assert first == second == manifest_path(catalog, AGENT_SANDBOX, cache_root=tmp_path)
    assert first.read_bytes() == _CONTENT
    assert downloader.urls == ["https://example.invalid/v1/sandbox.yaml"]


def test_a_manifest_that_does_not_match_the_catalog_sha256_is_refused_and_not_kept(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)

    with pytest.raises(ToolchainVerificationError):
        prepare_manifest(catalog, AGENT_SANDBOX, cache_root=tmp_path, downloader=_Downloader(b"kind: Pod\n"))

    assert not manifest_path(catalog, AGENT_SANDBOX, cache_root=tmp_path).exists()


def test_a_manifest_the_catalog_does_not_declare_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="is not declared"):
        manifest_path(_catalog(tmp_path), "other", cache_root=tmp_path)


def _config(tmp_path: Path, engine: QueryEngine) -> LocalDeploymentConfig:
    document = yaml.safe_load((E2E_REPO_ROOT / "openlakeforge.yaml").read_text())
    topology = dataclasses.replace(resolve_topology(validate_deployment_profile(document)), query_engine=engine)
    context = DeploymentContext.local(repo_root=tmp_path, distribution_root=E2E_REPO_ROOT, topology=topology)
    return LocalDeploymentConfig.from_environment({}, context=context)


def test_only_a_duckdb_profile_sends_the_root_the_engine_and_the_manifest(tmp_path: Path) -> None:
    duckdb = platform.platform_apply_variables(_config(tmp_path, QueryEngine.DUCKDB))
    trino = platform.platform_apply_variables(_config(tmp_path, QueryEngine.TRINO))

    assert duckdb["query_engine"] == "duckdb"
    assert duckdb["agent_sandbox_manifest_path"].startswith(str(tmp_path))
    assert "query_engine" not in trino and "agent_sandbox_manifest_path" not in trino
