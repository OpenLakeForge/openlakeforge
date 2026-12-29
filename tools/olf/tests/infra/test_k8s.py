import base64
import json
import os
import re
import socket
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from _tooling_support import write_flaky_kubectl

from olf.common.deployment.errors import ToolchainError
from olf.common.tooling.kubectl import Kubectl
from olf.common.tooling.process import ProcessRunner
from olf.infra import k8s

_REAL_WAIT_FOR_SERVICE_READY = k8s.wait_for_service_ready


@pytest.fixture(autouse=True)
def _service_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """The port-forward tests start a fake kubectl; the Ready-pod wait has its own tests at the end."""
    monkeypatch.setattr(k8s, "wait_for_service_ready", Mock())


def test_secret_value_uses_explicit_kube_context(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict]] = []
    encoded = base64.b64encode(b"secret").decode("ascii")
    monkeypatch.setattr(
        k8s,
        "_kubectl",
        lambda args, **kwargs: calls.append((args, kwargs)) or encoded,
    )

    value = k8s.secret_value(
        "seaweedfs-s3-creds",
        "AWS_ACCESS_KEY_ID",
        "lakehouse",
        kube_context="kind-openlakeforge-local",
    )

    assert value == "secret"
    assert calls == [
        (
            [
                "get",
                "secret",
                "seaweedfs-s3-creds",
                "-n",
                "lakehouse",
                "-o",
                "jsonpath={.data.AWS_ACCESS_KEY_ID}",
            ],
            {"capture": True, "kube_context": "kind-openlakeforge-local", "environ": None},
        )
    ]


def test_kubectl_command_uses_environment_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBE_CONTEXT", "aks-openlakeforge-poc")

    assert k8s.kubectl_command(["get", "pods"]) == [
        "kubectl",
        "--context",
        "aks-openlakeforge-poc",
        "get",
        "pods",
    ]


def test_kubectl_command_requires_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KUBE_CONTEXT", raising=False)

    with pytest.raises(k8s.KubectlError, match="KUBE_CONTEXT is required"):
        k8s.kubectl_command(["get", "pods"])


def test_kubectl_get_builds_the_same_argv_as_the_kubectl_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda *_a: "kubectl")
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(k8s.ProcessRunner, "run", run)
    adapter = Kubectl(ProcessRunner(), SimpleNamespace(resolve=lambda _tool: Path("kubectl")))

    k8s._kubectl(["get", "pods", "-n", "lakehouse"], kube_context="kind-x")

    recorded = Mock(return_value=SimpleNamespace(stdout=""))
    monkeypatch.setattr(ProcessRunner, "run", recorded)
    adapter.get("pods", namespace="lakehouse", context="kind-x")
    assert list(run.call_args.args[0]) == list(recorded.call_args.args[0])


def test_port_forward_uses_explicit_kube_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    process = Mock()
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(k8s.ProcessRunner, "popen", popen)
    monkeypatch.setattr(k8s, "_wait_for_port_forward", Mock())
    # Executable resolution is covered by test_toolchain_resolver.py;
    # here only the argv shape matters.
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda: "kubectl")

    with k8s.port_forward(
        "superset",
        8088,
        "lakehouse",
        local_port=18088,
        log_path=str(tmp_path / "port-forward.log"),
        kube_context="kind-openlakeforge-local",
    ) as local_port:
        assert local_port == 18088

    expected = Kubectl(ProcessRunner(), SimpleNamespace(resolve=lambda _tool: Path("kubectl"))).port_forward_argv(
        "svc/superset", ["18088:8088"], namespace="lakehouse", context="kind-openlakeforge-local"
    )
    assert popen.call_args.args[0] == expected
    process.terminate.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=10)


def test_wait_for_port_forward_ignores_the_dead_forwards_line_and_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log_path = tmp_path / "port-forward.log"
    bound = "Forwarding from 127.0.0.1:18088 -> 8088\n"
    relaunched = f"{bound}--- port-forward relaunched ---\n"
    log_path.write_text(relaunched)
    process = Mock()
    process.poll.return_value = None
    waits: list[float] = []

    def sleep(delay: float) -> None:
        waits.append(delay)
        log_path.write_text(relaunched + bound)

    monkeypatch.setattr(k8s.time, "sleep", sleep)

    k8s._wait_for_port_forward(process, 18088, str(log_path))

    assert len(waits) == 1


@pytest.mark.parametrize("taken", ["before the check", "before kubectl binds"])
def test_port_forward_never_uses_another_process_listening_on_the_fixed_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, taken: str
) -> None:
    """A product run was launched on another cluster whose port-forward held the port."""
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        port = other.getsockname()[1]
        process = Mock()
        process.poll.side_effect = [None, 1, 1, 1]  # still dialing the API server, then failed to bind

        def popen(*_args: object, **_kwargs: object) -> Mock:
            assert taken == "before kubectl binds", "kubectl started on a port already in use"
            other.listen()
            return process

        if taken == "before the check":
            other.listen()
        monkeypatch.setattr(k8s.ProcessRunner, "popen", popen)
        monkeypatch.setattr(k8s, "_kubectl_executable", lambda: "kubectl")

        error = "DAGSTER_LOCAL_PORT" if taken == "before the check" else "exited before"
        with pytest.raises(k8s.KubectlError, match=rf"(?s)localhost:{port}.*{error}|{error} localhost:{port}"):
            with k8s.port_forward(
                "dagster-webserver",
                80,
                "olf-prod",
                local_port=port,
                log_path=str(tmp_path / "pf.log"),
                kube_context="ctx",
            ):
                pytest.fail("the forward reached another process")


def test_wait_for_port_forward_reports_an_early_process_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log_path = tmp_path / "port-forward.log"
    log_path.write_text('error: services "missing" not found\n')
    process = Mock()
    process.poll.return_value = 1

    with pytest.raises(k8s.KubectlError, match="services .*missing.*not found"):
        k8s._wait_for_port_forward(process, 18088, str(log_path))


def test_wait_for_port_forward_times_out_and_reports_the_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log_path = tmp_path / "port-forward.log"
    log_path.write_text("still starting\n")
    process = Mock()
    process.poll.return_value = None
    clock = iter((0.0, 0.0, k8s.PORT_FORWARD_READY_TIMEOUT_SECONDS + 0.1))

    monkeypatch.setattr(k8s.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(k8s.time, "sleep", lambda _delay: None)

    with pytest.raises(k8s.KubectlError, match=r"(?s)timed out.*still starting"):
        k8s._wait_for_port_forward(process, 18088, str(log_path))


def test_port_forward_cleans_up_after_readiness_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    process = Mock()
    process.poll.return_value = 0
    monkeypatch.setattr(k8s.ProcessRunner, "popen", Mock(return_value=process))
    monkeypatch.setattr(k8s, "_wait_for_port_forward", Mock(side_effect=k8s.KubectlError("not ready")))
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda: "kubectl")

    with pytest.raises(k8s.KubectlError, match="not ready"):
        with k8s.port_forward(
            "polaris",
            8181,
            "lakehouse",
            log_path=str(tmp_path / "port-forward.log"),
            kube_context="kind-openlakeforge-local",
        ):
            pass

    process.terminate.assert_called_once_with()
    process.wait.assert_called_once_with(timeout=10)


def _job_kubectl(status: str, log: str = ""):
    def fake(args, **_kwargs):
        return {"get": status, "logs": log}.get(args[0], "")

    return fake


_JOB = {"metadata": {"name": "ingest", "namespace": "olf-system"}}


def test_run_job_returns_on_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(k8s, "_kubectl", _job_kubectl("Complete"))
    k8s.run_job(_JOB, timeout_seconds=60)


def test_run_job_raises_promptly_on_failed_with_the_token_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(k8s, "_kubectl", _job_kubectl("Failed", "boom jwt=eyJhbGci.eyJzdWIi.c2ln-_x end"))
    monkeypatch.setattr(k8s.time, "sleep", lambda _s: pytest.fail("kept polling a failed Job"))
    with pytest.raises(k8s.KubectlError) as raised:
        k8s.run_job(_JOB, timeout_seconds=60)
    assert "boom jwt=*** end" in str(raised.value)
    assert "eyJ" not in str(raised.value)


@pytest.mark.parametrize("overwrite", [False, True])
def test_write_secret_sends_credentials_on_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, overwrite: bool
) -> None:
    from types import SimpleNamespace

    from olf.common.tooling.kubectl import Kubectl
    from olf.common.tooling.process import CommandResult

    runner = Mock()
    runner.run.return_value = CommandResult((), 0, "", "", 0.0)
    resolver = Mock()
    resolver.resolve.return_value = tmp_path / "kubectl"
    toolkit = SimpleNamespace(kubectl=Kubectl(runner, resolver))
    monkeypatch.setattr(k8s.Toolkit, "default", lambda: toolkit)
    monkeypatch.setenv("KUBE_CONTEXT", "kind-test")
    monkeypatch.setattr(k8s.tempfile, "NamedTemporaryFile", Mock(side_effect=AssertionError("secret written to disk")))

    k8s.write_secret("bootstrap", "olf-system", {"password": "private-password"}, overwrite=overwrite)

    argv = runner.run.call_args.args[0]
    assert "private-password" not in str(argv)
    assert argv[-2:] == ["-f", "-"]
    assert "--context" in argv and "kind-test" in argv
    assert ("apply" if overwrite else "create") in argv
    manifest = json.loads(runner.run.call_args.kwargs["input_text"])
    assert manifest["metadata"] == {"name": "bootstrap", "namespace": "olf-system"}
    assert manifest["stringData"] == {"password": "private-password"}
    if overwrite:
        assert "--server-side" in argv


@pytest.fixture
def fake_kubectl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A kubectl stand-in: echoes its argv on stdout, `err` on stderr, exits with $FAKE_KUBECTL_RC."""
    script = tmp_path / "kubectl"
    script.write_text('#!/bin/sh\necho "args: $*"\necho err >&2\nexit "${FAKE_KUBECTL_RC:-0}"\n')
    script.chmod(0o755)
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda: str(script))
    return script


def test_kubectl_captures_output_and_raises_with_stderr_on_failure(
    monkeypatch: pytest.MonkeyPatch, fake_kubectl: Path
) -> None:
    assert k8s._kubectl(["logs", "pod"], capture=True, kube_context="ctx") == "args: --context ctx logs pod\n"

    monkeypatch.setenv("FAKE_KUBECTL_RC", "1")
    with pytest.raises(k8s.KubectlError, match=r"--context ctx logs pod failed: err$"):
        k8s._kubectl(["logs", "pod"], capture=True, kube_context="ctx")


def test_kubectl_uncaptured_output_reaches_the_terminal(capfd: pytest.CaptureFixture[str], fake_kubectl: Path) -> None:
    assert k8s._kubectl(["apply", "-f", "x"], kube_context="ctx") == ""

    out, err = capfd.readouterr()
    assert "args: --context ctx apply -f x" in out
    assert "err" in err


@pytest.fixture
def lost_connection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., Path]:
    """Make kubectl fail with the given stderr (once by default); returns the file that holds a line per run."""
    monkeypatch.setenv("KUBE_CONTEXT", "ctx")
    monkeypatch.setattr("olf.common.tooling.retry.time.sleep", lambda _seconds: None)

    def install(stderr: str, *, failures: int = 1) -> Path:
        script, runs = write_flaky_kubectl(tmp_path, stderr=stderr, failures=failures)
        monkeypatch.setattr(k8s, "_kubectl_executable", lambda: str(script))
        return runs

    return install


DIAL_TIMEOUT = "Unable to connect to the server: dial tcp 203.0.113.7:6443: i/o timeout"


def test_a_scale_survives_one_lost_connection(lost_connection: Callable[..., Path]) -> None:
    runs = lost_connection(DIAL_TIMEOUT)

    k8s._kubectl(["scale", "deployment/d", "--replicas=0", "-n", "n"])

    assert runs.read_text().splitlines() == ["--context ctx scale deployment/d --replicas=0 -n n"] * 2


def test_a_lost_connection_that_stays_lost_raises_the_original_message(lost_connection: Callable[..., Path]) -> None:
    lost_connection(DIAL_TIMEOUT, failures=99)

    with pytest.raises(k8s.KubectlError, match=re.escape(DIAL_TIMEOUT)):
        k8s._kubectl(["scale", "deployment/d", "--replicas=0", "-n", "n"])


def test_a_command_in_a_pod_is_run_again_only_when_it_never_started(
    lost_connection: Callable[..., Path], tmp_path: Path
) -> None:
    dump = tmp_path / "dump"
    dump.write_bytes(b"dump")
    runs = lost_connection(DIAL_TIMEOUT)
    k8s.exec_in_pod("p", "n", ["pg_restore"], container="c", stdin_path=dump)
    assert len(runs.read_text().splitlines()) == 2

    runs.unlink()
    lost_connection("error: EOF")
    with pytest.raises(k8s.KubectlError, match="error: EOF"):
        k8s.exec_in_pod("p", "n", ["pg_restore"], container="c", stdin_path=dump)
    assert len(runs.read_text().splitlines()) == 1


@pytest.mark.parametrize("returncode", [0, 1])
def test_exec_succeeds_reflects_the_exit_code(
    monkeypatch: pytest.MonkeyPatch, fake_kubectl: Path, returncode: int
) -> None:
    monkeypatch.setenv("KUBE_CONTEXT", "ctx")
    monkeypatch.setenv("FAKE_KUBECTL_RC", str(returncode))

    assert k8s.exec_succeeds("dep", "ns", ["true"]) is (returncode == 0)


@pytest.fixture
def env_probe_kubectl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    """A `kubectl` on PATH that reports the env it was launched with; the process env carries none of it.

    Returns the mapping a caller passes as `environ=`.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "kubectl"
    script.write_text(
        '#!/bin/sh\necho "args: $* kubeconfig=$KUBECONFIG mode=$OLF_TOOLCHAIN_MODE"\n'
        '[ "$KUBECONFIG" = "/explicit/kubeconfig" ]\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    for name in ("KUBE_CONTEXT", "KUBECONFIG", "OLF_TOOLCHAIN_MODE"):
        monkeypatch.delenv(name, raising=False)
    # Toolchain mode comes from the mapping alone: `host` resolves kubectl from PATH.
    return {"KUBE_CONTEXT": "explicit-ctx", "KUBECONFIG": "/explicit/kubeconfig", "OLF_TOOLCHAIN_MODE": "host"}


def test_kubectl_child_sees_the_explicit_environ(env_probe_kubectl: dict[str, str]) -> None:
    out = k8s._kubectl(["get", "pods"], capture=True, environ=env_probe_kubectl)

    assert out == (
        "args: --context explicit-ctx get pods --request-timeout=60s kubeconfig=/explicit/kubeconfig mode=host\n"
    )


def test_only_a_get_carries_a_request_timeout(fake_kubectl: Path) -> None:
    # A hung API server would otherwise hang every read; a per-request bound on a rollout wait would cut it short.
    assert k8s._kubectl(["get", "pods"], capture=True, kube_context="ctx").endswith(" --request-timeout=60s\n")
    assert k8s._kubectl(["rollout", "status", "deploy/x"], capture=True, kube_context="ctx") == (
        "args: --context ctx rollout status deploy/x\n"
    )


def test_exec_succeeds_and_resource_exists_use_the_explicit_environ(env_probe_kubectl: dict[str, str]) -> None:
    assert k8s.exec_succeeds("dep", "ns", ["true"], environ=env_probe_kubectl)
    assert k8s.resource_exists("pod", "p", "ns", environ=env_probe_kubectl)
    with pytest.raises(k8s.KubectlError, match="KUBE_CONTEXT is required"):
        k8s.exec_succeeds("dep", "ns", ["true"])


@pytest.fixture
def cluster_kubectl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A kubectl that behaves like the real one for `get`: a present object prints a row, a missing one is
    `NotFound` (exit 1) unless `--ignore-not-found`, and an unreachable API server fails every call."""
    script = tmp_path / "kubectl"
    script.write_text(
        "#!/bin/sh\n"
        'if [ -n "$FAKE_UNREACHABLE" ]; then\n'
        '  echo "Unable to connect to the server: dial tcp 127.0.0.1:6443: connect: connection refused" >&2\n'
        "  exit 1\n"
        "fi\n"
        'case " $* " in *" present "*) echo "NAME AGE"; echo "present 1d"; exit 0;; esac\n'
        'case " $* " in *" --ignore-not-found "*) exit 0;; esac\n'
        'echo "Error from server (NotFound): secrets \\"missing\\" not found" >&2\n'
        "exit 1\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda: str(script))
    monkeypatch.setenv("KUBE_CONTEXT", "ctx")
    return script


def test_resource_exists_reports_a_present_and_a_missing_object(cluster_kubectl: Path) -> None:
    assert k8s.resource_exists("secret", "present", "ns") is True
    assert k8s.resource_exists("secret", "missing", "ns") is False


def test_resource_exists_raises_when_kubectl_cannot_answer(
    monkeypatch: pytest.MonkeyPatch, cluster_kubectl: Path
) -> None:
    # Read as "absent", an unreachable cluster made Polaris bootstrap rotate live credentials and the stage
    # isolation check skip its probe.
    monkeypatch.setenv("FAKE_UNREACHABLE", "1")

    with pytest.raises(k8s.KubectlError, match="Unable to connect to the server"):
        k8s.resource_exists("secret", "present", "ns")


def test_port_forward_child_sees_the_explicit_environ(env_probe_kubectl: dict[str, str], tmp_path: Path) -> None:
    log = tmp_path / "pf.log"
    # The probe exits at once, so the failure carries the child's log: the env it saw.
    with pytest.raises(k8s.KubectlError, match="kubeconfig=/explicit/kubeconfig mode=host"):
        with k8s.port_forward("svc", 80, "ns", log_path=str(log), environ=env_probe_kubectl):
            pass


def test_kubectl_executable_honours_the_toolchain_mode_of_the_given_mapping(
    env_probe_kubectl: dict[str, str],
) -> None:
    assert Path(k8s._kubectl_executable(env_probe_kubectl)).name == "kubectl"

    with pytest.raises(ToolchainError, match="unknown value 'bogus'"):
        k8s._kubectl_executable({"OLF_TOOLCHAIN_MODE": "bogus"})


@pytest.mark.parametrize("overwrite", [True, False])
def test_write_secret_child_sees_the_explicit_environ(env_probe_kubectl: dict[str, str], overwrite: bool) -> None:
    # The probe exits non-zero unless the kubectl child received the mapping's KUBECONFIG.
    k8s.write_secret("s", "ns", {"k": "v"}, overwrite=overwrite, environ=env_probe_kubectl)


def test_kubectl_does_not_get_back_a_variable_the_contract_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from olf.infra.deployment.contract_env import ContractEnvironment

    bindir = tmp_path / "bin"
    bindir.mkdir()
    kubectl = bindir / "kubectl"
    # Exits non-zero when the contract-unset variable reaches the child.
    kubectl.write_text('#!/bin/sh\n[ -z "${OLF_OPERATOR_ONLY+x}" ]\n')
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OLF_OPERATOR_ONLY", "from-the-shell")
    environ = {"KUBE_CONTEXT": "ctx", "OLF_TOOLCHAIN_MODE": "host"}
    contract = ContractEnvironment(
        environ=environ,
        namespace="ns",
        kube_context="ctx",
        kubeconfig_path=tmp_path / "kubeconfig",
        stage=None,
        unsets=("OLF_OPERATOR_ONLY",),
    )

    assert k8s.exec_succeeds("dep", "ns", ["true"], environ=contract)
    assert not k8s.exec_succeeds("dep", "ns", ["true"], environ=environ)


def test_exec_to_file_streams_stdout_to_the_file_and_reports_stderr_on_failure(
    monkeypatch: pytest.MonkeyPatch, fake_kubectl: Path, tmp_path: Path
) -> None:
    monkeypatch.setenv("KUBE_CONTEXT", "ctx")
    destination = tmp_path / "out.dump"

    k8s.exec_to_file("postgresql-0", "olf-system", ["pg_dump", "db"], destination, container="postgresql")

    assert (
        destination.read_text() == "args: --context ctx exec postgresql-0 -n olf-system -c postgresql -- pg_dump db\n"
    )

    monkeypatch.setenv("FAKE_KUBECTL_RC", "1")
    with pytest.raises(k8s.KubectlError, match=r"pg_dump failed: err$"):
        k8s.exec_to_file("postgresql-0", "olf-system", ["pg_dump", "db"], destination)


def test_a_deployment_scaled_to_zero_reports_the_replicas_it_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    items = [
        {"metadata": {"name": "up"}, "spec": {"replicas": 2}},
        {"metadata": {"name": "down", "annotations": {k8s.REPLICAS_ANNOTATION: "3"}}, "spec": {"replicas": 0}},
        {"metadata": {"name": "never"}, "spec": {"replicas": 0}},
    ]
    monkeypatch.setattr(k8s, "_kubectl", lambda *_a, **_k: json.dumps({"items": items}))

    assert k8s.deployment_replica_counts("olf-dev") == {"up": 2, "down": 3, "never": 0}


class _FakeDeployment:
    """One Deployment as the API server holds it: replicas, annotations and the pods actually running.

    A scale changes only the desired count. Surplus pods terminate one per `get pods` poll, unless `stuck`;
    `rollout status` returns once the running pods match the desired count.
    """

    def __init__(self, name: str, replicas: int, *, stuck: bool = False, finished: int = 0) -> None:
        self.name, self.replicas, self.pods, self.stuck = name, replicas, replicas, stuck
        self.finished = finished  # completed Job pods that carry the Deployment's labels and never go away
        self.annotations: dict[str, str] = {}

    def kubectl(self, args: list[str], **_: object) -> str:
        if args[0] == "annotate":
            change = args[4]
            if change.endswith("-"):
                self.annotations.pop(change[:-1], None)
            else:
                key, value = change.split("=", 1)
                self.annotations[key] = value
        elif args[0] == "scale":
            self.replicas = int(args[2].removeprefix("--replicas="))
        elif args[:2] == ["rollout", "status"]:
            self.pods = self.replicas
        elif args[:2] == ["get", "pods"]:
            running = "".join(f"pod/{self.name}-{i}\n" for i in range(self.pods))
            if "--field-selector" not in args:
                running += "".join(f"pod/{self.name}-job-{i}\n" for i in range(self.finished))
            if self.pods > self.replicas and not self.stuck:
                self.pods -= 1
            return running
        elif "jsonpath={.spec.selector.matchLabels}" in args:
            return json.dumps({"app": self.name})
        elif args[:2] == ["get", "deployment"]:
            item = {
                "metadata": {"name": self.name, "annotations": self.annotations},
                "spec": {"replicas": self.replicas},
            }
            return json.dumps({"items": [item]})
        return ""


def test_scale_to_zero_returns_only_once_the_pods_are_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = _FakeDeployment("dagster-daemon", 2)
    monkeypatch.setattr(k8s, "_kubectl", daemon.kubectl)

    k8s.scale_deployment("dagster-daemon", "olf-dev", 0, poll_seconds=0)

    assert (daemon.replicas, daemon.pods) == (0, 0)


def test_scale_to_zero_ignores_finished_pods_that_share_the_deployments_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _FakeDeployment("platform-api", 1, finished=1)
    monkeypatch.setattr(k8s, "_kubectl", api.kubectl)

    k8s.scale_deployment("platform-api", "olf-system", 0, timeout_seconds=5, poll_seconds=0)

    assert (api.replicas, api.pods) == (0, 0)


def test_scale_to_zero_fails_when_the_pods_never_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = _FakeDeployment("dagster-daemon", 1, stuck=True)
    monkeypatch.setattr(k8s, "_kubectl", daemon.kubectl)

    with pytest.raises(k8s.KubectlError, match="did not stop"):
        k8s.scale_deployment("dagster-daemon", "olf-dev", 0, timeout_seconds=0, poll_seconds=0)


def test_scale_up_returns_once_the_rollout_has_the_pods_running(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stuck pods would make a wait-for-pods-to-go loop time out at once; a scale-up must wait on the rollout.
    daemon = _FakeDeployment("dagster-daemon", 0, stuck=True)
    monkeypatch.setattr(k8s, "_kubectl", daemon.kubectl)

    k8s.scale_deployment("dagster-daemon", "olf-dev", 1, timeout_seconds=0, poll_seconds=0)

    assert (daemon.replicas, daemon.pods) == (1, 1)


def test_a_deployment_scaled_to_zero_with_remember_still_reports_its_count(monkeypatch: pytest.MonkeyPatch) -> None:
    superset = _FakeDeployment("superset", 2)
    monkeypatch.setattr(k8s, "_kubectl", superset.kubectl)

    k8s.scale_deployment("superset", "olf-dev", 0, remember=2, poll_seconds=0)

    # A rerun after an interruption here reads the count back from the Deployment, not from the caller.
    assert superset.replicas == 0
    assert k8s.deployment_replica_counts("olf-dev") == {"superset": 2}


def test_scaling_back_up_with_remember_zero_drops_the_remembered_count(monkeypatch: pytest.MonkeyPatch) -> None:
    superset = _FakeDeployment("superset", 2)
    monkeypatch.setattr(k8s, "_kubectl", superset.kubectl)
    k8s.scale_deployment("superset", "olf-dev", 0, remember=2, poll_seconds=0)

    k8s.scale_deployment("superset", "olf-dev", 2, remember=0)

    assert superset.replicas == 2
    assert k8s.REPLICAS_ANNOTATION not in superset.annotations
    # Scaled to 0 later by someone else, it no longer reports the count this scale-down remembered.
    superset.replicas = 0
    assert k8s.deployment_replica_counts("olf-dev") == {"superset": 0}


def test_scaling_without_remember_leaves_no_annotation(monkeypatch: pytest.MonkeyPatch) -> None:
    daemon = _FakeDeployment("dagster-daemon", 1)
    monkeypatch.setattr(k8s, "_kubectl", daemon.kubectl)

    k8s.scale_deployment("dagster-daemon", "olf-dev", 0, poll_seconds=0)
    k8s.scale_deployment("dagster-daemon", "olf-dev", 1)

    assert daemon.annotations == {}


class _FakeForwarder:
    """Stands in for `kubectl port-forward`: each launch is a process that stays up until `die()`."""

    def __init__(self) -> None:
        self.processes: list[Mock] = []
        self.listening = False

    def popen(self, *_args: object, **_kwargs: object) -> Mock:
        process = Mock()
        process.poll.side_effect = lambda: None if process in self.alive else 1
        self.processes.append(process)
        self.alive.append(process)
        return process

    alive: list[Mock]

    def die(self) -> None:
        self.alive.clear()


@pytest.fixture
def forwarder(monkeypatch: pytest.MonkeyPatch) -> _FakeForwarder:
    fake = _FakeForwarder()
    fake.alive = []
    monkeypatch.setattr(k8s.ProcessRunner, "popen", lambda _self, *a, **kw: fake.popen(*a, **kw))
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda: "kubectl")
    monkeypatch.setattr(k8s, "_wait_for_port_forward", Mock())
    # The local port accepts exactly while the newest launch is running.
    monkeypatch.setattr(
        k8s.socket,
        "create_connection",
        lambda *_a, **_kw: MagicMock() if fake.alive else (_ for _ in ()).throw(OSError("refused")),
    )
    return fake


def _forward(tmp_path: Path):
    return k8s.supervised_port_forward(
        "dagster-webserver", 80, "lakehouse", local_port=18000, log_path=str(tmp_path / "pf.log"), kube_context="ctx"
    )


def test_revive_leaves_a_healthy_forward_alone(forwarder: _FakeForwarder, tmp_path: Path) -> None:
    with _forward(tmp_path) as handle:
        handle.revive()
    assert len(forwarder.processes) == 1


def test_revive_relaunches_a_forward_whose_process_exited(forwarder: _FakeForwarder, tmp_path: Path) -> None:
    with _forward(tmp_path) as handle:
        forwarder.die()
        handle.revive()
        assert handle.port == 18000
        assert handle.alive()
    assert len(forwarder.processes) == 2
    forwarder.processes[0].terminate.assert_called_once_with()


def test_revive_relaunches_a_forward_whose_process_is_up_but_refuses(
    forwarder: _FakeForwarder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _forward(tmp_path) as handle:
        refusing = iter((OSError("refused"),))

        def create_connection(*_a: object, **_kw: object) -> MagicMock:
            for error in refusing:
                raise error
            return MagicMock()

        monkeypatch.setattr(k8s.socket, "create_connection", create_connection)
        handle.revive()
    assert len(forwarder.processes) == 2


def test_revive_gives_up_with_a_clear_error_after_the_bounded_number_of_attempts(
    forwarder: _FakeForwarder, tmp_path: Path
) -> None:
    (tmp_path / "pf.log").write_text("error: lost connection to pod\n")
    with _forward(tmp_path) as handle:
        for _ in range(k8s.PORT_FORWARD_MAX_REVIVALS):
            forwarder.die()
            handle.revive()
        forwarder.die()
        with pytest.raises(k8s.KubectlError, match=r"lakehouse/dagster-webserver.*died again after 3"):
            handle.revive()
    assert len(forwarder.processes) == 1 + k8s.PORT_FORWARD_MAX_REVIVALS


def _revive_every(
    monkeypatch: pytest.MonkeyPatch,
    forwarder: _FakeForwarder,
    handle: k8s.PortForwardHandle,
    *,
    seconds: float,
    times: int,
) -> None:
    """Kill the forward and revive it `times` times, `seconds` after each other."""
    now = k8s.time.monotonic()
    for drop in range(1, times + 1):
        monkeypatch.setattr(k8s.time, "monotonic", lambda at=now + drop * seconds: at)
        forwarder.die()
        handle.revive(force=True)


def test_unrelated_drops_hours_apart_never_use_up_the_revivals(
    forwarder: _FakeForwarder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    drops = 3 * k8s.PORT_FORWARD_MAX_REVIVALS
    with _forward(tmp_path) as handle:
        _revive_every(monkeypatch, forwarder, handle, seconds=3600, times=drops)
        assert handle.alive()
    assert len(forwarder.processes) == 1 + drops


def test_a_forward_that_dies_after_each_relaunch_gives_up_even_at_the_pace_of_a_slow_poll(
    forwarder: _FakeForwarder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with _forward(tmp_path) as handle:
        # A 30 s readiness wait, two 30 s request timeouts and the 10 s poll delay between one failure and the next.
        with pytest.raises(k8s.KubectlError, match=r"died again after 3"):
            _revive_every(monkeypatch, forwarder, handle, seconds=100, times=k8s.PORT_FORWARD_MAX_REVIVALS + 1)
    assert len(forwarder.processes) == 1 + k8s.PORT_FORWARD_MAX_REVIVALS


def test_a_relaunch_keeps_the_dead_forwards_log_for_the_give_up_error(
    forwarder: _FakeForwarder, tmp_path: Path
) -> None:
    log = tmp_path / "pf.log"
    with _forward(tmp_path) as handle:
        log.write_text("error: lost connection to pod\n")
        forwarder.die()
        handle.revive()
    text = log.read_text()
    assert "lost connection to pod" in text
    assert "relaunched" in text


def _slices(*endpoints: dict[str, object]) -> str:
    return json.dumps({"items": [{"endpoints": list(endpoints)}]})


def test_wait_for_service_ready_returns_once_an_endpoint_is_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    pending = {"addresses": ["10.0.0.1"], "conditions": {"ready": False}}
    answers = iter(
        [
            json.dumps({"items": []}),  # the Service has no slice yet
            _slices(pending),  # its pod is still Pending
            _slices(pending, {"addresses": ["10.0.0.2"]}),  # a second pod is Ready
        ]
    )
    calls: list[list[str]] = []

    def kubectl(args: list[str], **_kw: object) -> str:
        calls.append(args)
        return next(answers)

    monkeypatch.setattr(k8s, "_kubectl", kubectl)
    monkeypatch.setattr(k8s.time, "sleep", lambda _s: None)

    _REAL_WAIT_FOR_SERVICE_READY("dagster-webserver", "olf-prod")

    assert len(calls) == 3
    assert "kubernetes.io/service-name=dagster-webserver" in calls[0]
    assert calls[0][calls[0].index("-n") + 1] == "olf-prod"


def test_wait_for_service_ready_fails_when_no_pod_becomes_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([0.0, 1.0, 2.0, 99.0])
    pending = _slices({"addresses": ["10.0.0.1"], "conditions": {"ready": False}})
    monkeypatch.setattr(k8s, "_kubectl", lambda *_a, **_k: pending)
    monkeypatch.setattr(k8s.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(k8s.time, "sleep", lambda _s: None)

    with pytest.raises(k8s.KubectlError, match="no Ready pod backs Service olf-prod/dagster-webserver after 10s"):
        _REAL_WAIT_FOR_SERVICE_READY("dagster-webserver", "olf-prod", timeout_seconds=10)


def _forward_once_slices_answer(monkeypatch: pytest.MonkeyPatch, answers: list[str], clock: list[float]) -> list[int]:
    """Drive the real readiness wait through `port_forward`: kubectl answers `answers` in turn (the last one
    repeats), and `launched` records how many answers were read when kubectl port-forward started."""
    read: list[str] = []
    launched: list[int] = []
    process = Mock()
    process.poll.return_value = None
    ticks = iter(clock)

    def kubectl(args: list[str], **_kw: object) -> str:
        assert args[:2] == ["get", "endpointslices"], args
        read.append(answers[min(len(read), len(answers) - 1)])
        return read[-1]

    monkeypatch.setattr(k8s, "wait_for_service_ready", _REAL_WAIT_FOR_SERVICE_READY)
    monkeypatch.setattr(k8s, "_kubectl", kubectl)
    monkeypatch.setattr(k8s.time, "sleep", lambda _s: None)
    monkeypatch.setattr(k8s.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(k8s.ProcessRunner, "popen", lambda *_a, **_k: launched.append(len(read)) or process)
    monkeypatch.setattr(k8s, "_wait_for_port_forward", Mock())
    monkeypatch.setattr(k8s, "_kubectl_executable", lambda: "kubectl")
    return launched


def test_port_forward_starts_only_once_a_pod_behind_the_service_is_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pending = _slices({"addresses": ["10.0.0.1"], "conditions": {"ready": False}})
    ready = _slices({"addresses": ["10.0.0.1"], "conditions": {"ready": True}})
    launched = _forward_once_slices_answer(monkeypatch, [pending, pending, ready], [0.0] * 10)

    with k8s.port_forward("dagster-webserver", 80, "olf-prod", log_path=str(tmp_path / "pf.log"), kube_context="ctx"):
        pass

    # Two Pending answers, then Ready: kubectl port-forward started after the third read, not before.
    assert launched == [3]


def test_port_forward_never_starts_when_no_pod_becomes_ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pending = _slices({"addresses": ["10.0.0.1"], "conditions": {"ready": False}})
    launched = _forward_once_slices_answer(monkeypatch, [pending], [0.0, 1.0, 10_000.0])

    with pytest.raises(k8s.KubectlError, match="no Ready pod backs Service olf-prod/dagster-webserver"):
        with k8s.port_forward("dagster-webserver", 80, "olf-prod", log_path=str(tmp_path / "pf.log")):
            pass

    assert launched == []


def test_forced_revive_relaunches_a_forward_that_still_accepts_connections(
    forwarder: _FakeForwarder, tmp_path: Path
) -> None:
    with _forward(tmp_path) as handle:
        assert handle.alive()
        handle.revive(force=True)
        assert handle.alive()
    assert len(forwarder.processes) == 2
    forwarder.processes[0].terminate.assert_called_once_with()


def test_forced_revivals_count_against_the_cap(forwarder: _FakeForwarder, tmp_path: Path) -> None:
    with _forward(tmp_path) as handle:
        for _ in range(k8s.PORT_FORWARD_MAX_REVIVALS):
            handle.revive(force=True)
        with pytest.raises(k8s.KubectlError, match=r"died again after 3"):
            handle.revive(force=True)
    assert len(forwarder.processes) == 1 + k8s.PORT_FORWARD_MAX_REVIVALS


def test_a_failed_relaunch_is_not_retryable_once_another_process_holds_the_port(tmp_path: Path) -> None:
    """The next request would reach that process, which may be a forward to another cluster."""
    log = tmp_path / "pf.log"
    with socket.create_server(("127.0.0.1", 0)) as other:
        port = other.getsockname()[1]
        exited = Mock()
        exited.poll.return_value = 1
        handle = k8s.PortForwardHandle(lambda: exited, port, str(log), label="olf-dev/dagster")
        with pytest.raises(k8s.KubectlError, match="already in use") as raised:
            handle.revive(force=True)
    assert not isinstance(raised.value, k8s.PortForwardRelaunchError)


def test_failed_relaunches_stay_in_a_row_however_long_apart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    exited = Mock()
    exited.poll.return_value = 1
    handle = k8s.PortForwardHandle(lambda: exited, k8s._free_local_port(), str(tmp_path / "pf.log"), label="olf-dev/x")
    now = k8s.time.monotonic()
    for attempt in range(1, k8s.PORT_FORWARD_MAX_REVIVALS + 2):
        monkeypatch.setattr(k8s.time, "monotonic", lambda at=now + attempt * 3600: at)
        if attempt > k8s.PORT_FORWARD_MAX_REVIVALS:
            with pytest.raises(k8s.KubectlError, match=r"died again after 3"):
                handle.revive(force=True)
        else:
            with pytest.raises(k8s.PortForwardRelaunchError):
                handle.revive(force=True)
