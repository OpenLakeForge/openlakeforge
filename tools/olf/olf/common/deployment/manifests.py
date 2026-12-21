"""Release manifests pinned in the component catalog (`components.manifests`), downloaded and checked like a chart.

Terraform applies the file at a local path, so the bytes it applies are the ones the catalog's SHA-256 names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from olf.common.toolchain.download import Downloader, HttpDownloader, cache_path, fetch_verified

AGENT_SANDBOX = "agent-sandbox"


@dataclass(frozen=True)
class CatalogManifest:
    name: str
    url: str
    sha256: str

    @classmethod
    def load(cls, catalog_path: Path, name: str) -> CatalogManifest:
        try:
            entry = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))["components"]["manifests"][name]
            url, digest = str(entry["url"]), str(entry["sha256"])
        except (KeyError, OSError, TypeError, yaml.YAMLError) as exc:
            raise ValueError(f"manifest {name!r} is not declared in {catalog_path}") from exc
        if not url.startswith("https://") or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"manifest {name!r} in {catalog_path} needs an https URL and a SHA-256")
        return cls(name=name, url=url, sha256=digest)


def manifest_path(catalog_path: Path, name: str, *, cache_root: Path) -> Path:
    """Where `prepare_manifest` leaves the file: content-addressed, so a catalog bump never reuses an old one."""
    return cache_path(cache_root, CatalogManifest.load(catalog_path, name))


def prepare_manifest(catalog_path: Path, name: str, *, cache_root: Path, downloader: Downloader | None = None) -> Path:
    """The catalog's manifest in the download cache, fetched when absent. A file that does not match its SHA-256 is
    deleted and the call fails."""
    manifest = CatalogManifest.load(catalog_path, name)
    return fetch_verified(downloader or HttpDownloader(), manifest, cache_root=cache_root)
