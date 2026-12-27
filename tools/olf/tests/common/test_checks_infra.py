from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from olf.common.commands.checks import _infra
from olf.common.deployment.errors import CommandExecutionError
from olf.common.tooling.helm import Helm
from olf.common.tooling.process import CommandResult, ProcessRunner

# Stands in for `helm pull`: fails on the first call, then writes the tarball named like helm does.
_FAKE_HELM = """#!/bin/sh
count="$(dirname "$0")/calls"
echo x >> "$count"
[ "$(wc -l < "$count")" -eq 1 ] && exit 1
while [ $# -gt 0 ]; do [ "$1" = --destination ] && dest="$2"; shift; done
touch "$dest/cert-manager-v1.21.2.tgz"
"""


@pytest.fixture
def fake_helm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Helm:
    script = tmp_path / "bin" / "helm"
    script.parent.mkdir()
    script.write_text(_FAKE_HELM)
    script.chmod(0o755)
    monkeypatch.setattr("olf.common.tooling.retry.time.sleep", lambda _seconds: None)
    return Helm(ProcessRunner(), SimpleNamespace(resolve=lambda _name: script))  # type: ignore[arg-type]  # resolver stub


def test_pull_chart_retries_a_failed_pull_and_names_the_tarball_like_helm(tmp_path: Path, fake_helm: Helm) -> None:
    cache = tmp_path / "charts"
    cache.mkdir()

    tarball = _infra._pull_chart(
        SimpleNamespace(helm=fake_helm),  # type: ignore[arg-type]  # only .helm is used
        cache,
        "jetstack/cert-manager",
        "v1.21.2",
        env={},
    )

    assert tarball == cache / "cert-manager-v1.21.2.tgz"
    assert tarball.exists()
    assert len((tmp_path / "bin" / "calls").read_text().splitlines()) == 2


def test_pull_chart_skips_a_cached_tarball(tmp_path: Path, fake_helm: Helm) -> None:
    cache = tmp_path / "charts"
    cache.mkdir()
    (cache / "cert-manager-v1.21.2.tgz").touch()

    _infra._pull_chart(SimpleNamespace(helm=fake_helm), cache, "jetstack/cert-manager", "v1.21.2", env={})  # type: ignore[arg-type]

    assert not (tmp_path / "bin" / "calls").exists()


def _render_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str) -> int:
    """Render with a helm that fails once with `stderr`; the number of calls, or the error it raises."""
    monkeypatch.setattr("olf.common.tooling.retry.time.sleep", lambda _seconds: None)
    calls = tmp_path / "calls"
    script = tmp_path / "helm"
    script.write_text(
        f'#!/bin/sh\n[ -e "{calls}" ] && echo x >> "{calls}" && exit 0\n'
        f"echo x > \"{calls}\"\necho '{stderr}' >&2\nexit 1\n"
    )
    script.chmod(0o755)
    _infra._render_chart(SimpleNamespace(runner=ProcessRunner()), [str(script), "template"], env={})  # type: ignore[arg-type]
    return len(calls.read_text().splitlines())


def test_a_chart_whose_remote_schema_did_not_load_is_rendered_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = 'failing loading "https://example.test/_definitions.json": returned status 503 Service Unavailable'

    assert _render_with(tmp_path, monkeypatch, stderr) == 2


def test_a_chart_with_a_wrong_value_fails_without_a_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(CommandExecutionError):
        _render_with(tmp_path, monkeypatch, "replicas: Invalid type. Expected: integer, given: string")

    assert (tmp_path / "calls").read_text().splitlines() == ["x"]


def test_infra_templates_the_cached_tarball_not_the_repo_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / ".tmp/check-helm/charts"
    cache.mkdir(parents=True)
    for name in (
        "seaweedfs-4.54.0",
        "polaris-1.9.0",
        "trino-1.45.0",
        "dagster-1.13.31",
        "superset-0.15.5",
        "traefik-41.6.1",
        "cert-manager-v1.21.3",
    ):
        (cache / f"{name}.tgz").touch()
    commands: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> CommandResult:
        commands.append(argv)
        return CommandResult(tuple(argv), 0, "polaris.persistence.type=relational-jdbc", "", 0.0)

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a fully cached run must not touch the chart repositories")

    tools = SimpleNamespace(
        runner=SimpleNamespace(run=run),
        resolver=SimpleNamespace(resolve=lambda name: Path(name)),
        terraform=SimpleNamespace(init=lambda *_args, **_kwargs: None),
        helm=SimpleNamespace(repo_add=forbidden, repo_update=forbidden, pull=forbidden),
    )
    monkeypatch.setattr(_infra.Toolkit, "default", classmethod(lambda _cls: tools))

    _infra.infra(repo_root=str(tmp_path))

    templates = [argv for argv in commands if argv[:2] == ["helm", "template"]]
    assert len(templates) == 7
    assert all(Path(argv[3]).parent == cache and argv[3].endswith(".tgz") for argv in templates)
    assert all("--version" not in argv for argv in templates)


def _module(root: Path, name: str, test_text: str) -> Path:
    module = root / "infra/terraform/modules" / name
    (module / "tests").mkdir(parents=True)
    (module / "main.tf").write_text("")
    (module / "tests/a.tftest.hcl").write_text(test_text)
    return module


def _tested_module_argv(root: Path, module: Path) -> list[str]:
    lock = root / "infra/terraform/environments/local/.terraform.lock.hcl"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    commands: list[list[str]] = []
    tools = SimpleNamespace(
        runner=SimpleNamespace(run=lambda argv, **_kwargs: commands.append(argv)),
        terraform=SimpleNamespace(init=lambda *_args, **_kwargs: None),
    )
    _infra._test_module(root, module, terraform="terraform", tools=tools, env={})  # type: ignore[arg-type]
    (argv,) = commands
    return argv


def test_a_module_test_that_reads_the_flow_table_gets_its_path_in_the_repository(tmp_path: Path) -> None:
    module = _module(tmp_path, "storage/x", 'variable "network_flows_file" {\n  type = string\n}\n')

    argv = _tested_module_argv(tmp_path, module)

    assert argv[-1] == f"-var=network_flows_file={tmp_path / 'release/network-flows.yaml'}"
    assert argv[1] == f"-chdir={tmp_path / '.tmp/check-terraform-test/storage/x'}"


def test_other_module_tests_get_no_variable(tmp_path: Path) -> None:
    module = _module(tmp_path, "storage/y", 'run "plan" {\n  command = plan\n}\n')

    assert _tested_module_argv(tmp_path, module)[2:] == ["test"]


def _locked_work_dir(root: Path, module: Path) -> Path:
    (root / "infra/terraform/environments/local").mkdir(parents=True)
    (root / "infra/terraform/environments/local/.terraform.lock.hcl").write_text('provider "hashicorp/kubernetes" {}\n')
    scaleway = root / "infra/terraform/foundations/scaleway-kapsule/.terraform.lock.hcl"
    scaleway.parent.mkdir(parents=True)
    scaleway.write_text('provider "scaleway/scaleway" { version = "2.94.1" }\n')
    _tested_module_argv(root, module)
    return root / ".tmp/check-terraform-test" / module.relative_to(root / "infra/terraform/modules")


def test_a_module_that_requires_scaleway_is_tested_on_the_foundations_provider_pin(tmp_path: Path) -> None:
    module = _module(tmp_path, "storage/z", 'run "plan" {\n  command = plan\n}\n')
    (module / "main.tf").write_text('required_providers { scaleway = { source = "scaleway/scaleway" } }\n')

    lock = (_locked_work_dir(tmp_path, module) / ".terraform.lock.hcl").read_text()

    assert 'version = "2.94.1"' in lock
    assert "hashicorp/kubernetes" in lock


def test_other_modules_are_tested_on_the_local_roots_lock_alone(tmp_path: Path) -> None:
    module = _module(tmp_path, "storage/w", 'run "plan" {\n  command = plan\n}\n')

    lock = (_locked_work_dir(tmp_path, module) / ".terraform.lock.hcl").read_text()

    assert "scaleway" not in lock


@pytest.mark.parametrize(
    ("name", "source"), [("storage/shared", "../shared"), ("security/shared", "../../security/shared")]
)
def test_a_module_that_sources_another_is_tested_next_to_a_copy_of_it(tmp_path: Path, name: str, source: str) -> None:
    sibling = _module(tmp_path, name, 'run "plan" {\n  command = plan\n}\n')
    (sibling / "main.tf").write_text("# the shared rows\n")
    module = _module(tmp_path, "storage/user", 'run "plan" {\n  command = plan\n}\n')
    (module / "main.tf").write_text(f'module "shared" {{\n  source = "{source}"\n}}\n')

    work = _locked_work_dir(tmp_path, module)

    assert (work / source / "main.tf").read_text() == "# the shared rows\n"
