"""Test-only helpers for the `olf.common.deployment`/`olf.common.tooling` test modules.

Deliberately not `conftest.py`: this only serves the new deployment-substrate
tests and must not interact with the shared domain fixtures other test files
depend on.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from olf.common.tooling.docker import Docker
from olf.common.tooling.helm import Helm
from olf.common.tooling.kind import Kind
from olf.common.tooling.kubectl import Kubectl
from olf.common.tooling.process import Command, CommandResult, ProcessRunner
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.terraform import Terraform
from olf.common.tooling.toolkit import Toolkit

FAKE_SCRIPT_TEMPLATE = """#!/usr/bin/env python3
import json
import os
import sys

payload = {{
    "argv": sys.argv[1:],
    "env": {{key: os.environ.get(key) for key in {env_keys!r}}},
    "cwd": os.getcwd(),
    "stdin": sys.stdin.read(),
}}
sys.stderr.write({stderr!r})
print(json.dumps(payload))
sys.exit({exit_code})
"""


def write_fake_executable(
    path: Path,
    *,
    env_keys: list[str] | None = None,
    stderr: str = "",
    exit_code: int = 0,
) -> Path:
    """Write a tiny Python executable that reports its argv/env/stdin as JSON."""
    script = FAKE_SCRIPT_TEMPLATE.format(env_keys=env_keys or [], stderr=stderr, exit_code=exit_code)
    path.write_text(script)
    path.chmod(0o755)
    return path


def write_sleeping_executable(path: Path, *, seconds: float) -> Path:
    script = f"#!/usr/bin/env python3\nimport time\ntime.sleep({seconds})\n"
    path.write_text(script)
    path.chmod(0o755)
    return path


@dataclass
class RecordedCall:
    argv: list[str]
    kwargs: dict[str, Any]


class RecordingRunner(ProcessRunner):
    """A `ProcessRunner` stand-in that records calls instead of executing anything.

    Used by tool-adapter tests, which assert exact argv construction rather
    than exercising a real subprocess.
    """

    def __init__(self, result: CommandResult | None = None) -> None:
        super().__init__()
        self.calls: list[RecordedCall] = []
        self._result = result

    def run(  # type: ignore[override]
        self,
        command: Command | list[str],
        **kwargs: Any,
    ) -> CommandResult:
        argv = list(command.argv) if isinstance(command, Command) else [str(part) for part in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if self._result is not None:
            return self._result
        return CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="", duration_seconds=0.0)

    @property
    def last_call(self) -> RecordedCall:
        return self.calls[-1]


def _ok(stdout: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=0, stdout=stdout, stderr="", duration_seconds=0.0)


def _fail(stderr: str = "") -> CommandResult:
    return CommandResult(argv=(), returncode=1, stdout="", stderr=stderr, duration_seconds=0.0)


def _toolkit(runner: RecordingRunner) -> Toolkit:
    tools = ("terraform", "docker", "kind", "kubectl", "helm", "aws", "az")
    resolver = PathExecutableResolver(overrides={tool: Path(tool) for tool in tools})
    return Toolkit(
        runner=runner,
        resolver=resolver,
        terraform=Terraform(runner, resolver),
        helm=Helm(runner, resolver),
        kubectl=Kubectl(runner, resolver),
        docker=Docker(runner, resolver),
        kind=Kind(runner, resolver),
    )


def write_flaky_kubectl(directory: Path, *, stderr: str, stdout: str = "", failures: int = 99) -> tuple[Path, Path]:
    """A kubectl that fails `failures` times with `stderr`, then succeeds; returns it and a file with a line per run."""
    script, runs = directory / "kubectl", directory / "runs"
    script.write_text(
        "#!/usr/bin/env python3\nimport sys\n"
        f"open({str(runs)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"if len(open({str(runs)!r}).readlines()) > {failures}:\n    print('done')\n    sys.exit(0)\n"
        f"sys.stdout.write({stdout!r})\nsys.stderr.write({stderr!r})\nsys.exit(1)\n"
    )
    script.chmod(0o755)
    return script, runs
