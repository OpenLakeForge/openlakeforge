"""Production code does not import the e2e suite's private modules: a change made for a test could break a command."""

from __future__ import annotations

import ast
from pathlib import Path

import olf

OLF = Path(olf.__file__).parent
SUITE = "olf.infra.e2e"
# `olf infra e2e` is the suite's own command.
ALLOWED = {OLF / "infra/commands/e2e.py"}


def _private_suite_imports(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [f"{node.module}.{alias.name}" for alias in node.names]
        else:
            continue
        found += [name for name in names if name.startswith(f"{SUITE}._")]
    return found


def test_a_private_suite_import_is_found_in_every_form() -> None:
    source = (
        "from olf.infra import e2e\n"
        "from olf.infra.e2e import E2EError, _runner\n"
        "def lazy():\n    from olf.infra.e2e._shell import kubectl\n"
        "import olf.infra.e2e._trino\n"
    )

    assert sorted(_private_suite_imports(source)) == [
        "olf.infra.e2e._runner",
        "olf.infra.e2e._shell.kubectl",
        "olf.infra.e2e._trino",
    ]


def test_production_code_imports_no_private_suite_module() -> None:
    files = [path for path in OLF.rglob("*.py") if OLF / "infra/e2e" not in path.parents and path not in ALLOWED]
    found = {path.relative_to(OLF).as_posix(): _private_suite_imports(path.read_text("utf-8")) for path in files}

    assert {path: names for path, names in found.items() if names} == {}
