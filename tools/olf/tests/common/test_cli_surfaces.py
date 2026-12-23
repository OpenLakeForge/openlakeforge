"""The CLI tree keeps one visible home per command and every pre-2b path alive."""

from __future__ import annotations

import inspect
from collections import defaultdict
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import typer
from typer.core import TyperGroup
from typer.testing import CliRunner

from olf.cli import app

# Every leaf path of the tree before `olf infra` existed (78 commands: `k8s set-project-code-image` and
# `contracts env` are gone).
_PATHS_FILE = Path(__file__).parents[1] / "fixtures/cli_paths_pre_2b.txt"
PRE_2B_PATHS = [tuple(line.split()) for line in _PATHS_FILE.read_text().splitlines()]


def _leaves(
    group: TyperGroup, path: tuple[str, ...] = (), hidden: bool = False
) -> Iterator[tuple[tuple[str, ...], Callable[..., object], bool]]:
    for name, command in group.commands.items():
        if isinstance(command, TyperGroup):
            yield from _leaves(command, (*path, name), hidden or command.hidden)
        else:
            assert command.callback is not None
            yield (*path, name), command.callback, hidden or command.hidden


LEAVES = list(_leaves(typer.main.get_group(app)))
BY_PATH = {path: callback for path, callback, _ in LEAVES}
HIDDEN = {path for path, _, hidden in LEAVES if hidden}


def test_every_leaf_has_exactly_one_visible_path() -> None:
    visible = defaultdict(list)
    for path, callback, hidden in LEAVES:
        if not hidden:
            visible[callback.__wrapped__].append(" ".join(path))
    assert {c.__qualname__: p for c, p in visible.items() if len(p) > 1} == {}
    assert {inspect.unwrap(callback) for _, callback, _ in LEAVES} == {inspect.unwrap(c) for c in visible}


def test_visible_infra_commands_live_under_olf_infra() -> None:
    misplaced = [
        " ".join(path)
        for path, callback, hidden in LEAVES
        if not hidden and callback.__wrapped__.__module__.startswith("olf.infra.") != (path[0] == "infra")
    ]
    assert misplaced == []


# Pre-2b paths that are platform commands now, so their aliases to `olf infra ...` ended: `olf query`, a
# person's own queries (ADR 0019), and `olf report import|export`, through the platform API (ADR 0021).
# These are the exceptions ADR 0020 names.
PLATFORM_NOW = [("query",), ("report", "import"), ("report", "export")]


@pytest.mark.parametrize("path", [p for p in PRE_2B_PATHS if p not in PLATFORM_NOW], ids=" ".join)
def test_pre_2b_path_reaches_its_new_home(path: tuple[str, ...]) -> None:
    assert path in BY_PATH
    home = ("infra", *path) if ("infra", *path) in BY_PATH else path
    assert inspect.unwrap(BY_PATH[path]) is inspect.unwrap(BY_PATH[home])


MOVED_PATHS = [path for path in PRE_2B_PATHS if path in HIDDEN]
# Paths that sat under `olf infra` and moved to the common surface (ADR 0020).
MOVED_TO_COMMON = [("infra", "report", "validate")]


def _warning(path: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> str | None:
    """The warning the command at `path` prints before running, without running it."""

    class Stop(Exception):
        pass

    printed: list[str] = []

    def warn(message: str) -> None:
        printed.append(message)
        raise Stop

    monkeypatch.setattr("olf.common.log.warn", warn)
    try:
        BY_PATH[path]()
    except Stop:
        return printed[0]
    return None


@pytest.mark.parametrize("path", [p for p in MOVED_PATHS if p not in PLATFORM_NOW], ids=" ".join)
def test_old_path_warns_and_names_its_new_path(path: tuple[str, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    assert _warning(path, monkeypatch) == (
        f"this command moved to `olf infra {' '.join(path)}`; the old path will be removed in a later release"
    )


@pytest.mark.parametrize("path", MOVED_TO_COMMON, ids=" ".join)
def test_infra_path_of_a_common_command_is_a_warning_alias(
    path: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = path[1:]
    assert path in HIDDEN and home not in HIDDEN
    assert inspect.unwrap(BY_PATH[path]) is inspect.unwrap(BY_PATH[home])
    assert _warning(path, monkeypatch) == (
        f"this command moved to `olf {' '.join(home)}`; the old path will be removed in a later release"
    )


MOVED = "this command moved to"
MISSING = ["-f", "missing.yaml"]


@pytest.mark.parametrize(
    ("old", "new", "args"),
    [
        ("platform contract", "infra platform contract", MISSING),
        ("project status", "infra project status", [*MISSING, "--stage", "dev"]),
        ("infra report validate", "report validate", ["--project-root", "missing"]),
    ],
)
def test_old_path_warns_on_stderr_and_behaves_like_the_new_one(old: str, new: str, args: list[str]) -> None:
    runner = CliRunner()
    old_result = runner.invoke(app, [*old.split(), *args])
    new_result = runner.invoke(app, [*new.split(), *args])
    assert (old_result.exit_code, old_result.stdout) == (new_result.exit_code, new_result.stdout)
    assert old_result.stderr.count(MOVED) == 1
    assert f"{MOVED} `olf {new}`" in old_result.stderr
    assert MOVED not in new_result.stderr


def test_olf_query_is_the_platform_command_and_olf_infra_query_the_workload_one() -> None:
    assert BY_PATH[("query",)].__module__ == "olf.platform.query"
    assert inspect.unwrap(BY_PATH[("infra", "query")]).__module__ == "olf.infra.commands.query"


def test_the_contract_environment_is_never_printed_without_a_deployment_context() -> None:
    """`contracts env` resolved a v3 contract with no topology, so it failed on every applied platform."""
    assert [path for path in BY_PATH if path[-2:] == ("contracts", "env")] == []


@pytest.mark.parametrize("name", ["import", "export"])
def test_olf_report_import_and_export_are_platform_commands_and_the_infra_ones_stay(name: str) -> None:
    assert ("report", name) not in HIDDEN and ("infra", "report", name) not in HIDDEN
    assert BY_PATH[("report", name)].__module__ == "olf.platform.writes"
    assert inspect.unwrap(BY_PATH[("infra", "report", name)]).__module__ == "olf.infra.commands.superset"
