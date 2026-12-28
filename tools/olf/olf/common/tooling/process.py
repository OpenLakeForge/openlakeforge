"""The one process-execution API for new deployment code.

Every command is executed as structured argv (`shell=False`); nothing here
ever builds or interprets a shell command string.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from olf.common.deployment.errors import CommandExecutionError, CommandTimeoutError, ExecutableNotFoundError
from olf.common.tooling.redact import redact_argv
from olf.common.tooling.retry import RetryPolicy, RetryPredicate, run_with_retry

# Re-exported so long-running-process callers need not import `subprocess`.
DEVNULL = subprocess.DEVNULL
PIPE = subprocess.PIPE
STDOUT = subprocess.STDOUT
Popen = subprocess.Popen
TimeoutExpired = subprocess.TimeoutExpired


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    cwd: Path | None = None
    env: Mapping[str, str] | None = None
    timeout_seconds: float | None = None
    input_text: str | None = None
    stdin_path: Path | None = None
    unset: Collection[str] = ()

    def __post_init__(self) -> None:
        argv = tuple(str(part) for part in self.argv)
        if not argv:
            raise ValueError("Command.argv must not be empty")
        object.__setattr__(self, "argv", argv)
        if self.input_text is not None and self.stdin_path is not None:
            raise ValueError("Command.input_text and Command.stdin_path are mutually exclusive")


def unsets_of(env: Mapping[str, str] | None) -> tuple[str, ...]:
    """The names a contract environment unsets (`ContractEnvironment.unsets`); empty for any other mapping."""
    return tuple(getattr(env, "unsets", ()))


def _child_env(env: Mapping[str, str] | None, unset: Collection[str]) -> dict[str, str] | None:
    """The environment a child starts with: `env` over a copy of this process's, minus `unset`.

    `unset` exists because a contract unsets names the operator's shell may still define; layering over
    this process's environment would hand them back to the child.
    """
    if env is None and not unset:
        return None
    merged = {**os.environ, **(env or {})}
    for name in unset:
        merged.pop(name, None)
    return merged


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _to_command(
    command: Command | Sequence[str | Path],
    *,
    cwd: Path | None,
    env: Mapping[str, str] | None,
    timeout_seconds: float | None,
    input_text: str | None,
    stdin_path: Path | None,
    unset: Collection[str] = (),
) -> Command:
    if isinstance(command, Command):
        return command
    return Command(
        argv=tuple(str(part) for part in command),
        cwd=cwd,
        env=env,
        timeout_seconds=timeout_seconds,
        input_text=input_text,
        stdin_path=stdin_path,
        unset=unset,
    )


class ProcessRunner:
    """Executes `Command`s with `subprocess.run`, no shell involvement.

    `env`, when given, is layered on top of a copy of the current process
    environment (never `os.environ` itself) so callers only need to specify
    the deployment-scoped overrides they care about, while the parent
    process's environment is left untouched. `unset` names are removed from
    that copy.
    """

    def __init__(self, *, log_commands: bool = False) -> None:
        self._log_commands = log_commands

    def run(
        self,
        command: Command | Sequence[str | Path],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        input_text: str | None = None,
        stdin_path: Path | None = None,
        check: bool = True,
        retry_policy: RetryPolicy | None = None,
        retry_if: RetryPredicate | None = None,
        stream_output: bool = False,
        unset: Collection[str] = (),
    ) -> CommandResult:
        cmd = _to_command(
            command,
            cwd=cwd,
            env=env,
            timeout_seconds=timeout_seconds,
            input_text=input_text,
            stdin_path=stdin_path,
            unset=unset,
        )

        if retry_policy is None:
            return self._run_once(cmd, check=check, stream_output=stream_output)
        try:
            return run_with_retry(
                lambda: self._run_once(cmd, check=True, stream_output=stream_output),
                policy=retry_policy,
                retry_if=retry_if,
            )
        except CommandExecutionError as exc:
            if check:
                raise
            return CommandResult(exc.argv, exc.returncode, exc.stdout, exc.stderr, duration_seconds=0.0)

    def popen(
        self,
        command: Command | Sequence[str | Path],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        stdout: IO[Any] | int | None = None,
        stderr: IO[Any] | int | None = None,
        text: bool = False,
        unset: Collection[str] = (),
    ) -> subprocess.Popen[Any]:
        """Start a background process and return its handle; the caller owns its lifecycle.

        Same argv/env/logging conventions as `run`: `env` is layered over a copy
        of the current environment, and a missing executable raises
        `ExecutableNotFoundError`. stdin is inherited, as with a bare `Popen`.
        """
        cmd = _to_command(
            command, cwd=cwd, env=env, timeout_seconds=None, input_text=None, stdin_path=None, unset=unset
        )
        argv = list(cmd.argv)
        if self._log_commands:
            from olf.common import log

            log.step(f"run: {' '.join(redact_argv(argv))}")
        try:
            return subprocess.Popen(
                argv,
                cwd=cmd.cwd,
                env=_child_env(cmd.env, cmd.unset),
                stdout=stdout,
                stderr=stderr,
                text=text,
                shell=False,
            )
        except FileNotFoundError as exc:
            raise ExecutableNotFoundError(argv[0]) from exc

    def _run_once(self, command: Command, *, check: bool, stream_output: bool = False) -> CommandResult:
        argv = list(command.argv)
        full_env = _child_env(command.env, command.unset)

        if self._log_commands:
            from olf.common import log

            sanitized = " ".join(redact_argv(argv))
            log.step(f"run: {sanitized}")

        started = time.perf_counter()
        stdin_file = open(command.stdin_path, "rb") if command.stdin_path is not None else None
        try:
            if stream_output:
                returncode, stdout_text, stderr_text = self._run_streaming(
                    argv, cwd=command.cwd, env=full_env, timeout_seconds=command.timeout_seconds
                )
            else:
                completed = subprocess.run(
                    argv,
                    cwd=command.cwd,
                    env=full_env,
                    capture_output=True,
                    text=True,
                    timeout=command.timeout_seconds,
                    input=command.input_text,
                    stdin=(stdin_file if stdin_file is not None else subprocess.DEVNULL)
                    if command.input_text is None
                    else None,
                    check=False,
                    shell=False,
                )
                returncode = completed.returncode
                stdout_text = completed.stdout or ""
                stderr_text = completed.stderr or ""
        except FileNotFoundError as exc:
            raise ExecutableNotFoundError(argv[0]) from exc
        except subprocess.TimeoutExpired as exc:
            raise CommandTimeoutError(tuple(argv), command.timeout_seconds or 0.0) from exc
        finally:
            if stdin_file is not None:
                stdin_file.close()

        duration = time.perf_counter() - started
        result = CommandResult(
            argv=tuple(argv),
            returncode=returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            duration_seconds=duration,
        )

        if check and result.returncode != 0:
            raise CommandExecutionError(
                result.argv,
                result.returncode,
                stdout=result.stdout,
                stderr=result.stderr,
                cwd=command.cwd,
                env=command.env,
            )
        return result

    @staticmethod
    def _run_streaming(
        argv: list[str],
        *,
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout_seconds: float | None,
    ) -> tuple[int, str, str]:
        """Run a command with its stdout/stderr echoed live to the terminal.

        `subprocess.run(capture_output=True)` buffers everything until exit,
        which hides Terraform's per-resource apply/destroy progress for the
        whole duration of a foundation/platform operation - the removed
        shell scripts let Terraform inherit the terminal directly. This
        tees each stream to the real terminal as it arrives while still
        collecting it for `CommandResult`.
        """
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            start_new_session=os.name == "posix",
        )

        stdout_lines: list[str] = []
        stderr_lines: list[str] = []

        def _pump(source, sink, dest_stream) -> None:
            for line in iter(source.readline, ""):
                dest_stream.write(line)
                dest_stream.flush()
                sink.append(line)
            source.close()

        stdout_thread = threading.Thread(target=_pump, args=(process.stdout, stdout_lines, sys.stdout))
        stderr_thread = threading.Thread(target=_pump, args=(process.stderr, stderr_lines, sys.stderr))
        stdout_thread.start()
        stderr_thread.start()

        try:
            returncode = process.wait(timeout=timeout_seconds)
        except BaseException as exc:
            if isinstance(exc, KeyboardInterrupt) and os.name == "posix":
                _forward_sigint(process)
            # A caller may enforce a deadline with a signal (as `olf smoke`
            # does), which interrupts `wait()` with its own exception rather
            # than subprocess.TimeoutExpired. Stop the child before joining
            # the pipe readers so a hung command cannot keep those pipes open
            # and defeat the enclosing deadline.
            _terminate_streaming_process(process)
            process.wait()
            raise
        finally:
            stdout_thread.join()
            stderr_thread.join()

        return returncode, "".join(stdout_lines), "".join(stderr_lines)


def _forward_sigint(process) -> None:
    """Let a streamed child stop gracefully on Ctrl-C.

    The child runs in its own session, so the terminal's SIGINT never reaches
    it. Forward it to the child's process group and wait: Terraform then
    finishes in-flight operations, writes state and releases its lock. A second
    Ctrl-C raises out of the wait and falls through to the SIGKILL path.
    """
    from olf.common import log

    try:
        os.killpg(process.pid, signal.SIGINT)
        log.warn("interrupted: waiting for the command to stop; press Ctrl-C again to kill it")
        process.wait()
    except (ProcessLookupError, KeyboardInterrupt):
        return
    log.warn("interrupted: the command stopped cleanly; rerun the same olf command to continue")


def _terminate_streaming_process(process) -> None:
    """Stop a streamed child and its descendants without involving a shell."""
    if process.poll() is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except (AttributeError, ProcessLookupError):
            pass
    process.kill()
