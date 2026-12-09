"""The Terraform tree onprem runs when its state lives in the cluster or in the customer's S3 bucket (#905).

`environments/local` is shared with kind, which keeps its state on disk, and Terraform fixes a backend's type in
configuration. So olf runs a copy of the tree with `backend "kubernetes" {}` or `backend "s3" {}` added, and completes
it at init from a config file (`init -backend-config`) rather than a shell-visible flag. The copy keeps the repository
layout because the root reads `infra/helm` and `release` relative to itself.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path

from olf.common.tooling.terraform import REMOTE_BACKEND_FILE

STAGED_DIR_NAME = "onprem-terraform"
_COPIED = ("infra/terraform", "infra/helm", "release")
_ROOT = Path("infra/terraform/environments/local")


def staged_platform_dir(work_root: Path) -> Path:
    return work_root / STAGED_DIR_NAME / _ROOT


def stage_terraform_tree(distribution_root: Path, work_root: Path, *, backend: str = "kubernetes") -> None:
    """Replace the staged copy with the current tree. Provider data lives outside it (`TF_DATA_DIR`) and state in the
    cluster, so nothing in the copy outlives a refresh."""
    stage = work_root / STAGED_DIR_NAME
    _make_owner_writable(stage)
    shutil.rmtree(stage, ignore_errors=True)
    for name in _COPIED:
        shutil.copytree(
            distribution_root / name,
            stage / name,
            ignore=shutil.ignore_patterns(".terraform", "*.tfstate", "*.tfstate.backup"),
        )
    # An installed payload is read-only (0555) and copytree keeps the modes, which would block the write below and the
    # next refresh. Only the copy is touched.
    _make_owner_writable(stage)
    (stage / _ROOT / REMOTE_BACKEND_FILE).write_text(
        f'terraform {{\n  backend "{backend}" {{}}\n}}\n', encoding="utf-8"
    )


def _make_owner_writable(root: Path) -> None:
    for directory, _, files in os.walk(root):
        for path in (directory, *(os.path.join(directory, name) for name in files)):
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode | stat.S_IWUSR)


def _hcl_string(value: object) -> str:
    """A quoted HCL string; `${` and `%{` would otherwise start a template sequence."""
    return json.dumps(str(value)).replace("${", "$${").replace("%{", "%%{")


def write_backend_config(
    work_root: Path, *, secret_suffix: str, namespace: str, config_path: Path, config_context: str
) -> Path:
    """The backend arguments for `init -backend-config`. Where the kubeconfig is and which context to use, never what
    is in it."""
    directory = work_root / "terraform-backend"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "platform.kubernetes.tfbackend"
    path.write_text(
        "".join(
            f"{key} = {_hcl_string(value)}\n"
            for key, value in (
                ("secret_suffix", secret_suffix),
                ("namespace", namespace),
                ("config_path", config_path),
                ("config_context", config_context),
            )
        ),
        encoding="utf-8",
    )
    return path
