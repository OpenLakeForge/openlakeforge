"""The developer-override registry equals what the reader modules read, in both directions."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import olf
from olf.common.developer_overrides import OVERRIDES, set_overrides

OLF = Path(olf.__file__).parent

# The modules that read deploy-changing variables (ADR 0011, decision 13).
READERS = (
    "infra/deployment/cloud/config.py",
    "infra/deployment/cloud/access.py",
    "common/deployment/local/config.py",
    "common/deployment/project_code.py",
    "infra/deployment/local/platform.py",
)

# Names that look like an image or build override but are documented settings, not developer overrides.
NOT_OVERRIDES = {
    "PROJECT_CODE_IMAGE_REPOSITORY": "the documented fallback for `spec.project.image.repository`; `resolve` shows it",
    "{SCOPE}_PROJECT_CODE_IMAGE_REPOSITORY": "the same fallback, under the provider-prefixed alias",
    "PYTHON_BASE_IMAGE": "a Docker build-arg name, not a variable read from the environment",
}

_NAME = re.compile(r"^[A-Z][A-Z0-9_]+$")
_DEPLOY_CHANGING = re.compile(r"IMAGE|^BUILD_|FORCE_DOWN|_RESET")


def _names(source: str) -> set[str]:
    """Env-var-shaped string literals, `{SCOPE}_X` for `f"{scope.upper()}_X"`, and the alias `_image_env` reads."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _NAME.match(node.value):
            names.add(node.value)
        elif isinstance(node, ast.JoinedStr) and len(node.values) == 2:
            head, tail = node.values
            if (
                isinstance(head, ast.FormattedValue)
                and "upper()" in ast.unparse(head)
                and isinstance(tail, ast.Constant)
            ):
                names.add("{SCOPE}" + tail.value)
        elif isinstance(node, ast.Call) and ast.unparse(node.func) == "_image_env":
            names |= {"{SCOPE}_" + kw.value.value for kw in node.keywords if kw.arg == "name"}  # type: ignore[attr-defined]
    return names


def _read() -> set[str]:
    found: set[str] = set()
    for module in READERS:
        found |= _names((OLF / module).read_text(encoding="utf-8"))
    return {name for name in found if _DEPLOY_CHANGING.search(name)} - set(NOT_OVERRIDES)


def test_every_deploy_changing_variable_a_reader_reads_is_registered() -> None:
    unlisted = sorted(_read() - {entry.name for entry in OVERRIDES})
    assert not unlisted, f"add to olf/common/developer_overrides.py (or to NOT_OVERRIDES with a reason): {unlisted}"


def test_no_registered_override_is_unread() -> None:
    stale = sorted({entry.name for entry in OVERRIDES} - _read())
    assert not stale, f"nothing reads these any more; remove them: {stale}"


def test_set_overrides_expands_the_scope_and_skips_empty_values() -> None:
    environ = {"SCALEWAY_IMAGE_PLATFORM": "linux/arm64", "PROJECT_CODE_IMAGE_TAG": "", "AWS_IMAGE_PLATFORM": "x"}

    assert [(name, value) for name, value, _ in set_overrides(environ, "scaleway")] == [
        ("SCALEWAY_IMAGE_PLATFORM", "linux/arm64")
    ]
    assert set_overrides({}, "local") == []


def test_a_name_the_scope_and_an_explicit_entry_both_expand_to_is_reported_once() -> None:
    found = set_overrides({"LOCAL_FOUNDATION_FORCE_DOWN": "true"}, "local")

    assert [name for name, _, _ in found] == ["LOCAL_FOUNDATION_FORCE_DOWN"]
