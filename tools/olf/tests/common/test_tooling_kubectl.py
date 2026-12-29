from __future__ import annotations

from pathlib import Path

import pytest
from _tooling_support import RecordingRunner, write_flaky_kubectl

from olf.common.deployment.errors import CommandExecutionError
from olf.common.tooling.kubectl import KubeContextUnreachableError, Kubectl
from olf.common.tooling.process import CommandResult, ProcessRunner
from olf.common.tooling.resolver import PathExecutableResolver


def _kubectl(result: CommandResult | None = None) -> tuple[Kubectl, RecordingRunner]:
    runner = RecordingRunner(result)
    resolver = PathExecutableResolver(overrides={"kubectl": Path("kubectl")})
    return Kubectl(runner, resolver), runner


def test_get_builds_exact_argv() -> None:
    kubectl, runner = _kubectl()

    kubectl.get("pods", namespace="lakehouse", context="kind-openlakeforge-local")

    assert runner.last_call.argv == [
        "kubectl",
        "--context",
        "kind-openlakeforge-local",
        "get",
        "pods",
        "-n",
        "lakehouse",
        "--request-timeout=60s",
    ]


def test_argv_applies_read_timeout_to_a_tuple_get() -> None:
    kubectl, _ = _kubectl()

    assert kubectl.argv(("get", "pods"), read_timeout="60s") == ["kubectl", "get", "pods", "--request-timeout=60s"]


def test_get_with_name_and_output() -> None:
    kubectl, runner = _kubectl()

    kubectl.get("secret", name="polaris-credentials", namespace="lakehouse", output="json")

    assert runner.last_call.argv == [
        "kubectl",
        "get",
        "secret",
        "polaris-credentials",
        "-n",
        "lakehouse",
        "-o",
        "json",
        "--request-timeout=60s",
    ]


def test_long_running_calls_carry_no_request_timeout() -> None:
    # A per-request bound would cut a rollout wait or a port-forward stream short, not just a hung read.
    kubectl, runner = _kubectl()

    kubectl.rollout_status("deployment/trino", namespace="olf-dev", timeout="10m")
    kubectl.wait("pod/trino-0", for_condition="condition=Ready", namespace="olf-dev", timeout="5m")

    assert all(not arg.startswith("--request-timeout") for call in runner.calls for arg in call.argv)


def test_kubeconfig_is_passed_via_scoped_environment_not_argv() -> None:
    kubectl, runner = _kubectl()
    kubeconfig = Path("/repo/.tmp/kubeconfigs/local.yaml")

    kubectl.cluster_info(context="kind-openlakeforge-local", kubeconfig=kubeconfig)

    assert "--kubeconfig" not in runner.last_call.argv
    assert runner.last_call.kwargs["env"] == {"KUBECONFIG": str(kubeconfig)}


def test_delete_defaults_to_ignore_not_found() -> None:
    kubectl, runner = _kubectl()

    kubectl.delete("job", "polaris-bootstrap-abc123", namespace="lakehouse")

    assert runner.last_call.argv == [
        "kubectl",
        "delete",
        "job",
        "polaris-bootstrap-abc123",
        "-n",
        "lakehouse",
        "--ignore-not-found",
    ]


def test_delete_forwards_extra_args() -> None:
    kubectl, runner = _kubectl()

    kubectl.delete("job", "superset-init-db", namespace="lakehouse", extra_args=["--wait=true"])

    assert runner.last_call.argv == [
        "kubectl",
        "delete",
        "job",
        "superset-init-db",
        "-n",
        "lakehouse",
        "--ignore-not-found",
        "--wait=true",
    ]


def test_port_forward_argv_builds_exact_argv() -> None:
    kubectl, _runner = _kubectl()

    argv = kubectl.port_forward_argv(
        "svc/trino", ["8080:8080"], namespace="lakehouse", context="kind-openlakeforge-local"
    )

    assert argv == [
        "kubectl",
        "--context",
        "kind-openlakeforge-local",
        "port-forward",
        "svc/trino",
        "8080:8080",
        "--address",
        "127.0.0.1",
        "-n",
        "lakehouse",
    ]


def test_port_forward_argv_omits_context_when_absent() -> None:
    kubectl, _runner = _kubectl()

    argv = kubectl.port_forward_argv("pod/dagster-webserver-abc", ["3000:80"])

    assert "--context" not in argv


def test_config_get_contexts_parses_output_lines() -> None:
    kubectl, _runner = _kubectl(
        CommandResult(
            argv=(),
            returncode=0,
            stdout="kind-openlakeforge-local\neks-openlakeforge-poc\n",
            stderr="",
            duration_seconds=0.0,
        )
    )

    contexts = kubectl.config_get_contexts()

    assert contexts == ["kind-openlakeforge-local", "eks-openlakeforge-poc"]


def test_require_context_reachable_succeeds_when_present_and_reachable() -> None:
    kubectl, runner = _kubectl(
        CommandResult(argv=(), returncode=0, stdout="kind-openlakeforge-local\n", stderr="", duration_seconds=0.0)
    )

    kubectl.require_context_reachable("kind-openlakeforge-local")

    assert len(runner.calls) == 2  # config get-contexts, then cluster-info


def test_require_context_reachable_raises_when_context_absent() -> None:
    kubectl, _runner = _kubectl(
        CommandResult(argv=(), returncode=0, stdout="some-other-context\n", stderr="", duration_seconds=0.0)
    )

    with pytest.raises(KubeContextUnreachableError):
        kubectl.require_context_reachable("kind-openlakeforge-local")


def test_require_context_reachable_raises_when_cluster_info_fails() -> None:
    from _tooling_support import RecordedCall

    class FlakyRunner(RecordingRunner):
        def run(self, command, **kwargs):  # type: ignore[override]
            argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            if "cluster-info" in argv:
                raise CommandExecutionError(argv, 1, stderr="connection refused")
            return CommandResult(
                argv=tuple(argv), returncode=0, stdout="kind-openlakeforge-local\n", stderr="", duration_seconds=0.0
            )

    runner = FlakyRunner()
    resolver = PathExecutableResolver(overrides={"kubectl": Path("kubectl")})
    kubectl = Kubectl(runner, resolver)

    with pytest.raises(KubeContextUnreachableError):
        kubectl.require_context_reachable("kind-openlakeforge-local")


# As the pinned kubectl (1.31.4) prints them, discovery noise included.
DIAL_TIMEOUT = "Unable to connect to the server: dial tcp 203.0.113.7:6443: i/o timeout\n"
REFUSED = (
    'E1228 20:00:00.000000    4242 memcache.go:265] "Unhandled Error" err="no API group list"\n'
    "The connection to the server 203.0.113.7:6443 was refused - did you specify the right host or port?\n"
)
WRITE_REFUSED = (
    'error: failed to patch: Patch "https://203.0.113.7:6443/apis/apps/v1/namespaces/n/deployments/d": '
    "dial tcp 203.0.113.7:6443: connect: connection refused\n"
)
TLS_TIMEOUT = "Unable to connect to the server: net/http: TLS handshake timeout\n"


def _flaky(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, stderr: str, stdout: str = "", failures: int = 99
) -> tuple[Kubectl, Path]:
    monkeypatch.setattr("olf.common.tooling.retry.time.sleep", lambda _seconds: None)
    script, runs = write_flaky_kubectl(tmp_path, stderr=stderr, stdout=stdout, failures=failures)
    return Kubectl(ProcessRunner(), PathExecutableResolver(overrides={"kubectl": script})), runs


@pytest.mark.parametrize("stderr", [DIAL_TIMEOUT, REFUSED, WRITE_REFUSED, TLS_TIMEOUT])
def test_a_change_that_never_reached_the_api_is_sent_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], stderr: str
) -> None:
    kubectl, runs = _flaky(monkeypatch, tmp_path, stderr=stderr, failures=1)

    assert kubectl.patch("deployment", "d", "{}", namespace="n").stdout == "done\n"

    assert len(runs.read_text().splitlines()) == 2
    captured = capsys.readouterr()
    assert stderr.splitlines()[-1] in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    "stderr",
    [
        "error: EOF\n",
        "Unable to connect to the server: read tcp 10.0.0.2:5000->203.0.113.7:6443: i/o timeout\n",
        "Unable to connect to the server: net/http: request canceled (Client.Timeout exceeded)\n",
        'Error from server (InternalError): failed calling webhook "w": failed to call webhook: '
        'Post "https://w.n.svc:443/mutate": dial tcp 10.0.0.9:443: connect: connection refused\n',
        "error: unable to upgrade connection: error dialing backend: dial tcp 10.0.0.5:10250: i/o timeout\n",
        "dial tcp 10.0.0.9:5432: connect: connection refused\ncommand terminated with exit code 1\n",
        "",
    ],
)
def test_a_request_the_api_may_have_seen_is_not_sent_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stderr: str
) -> None:
    kubectl, runs = _flaky(monkeypatch, tmp_path, stderr=stderr)

    with pytest.raises(CommandExecutionError):
        kubectl.exec("p", ["true"], namespace="n")

    assert len(runs.read_text().splitlines()) == 1


def test_a_command_that_changed_something_before_it_lost_the_connection_is_not_run_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kubectl, runs = _flaky(monkeypatch, tmp_path, stderr=WRITE_REFUSED, stdout="deployment.apps/a restarted\n")

    with pytest.raises(CommandExecutionError):
        kubectl.rollout_restart("deployment", namespace="n", selector="a=b")

    assert len(runs.read_text().splitlines()) == 1


def test_cluster_info_is_tried_again_despite_the_hint_it_prints_on_stdout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hint = "\nTo further debug and diagnose cluster problems, use 'kubectl cluster-info dump'.\n"
    kubectl, runs = _flaky(monkeypatch, tmp_path, stderr=DIAL_TIMEOUT, stdout=hint, failures=1)

    assert kubectl.cluster_info().ok
    assert len(runs.read_text().splitlines()) == 2


def test_kubectl_gives_up_with_the_original_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kubectl, runs = _flaky(monkeypatch, tmp_path, stderr=DIAL_TIMEOUT)

    with pytest.raises(CommandExecutionError) as excinfo:
        kubectl.delete("secret", "s", namespace="n")

    assert excinfo.value.stderr == DIAL_TIMEOUT
    assert len(runs.read_text().splitlines()) == 3


def test_an_unchecked_read_is_tried_again_and_then_returns_the_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kubectl, runs = _flaky(monkeypatch, tmp_path, stderr=DIAL_TIMEOUT)

    result = kubectl.get("namespace", name="n", check=False)

    assert (result.ok, result.stderr) == (False, DIAL_TIMEOUT)
    assert len(runs.read_text().splitlines()) == 3
