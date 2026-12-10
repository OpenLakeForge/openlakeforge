from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.infra.deployment.local import state_transfer


class _Backend:
    """Terraform's `state pull|push` against a backend that refuses an unforced push at or below its serial."""

    def __init__(self, state: dict | None = None, *, locked: bool = False, persist_bump: int = 0) -> None:
        self.state, self.locked, self.persist_bump, self.events = state, locked, persist_bump, []

    def state_pull(self, terraform_dir, *, env=None) -> str:
        return json.dumps(self.state) if self.state else ""

    def state_push(self, terraform_dir, state_file, *, env=None):
        self.events.append("push")
        if self.locked:
            raise CommandExecutionError(("terraform", "state", "push"), 1, stderr="Error acquiring the state lock")
        pushed = json.loads(Path(state_file).read_text())
        if self.state and pushed["lineage"] != self.state["lineage"]:
            raise CommandExecutionError(("terraform", "state", "push"), 1, stderr="cannot import state with lineage")
        if self.state and pushed["serial"] <= self.state["serial"]:
            raise CommandExecutionError(("terraform", "state", "push"), 1, stderr="cannot import state with serial")
        self.state = {**pushed, "serial": pushed["serial"] + self.persist_bump}


def _state(serial: int, lineage: str = "lin-1") -> dict:
    resource = {"instances": [{}, {}]}
    return {"version": 4, "serial": serial, "lineage": lineage, "resources": [resource]}


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: _Backend, *, remote: bool = True):
    work = tmp_path / "work"
    config = SimpleNamespace(
        paths=SimpleNamespace(
            work_root=work, platform_terraform_dir=work / "platform", platform_state_path=work / "platform.tfstate"
        ),
        context=SimpleNamespace(
            topology=SimpleNamespace(state_namespace="olf-state" if remote else None, remote_state=remote),
            prepare_directories=lambda: None,
        ),
    )
    monkeypatch.setattr(state_transfer, "init_platform", lambda *a, **k: backend.events.append("init"))
    monkeypatch.setattr(state_transfer, "ensure_staged_platform", lambda *a, **k: None)
    return config, SimpleNamespace(terraform=backend)


def _file(tmp_path: Path, state: dict) -> Path:
    path = tmp_path / "in.tfstate"
    path.write_text(json.dumps(state))
    return path


def test_export_writes_a_private_file_and_refuses_to_overwrite_it(tmp_path, monkeypatch) -> None:
    config, tools = _setup(tmp_path, monkeypatch, _Backend(_state(4)))
    out = tmp_path / "out.tfstate"

    summary = state_transfer.export_state(config, tools, {}, out)

    assert summary == {"lineage": "lin-1", "serial": 4, "resources": 2}
    assert json.loads(out.read_text())["serial"] == 4
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with pytest.raises(DeploymentPreconditionError, match="already exists"):
        state_transfer.export_state(config, tools, {}, out)


def test_export_reads_local_state_when_there_is_no_backend(tmp_path, monkeypatch) -> None:
    config, tools = _setup(tmp_path, monkeypatch, _Backend(), remote=False)
    config.paths.platform_state_path.parent.mkdir(parents=True)
    config.paths.platform_state_path.write_text(json.dumps(_state(2)))

    summary = state_transfer.export_state(config, tools, {}, tmp_path / "out.tfstate")

    assert summary["serial"] == 2


def test_restore_refuses_a_lineage_mismatch_and_changes_nothing(tmp_path, monkeypatch) -> None:
    backend = _Backend(_state(5, "other"))
    config, tools = _setup(tmp_path, monkeypatch, backend)

    with pytest.raises(DeploymentPreconditionError, match="lineage"):
        state_transfer.restore_state(config, tools, {}, _file(tmp_path, _state(9)))

    assert "push" not in backend.events
    assert not (config.paths.work_root / "state-backups").exists()


def test_restoring_an_older_serial_backs_up_first_then_pushes_one_past_the_current(tmp_path, monkeypatch) -> None:
    backend = _Backend(_state(7))
    config, tools = _setup(tmp_path, monkeypatch, backend)
    backed_up_before_push = []
    push = backend.state_push

    def checked_push(*args, **kwargs):
        backed_up_before_push.append(list((config.paths.work_root / "state-backups").glob("*.tfstate")))
        return push(*args, **kwargs)

    backend.state_push = checked_push

    summary, backup = state_transfer.restore_state(config, tools, {}, _file(tmp_path, _state(3)))

    assert backed_up_before_push == [[backup]]
    assert json.loads(backup.read_text())["serial"] == 7
    assert (summary["serial"], backend.state["serial"]) == (8, 8)


def test_a_held_lock_fails_the_restore_after_the_backup_and_never_forces(tmp_path, monkeypatch) -> None:
    backend = _Backend(_state(7), locked=True)
    config, tools = _setup(tmp_path, monkeypatch, backend)

    with pytest.raises(CommandExecutionError, match="lock"):
        state_transfer.restore_state(config, tools, {}, _file(tmp_path, _state(3)))

    assert backend.state["serial"] == 7


def test_local_state_moves_into_an_empty_backend_and_is_renamed_after_the_check(tmp_path, monkeypatch) -> None:
    backend = _Backend()
    config, tools = _setup(tmp_path, monkeypatch, backend)
    local = config.paths.platform_state_path
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps(_state(6)))

    summary, backup = state_transfer.restore_state(config, tools, {}, local)

    assert (summary["serial"], backup, backend.state["serial"]) == (6, None, 6)
    assert not local.exists() and local.with_name("platform.tfstate.moved").is_file()


def test_the_local_file_stays_when_the_pull_back_check_fails(tmp_path, monkeypatch) -> None:
    backend = _Backend()
    backend.state_push = lambda *a, **k: None  # accepted, but nothing is stored
    config, tools = _setup(tmp_path, monkeypatch, backend)
    local = config.paths.platform_state_path
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps(_state(6)))

    with pytest.raises(DeploymentPreconditionError, match="does not hold the pushed state"):
        state_transfer.restore_state(config, tools, {}, local)

    assert local.is_file()


def test_restore_has_no_target_without_a_remote_backend(tmp_path, monkeypatch) -> None:
    config, tools = _setup(tmp_path, monkeypatch, _Backend(), remote=False)

    with pytest.raises(DeploymentPreconditionError, match="no remote backend"):
        state_transfer.restore_state(config, tools, {}, _file(tmp_path, _state(1)))


def test_the_restore_command_needs_yes(tmp_path) -> None:
    from typer.testing import CliRunner

    from olf.infra.commands import state as state_command

    result = CliRunner().invoke(state_command.app, ["restore", str(_file(tmp_path, _state(1)))])

    assert result.exit_code == 1
    assert "--yes" in result.output


def test_a_backend_that_init_filled_with_an_empty_state_takes_the_file_without_a_force(tmp_path, monkeypatch) -> None:
    backend = _Backend({"version": 4, "serial": 1, "lineage": "fresh", "resources": [], "outputs": {}})
    config, tools = _setup(tmp_path, monkeypatch, backend)
    local = config.paths.platform_state_path
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps(_state(6)))

    summary, backup = state_transfer.restore_state(config, tools, {}, local)

    assert (backend.state["lineage"], backend.state["serial"], summary["resources"]) == ("fresh", 6, 2)
    assert backup is None and local.with_name("platform.tfstate.moved").is_file()


def test_a_serial_the_backend_advanced_after_the_push_passes_the_check_and_is_reported(tmp_path, monkeypatch) -> None:
    backend = _Backend(_state(7), persist_bump=1)
    config, tools = _setup(tmp_path, monkeypatch, backend)

    summary, _ = state_transfer.restore_state(config, tools, {}, _file(tmp_path, _state(3)))

    assert summary["serial"] == 9


@pytest.mark.parametrize(
    "initial", [None, {"version": 4, "serial": 0, "lineage": "never-persisted", "resources": [], "outputs": {}}]
)
def test_restore_into_a_backend_with_no_state_object_accepts_the_new_lineage_and_serial_it_persists(
    tmp_path, monkeypatch, initial
) -> None:
    class _FreshS3(_Backend):
        def state_push(self, terraform_dir, state_file, *, env=None):
            self.events.append("push")
            pushed = json.loads(Path(state_file).read_text())
            self.state = {**pushed, "lineage": "new-lineage", "serial": 1}

    backend = _FreshS3(initial)
    config, tools = _setup(tmp_path, monkeypatch, backend)

    pushed, backup = state_transfer.restore_state(config, tools, {}, _file(tmp_path, _state(65, "old-lineage")))

    assert (pushed["lineage"], pushed["serial"], pushed["resources"]) == ("new-lineage", 1, 2)
    assert backup is None
