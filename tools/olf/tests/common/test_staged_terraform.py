from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from olf.common.deployment.staged_terraform import STAGED_DIR_NAME, stage_terraform_tree, write_backend_config


def test_template_sequences_in_backend_values_are_escaped(tmp_path: Path) -> None:
    path = write_backend_config(
        tmp_path, secret_suffix="a", namespace="n", config_path=tmp_path / "kc", config_context="ctx-${1}-%{x}"
    )

    assert 'config_context = "ctx-$${1}-%%{x}"' in path.read_text()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_staging_a_read_only_payload_leaves_a_writable_copy_and_the_payload_untouched(tmp_path: Path) -> None:
    payload = tmp_path / "payload"
    for name in ("infra/terraform/environments/local", "infra/helm", "release"):
        (payload / name).mkdir(parents=True)
    (payload / "infra/terraform/environments/local/main.tf").write_text("# root\n")
    paths = [path for path in payload.rglob("*")]
    for path in paths:
        path.chmod(0o444 if path.is_file() else 0o555)
    modes = {path: stat.S_IMODE(path.stat().st_mode) for path in paths}
    work = tmp_path / "work"
    try:
        for _ in range(2):  # the second refresh must remove the first read-only-derived copy
            stage_terraform_tree(payload, work)
            backend = work / STAGED_DIR_NAME / "infra/terraform/environments/local/backend.tf"
            assert 'backend "kubernetes"' in backend.read_text()
        assert {path: stat.S_IMODE(path.stat().st_mode) for path in paths} == modes
    finally:
        for path in paths:
            path.chmod(0o755)
