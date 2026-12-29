"""Thin kubectl adapter: primitives only, no cleanup/import lifecycle logic.

Every cluster-scoped call takes `context`/`kubeconfig`/`namespace` explicitly
so behavior never depends on the caller's ambient kubectl context.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from olf.common import log
from olf.common.deployment.errors import CommandExecutionError, ToolingError
from olf.common.tooling.process import CommandResult, ProcessRunner
from olf.common.tooling.resolver import ExecutableResolver
from olf.common.tooling.retry import RetryPolicy

# kubectl's own default is no limit, so a `get` an unresponsive API server never answers hangs the command. Applied
# to `get` alone: on `wait`, `rollout status`, `logs -f`, `exec` or `port-forward` the bound would cut off a stream
# that is meant to stay open.
READ_REQUEST_TIMEOUT = "60s"

CONNECTION_RETRY = RetryPolicy(max_attempts=3, delay_seconds=2.0)
# The three failures that come before kubectl has a connection to send a request on.
_NOT_CONNECTED = re.compile(
    r"dial tcp .*(i/o timeout|connection refused)|TLS handshake timeout|^The connection to the server \S+ was refused"
)
# The API answered; the connection it reports as failed is its own, to a webhook or a kubelet.
_ANSWERED = re.compile(r"^Error from server|error dialing backend")


def retry_if_never_sent(exc: CommandExecutionError, attempt: int) -> bool:
    """Whether kubectl failed before its request left this machine, so that running it again cannot repeat a change.

    Only the last line of stderr is kubectl's own verdict: a command that ran in a pod may print a connection error
    of its own, and kubectl then ends with "command terminated with exit code". Output on stdout means part of the
    work was done, except for `cluster-info`, which prints a hint there when it fails.
    """
    verdict = (exc.stderr.strip().splitlines() or [""])[-1]
    if _ANSWERED.search(verdict) or not _NOT_CONNECTED.search(verdict):
        return False
    if exc.stdout.strip() and "cluster-info" not in exc.argv:
        return False
    if attempt < CONNECTION_RETRY.max_attempts:
        delay = CONNECTION_RETRY.delay_for_attempt(attempt)
        log.warn(f"no connection to the Kubernetes API ({verdict}); trying again in {delay:g}s...")
    return True


class KubeContextUnreachableError(ToolingError):
    def __init__(self, context: str, *, reason: str) -> None:
        self.context = context
        self.reason = reason
        super().__init__(f"Kubernetes context '{context}' is not reachable: {reason}")


class Kubectl:
    def __init__(self, runner: ProcessRunner, resolver: ExecutableResolver) -> None:
        self._runner = runner
        self._resolver = resolver

    def _executable(self) -> Path:
        return self._resolver.resolve("kubectl")

    def argv(self, args: Sequence[str], *, context: str | None = None, read_timeout: str | None = None) -> list[str]:
        """The full kubectl argv: resolved executable, `--context`, then `args`.

        `read_timeout` adds `--request-timeout` to a `get` (and only a `get`; see `READ_REQUEST_TIMEOUT`). The one
        place kubectl argv is built, for `_run` and for callers that own the process (`olf.infra.k8s._kubectl`).
        """
        argv = [str(self._executable())]
        if context is not None:
            argv += ["--context", context]
        argv.extend(args)
        if read_timeout is not None and args and args[0] == "get":
            argv.append(f"--request-timeout={read_timeout}")
        return argv

    def _run(
        self,
        args: Sequence[str],
        *,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        timeout_seconds: float | None = None,
        input_text: str | None = None,
        read_timeout: str | None = None,
    ) -> CommandResult:
        argv = self.argv(args, context=context, read_timeout=read_timeout)

        merged_env: dict[str, str] = dict(env or {})
        if kubeconfig is not None:
            merged_env["KUBECONFIG"] = str(kubeconfig)

        return self._runner.run(
            argv,
            env=merged_env or None,
            check=check,
            timeout_seconds=timeout_seconds,
            retry_policy=CONNECTION_RETRY,
            retry_if=retry_if_never_sent,
            input_text=input_text,
        )

    def create_from_manifest(
        self,
        manifest: str,
        *,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """`kubectl create -f -`: the manifest travels on stdin, so a Secret's data never appears in argv."""
        return self._run(["create", "-f", "-"], context=context, kubeconfig=kubeconfig, env=env, input_text=manifest)

    def apply_from_manifest(
        self,
        manifest: str,
        *,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """`kubectl apply --server-side -f -`: create or replace from stdin. Server-side apply keeps a Secret's
        data out of the last-applied annotation that client-side apply would write."""
        return self._run(
            ["apply", "--server-side", "--force-conflicts", "-f", "-"],
            context=context,
            kubeconfig=kubeconfig,
            env=env,
            input_text=manifest,
        )

    def config_get_contexts(
        self,
        *,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> list[str]:
        result = self._run(["config", "get-contexts", "-o", "name"], kubeconfig=kubeconfig, env=env)
        return [line for line in result.stdout.splitlines() if line]

    def cluster_info(
        self,
        *,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> CommandResult:
        return self._run(["cluster-info"], context=context, kubeconfig=kubeconfig, env=env, check=check)

    def get(
        self,
        resource: str,
        *,
        name: str | None = None,
        namespace: str | None = None,
        context: str | None = None,
        kubeconfig: Path | None = None,
        output: str | None = None,
        extra_args: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
        check: bool = True,
        request_timeout: str | None = READ_REQUEST_TIMEOUT,
    ) -> CommandResult:
        args = ["get", resource]
        if name is not None:
            args.append(name)
        if namespace is not None:
            args += ["-n", namespace]
        if output is not None:
            args += ["-o", output]
        args.extend(extra_args)
        return self._run(
            args, context=context, kubeconfig=kubeconfig, env=env, check=check, read_timeout=request_timeout
        )

    def auth_can_i(
        self,
        verb: str,
        resource: str,
        *,
        namespace: str,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> bool:
        # `can-i` exits 1 on "no"; the answer, not the exit code, is the result.
        result = self._run(
            ["auth", "can-i", verb, resource, "-n", namespace],
            context=context,
            kubeconfig=kubeconfig,
            env=env,
            check=False,
        )
        words = result.stdout.split()
        # An API or auth error prints no answer; reading that as "no" would send the operator to fix RBAC.
        if not words or words[0] not in ("yes", "no"):
            raise ToolingError(
                f"kubectl auth can-i {verb} {resource} gave no answer: {(result.stderr or result.stdout).strip()!r}"
            )
        return words[0] == "yes"

    def delete(
        self,
        resource: str,
        name: str,
        *,
        namespace: str | None = None,
        context: str | None = None,
        kubeconfig: Path | None = None,
        ignore_not_found: bool = True,
        extra_args: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = ["delete", resource, name]
        if namespace is not None:
            args += ["-n", namespace]
        if ignore_not_found:
            args.append("--ignore-not-found")
        args.extend(extra_args)
        return self._run(args, context=context, kubeconfig=kubeconfig, env=env)

    def logs(
        self,
        resource: str,
        *,
        namespace: str,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> CommandResult:
        return self._run(
            ["logs", resource, "-n", namespace], context=context, kubeconfig=kubeconfig, env=env, check=check
        )

    def exec(
        self,
        pod: str,
        command: Sequence[str],
        *,
        namespace: str,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        return self._run(
            ["exec", pod, "-n", namespace, "--", *command], context=context, kubeconfig=kubeconfig, env=env
        )

    def patch(
        self,
        resource: str,
        name: str,
        patch: str,
        *,
        namespace: str | None = None,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """JSON merge patch."""
        args = ["patch", resource, name, "--type", "merge", "-p", patch]
        if namespace is not None:
            args += ["-n", namespace]
        return self._run(args, context=context, kubeconfig=kubeconfig, env=env)

    def certificate_approve(
        self,
        name: str,
        *,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        return self._run(["certificate", "approve", name], context=context, kubeconfig=kubeconfig, env=env)

    def rollout_status(
        self,
        resource: str,
        *,
        namespace: str | None = None,
        context: str | None = None,
        kubeconfig: Path | None = None,
        timeout: str | None = None,
        selector: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = ["rollout", "status", resource]
        if namespace is not None:
            args += ["-n", namespace]
        if selector is not None:
            args += ["-l", selector]
        if timeout is not None:
            args += ["--timeout", timeout]
        return self._run(args, context=context, kubeconfig=kubeconfig, env=env)

    def rollout_restart(
        self,
        resource: str,
        *,
        namespace: str,
        selector: str | None = None,
        context: str | None = None,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        args = ["rollout", "restart", resource, "-n", namespace]
        if selector is not None:
            args += ["-l", selector]
        return self._run(args, context=context, kubeconfig=kubeconfig, env=env)

    def wait(
        self,
        resource: str,
        *,
        for_condition: str,
        namespace: str | None = None,
        context: str | None = None,
        kubeconfig: Path | None = None,
        timeout: str | None = None,
        selector: str | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> CommandResult:
        args = ["wait", resource, f"--for={for_condition}"]
        if namespace is not None:
            args += ["-n", namespace]
        if selector is not None:
            args += ["-l", selector]
        if timeout is not None:
            args += ["--timeout", timeout]
        return self._run(args, context=context, kubeconfig=kubeconfig, env=env, check=check)

    def config_user(
        self, *, context: str, kubeconfig: Path | None = None, env: Mapping[str, str] | None = None
    ) -> CommandResult:
        """The kubeconfig user behind `context`."""
        jsonpath = "jsonpath={.contexts[0].context.user}"
        args = ["config", "view", "--minify", "-o", jsonpath]
        return self._run(args, context=context, kubeconfig=kubeconfig, env=env)

    def exec_shell_argv(self, resource: str, *, namespace: str, context: str) -> list[str]:
        """An interactive `sh` in the resource's pod, for a caller that owns the process."""
        argv = [str(self._executable()), "--context", context, "exec", "-it", resource, "-n", namespace, "--", "sh"]
        return argv

    def port_forward_argv(
        self,
        resource: str,
        ports: Sequence[str],
        *,
        namespace: str | None = None,
        context: str | None = None,
    ) -> list[str]:
        """Build the full `kubectl [--context ...] port-forward ...` argv.

        For callers that need a long-lived, backgrounded child process (see
        `olf.infra.deployment.portforward.PortForwardSupervisor` and
        `olf.infra.k8s.supervised_port_forward`) and so own the `popen` themselves.
        """
        argv = [str(self._executable())]
        if context is not None:
            argv += ["--context", context]
        # Loopback only: a quickstart has no authentication in front of these services.
        argv += ["port-forward", resource, *ports, "--address", "127.0.0.1"]
        if namespace is not None:
            argv += ["-n", namespace]
        return argv

    def require_context_reachable(
        self,
        context: str,
        *,
        kubeconfig: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        contexts = self.config_get_contexts(kubeconfig=kubeconfig, env=env)
        if context not in contexts:
            raise KubeContextUnreachableError(
                context,
                reason=f"absent from kubeconfig {kubeconfig if kubeconfig is not None else '(default)'}",
            )
        try:
            self.cluster_info(context=context, kubeconfig=kubeconfig, env=env)
        except CommandExecutionError as exc:
            raise KubeContextUnreachableError(context, reason=str(exc)) from exc
