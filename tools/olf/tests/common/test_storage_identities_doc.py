"""The storage identities page lists what SeaweedFS mints and the local root names (#1611)."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
PAGE = (REPO_ROOT / "docs/reference/storage-identities.md").read_text()


def _quoted(path: str, pattern: str) -> set[str]:
    text = (REPO_ROOT / path).read_text()
    return {re.sub(r"\$\{[a-z_]+\}", "<stage>", name) for name in re.findall(pattern, text)}


def test_every_identity_the_seaweedfs_module_mints_is_on_the_page() -> None:
    identities = _quoted(
        "infra/terraform/modules/storage/seaweedfs/credentials.tf", r'name\s+= "(openlakeforge-[^"]+)"'
    )

    assert identities
    assert {name for name in identities if f"`{name}`" not in PAGE} == set()


def test_every_secret_the_local_root_names_for_an_identity_is_on_the_page() -> None:
    secrets = _quoted("infra/terraform/environments/local/main.tf", r'"([a-z0-9$-][^"\s]*-s3-creds)"')

    assert secrets
    assert {name for name in secrets if f"`{name}`" not in PAGE} == set()
