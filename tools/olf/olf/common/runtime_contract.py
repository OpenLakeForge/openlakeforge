"""The runtime contract between the platform and the project-code image.

A ProjectRevision is built once and promoted unchanged (ADR 0012), so it must
survive a platform patch release. What it depends on is not the distribution
version but this contract: the environment the platform hands the code server
and the path it mounts. `release/component-catalog.yaml` carries an integer
contract version, the versions this distribution still accepts, and a
fingerprint of the surface below. `olf release check` fails when the surface
changes and the fingerprint does not, so a change here cannot ship without a
deliberate version decision.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# Set for libraries that are not ours: without AWS_ENDPOINT_URL_S3 a local or Azure stage reaches public S3.
# Credential values (AWS keys, OPENLINEAGE_API_KEY) stay out: they arrive by Secret reference.
RUNTIME_ALIASES = (
    "AWS_ALLOW_HTTP",
    "AWS_DEFAULT_REGION",
    "AWS_ENDPOINT_URL_S3",
    "AWS_REGION",
    "AWS_REQUEST_CHECKSUM_CALCULATION",
    "AWS_RESPONSE_CHECKSUM_VALIDATION",
    "AWS_S3_FORCE_PATH_STYLE",
    "OPENLINEAGE_ENDPOINT",
    "OPENLINEAGE_NAMESPACE",
    "OPENLINEAGE_URL",
)
# The only contract values the project-code runtime reads; forwarding all OPENLAKEFORGE_* would ship
# workstation paths and deployer Secret names. *_SECRET_NAME and *_KEY are names, never credential values.
# tests/infra/test_deployment_activation.py fails on a name the runtime reads that is missing here.
RUNTIME_ENV = (
    "OPENLAKEFORGE_ARTIFACT_BASE_URI",
    "OPENLAKEFORGE_CATALOG_FLOE_CLIENT_ID_KEY",
    "OPENLAKEFORGE_CATALOG_FLOE_CLIENT_SECRET_KEY",
    "OPENLAKEFORGE_CATALOG_FLOE_CREDENTIALS_SECRET_NAME",
    "OPENLAKEFORGE_CATALOG_GLUE_REGION",
    "OPENLAKEFORGE_CATALOG_GLUE_WAREHOUSE_PREFIX",
    "OPENLAKEFORGE_CATALOG_IMPLEMENTATION",
    "OPENLAKEFORGE_CATALOG_NAME",
    "OPENLAKEFORGE_CATALOG_OAUTH_SCOPE",
    "OPENLAKEFORGE_CATALOG_PROVIDER",
    "OPENLAKEFORGE_CATALOG_REST_URI",
    "OPENLAKEFORGE_CATALOG_SCHEMA_PREFIX",
    "OPENLAKEFORGE_CATALOG_TOKEN_URI",
    "OPENLAKEFORGE_CATALOG_TYPE",
    "OPENLAKEFORGE_CATALOG_WAREHOUSE",
    "OPENLAKEFORGE_CATALOG_WAREHOUSE_PREFIX",
    "OPENLAKEFORGE_DBT_TRINO_USER",
    "OPENLAKEFORGE_GOVERNANCE_ENABLED",
    "OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_JWT_KEY",
    "OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_SECRET_NAME",
    "OPENLAKEFORGE_QUERY_TRINO_HOST",
    "OPENLAKEFORGE_QUERY_TRINO_PORT",
    "OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI",
    "OPENLAKEFORGE_STORAGE_ACCESS_KEY_ID_KEY",
    "OPENLAKEFORGE_STORAGE_BRONZE_BUCKET",
    "OPENLAKEFORGE_STORAGE_CREDENTIALS_SECRET_NAME",
    "OPENLAKEFORGE_STORAGE_ENDPOINT",
    "OPENLAKEFORGE_STORAGE_PATH_STYLE_ACCESS",
    "OPENLAKEFORGE_STORAGE_REGION",
    "OPENLAKEFORGE_STORAGE_SECRET_ACCESS_KEY_KEY",
    "OPENLAKEFORGE_STORAGE_SILVER_BUCKET",
)


class RuntimeContractError(RuntimeError):
    """The catalog's runtime contract declaration is missing or malformed."""


def binding_surface() -> dict[str, Any]:
    return {
        "env": sorted(RUNTIME_ENV),
        "aliases": sorted(RUNTIME_ALIASES),
    }


def binding_fingerprint() -> str:
    rendered = json.dumps(binding_surface(), sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(rendered).hexdigest()


@dataclass(frozen=True)
class RuntimeContract:
    version: int
    accepts: tuple[int, ...]
    fingerprint: str | None = None

    def accepts_version(self, version: int) -> bool:
        return version in self.accepts


def parse_runtime_contract(catalog: dict[str, Any]) -> RuntimeContract:
    raw = (catalog.get("distribution") or {}).get("runtime_contract")
    if not isinstance(raw, dict):
        raise RuntimeContractError("component catalog has no distribution.runtime_contract")
    version = raw.get("version")
    accepts = raw.get("accepts")
    fingerprint = raw.get("binding_fingerprint")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise RuntimeContractError(f"runtime_contract.version must be a positive integer, got {version!r}")
    if (
        not isinstance(accepts, list)
        or not accepts
        or not all(isinstance(item, int) and not isinstance(item, bool) for item in accepts)
    ):
        raise RuntimeContractError("runtime_contract.accepts must be a non-empty list of integers")
    if version not in accepts:
        raise RuntimeContractError(f"runtime_contract.accepts {accepts} must include the current version {version}")
    if not isinstance(fingerprint, str):
        raise RuntimeContractError("runtime_contract.binding_fingerprint must be a string")
    return RuntimeContract(version=version, accepts=tuple(sorted(accepts)), fingerprint=fingerprint)


def runtime_contract_at(root: Path) -> RuntimeContract | None:
    """The contract a resolved distribution root ships, or None when it ships no catalog."""
    catalog_path = root / "release" / "component-catalog.yaml"
    if not catalog_path.is_file():
        return None
    catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(catalog, dict):
        raise RuntimeContractError(f"{catalog_path} did not parse to a mapping")
    return parse_runtime_contract(catalog)
