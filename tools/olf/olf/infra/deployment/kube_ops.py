"""Provider-neutral Kubernetes/Terraform reconciliation helpers.

Kept out of `olf.common.deployment.local` so the AWS/Azure
providers can reuse it verbatim for platform orchestration.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from olf.common import log
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.tooling.kubectl import READ_REQUEST_TIMEOUT, Kubectl
from olf.common.tooling.terraform import Terraform

if TYPE_CHECKING:
    from olf.common.deployment.context import DeploymentContext


def managed_namespaces(
    kubectl: Kubectl,
    *,
    profile_name: str,
    context: str,
    kubeconfig: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Namespaces in the cluster labelled as belonging to this deployment.

    A resolved topology only describes the stages that are enabled *now*, so
    it cannot see a stage that was deployed and has since been disabled: its
    namespace is still there, with no Terraform state left to remove it. Both
    teardown and the foundation guard need what is actually in the cluster,
    not what the profile currently names. The profile label keeps this from
    reaching another deployment sharing the cluster.

    A label query that matches nothing succeeds and returns no names, so any
    failure here is a real one -- an unreachable API server, a denied list --
    and propagates. Reading it as "none found" would let both callers act on
    the current topology alone and report success.
    """
    result = kubectl.get(
        "namespace",
        context=context,
        kubeconfig=kubeconfig,
        output=r'jsonpath={range .items[*]}{.metadata.name}{"\n"}{end}',
        extra_args=("-l", f"openlakeforge.io/managed-by=openlakeforge,openlakeforge.io/profile={profile_name}"),
        env=env,
        check=False,
    )
    if not result.ok:
        detail = (result.stderr or result.stdout).strip()
        raise DeploymentPreconditionError(
            f"could not list the namespaces labelled as belonging to profile '{profile_name}': "
            f"{detail or 'kubectl returned a non-zero status'}. Whether a stage that is no longer in the "
            "profile is still deployed cannot be determined; restore access to the cluster and re-run."
        )
    return tuple(name.strip() for name in result.stdout.splitlines() if name.strip())


def namespace_exists(
    kubectl: Kubectl,
    namespace: str,
    *,
    context: str,
    kubeconfig: Path,
    env: Mapping[str, str] | None = None,
    request_timeout: str | None = READ_REQUEST_TIMEOUT,
    strict: bool = False,
) -> bool:
    """`strict`: only NotFound means absent; any other failure raises, for a caller that must not read an outage as
    "absent" and go on to adopt or delete a namespace."""
    result = kubectl.get(
        "namespace",
        name=namespace,
        context=context,
        kubeconfig=kubeconfig,
        env=env,
        check=False,
        request_timeout=request_timeout,
    )
    if strict and not result.ok and "NotFound" not in result.stderr:
        raise DeploymentPreconditionError(
            f"could not read namespace '{namespace}': {(result.stderr or result.stdout).strip() or 'kubectl failed'}"
        )
    return result.ok


def ensure_shared_namespace(kubectl: Kubectl, deployment: DeploymentContext, **kube: Any) -> None:
    """Make the shared namespace when absent, with the labels Terraform sets, so the platform apply adopts it and
    changes nothing. For what a cloud deploy needs in it before the platform."""
    if namespace_exists(kubectl, deployment.shared_namespace, **kube):
        return
    labels = {
        "openlakeforge.io/managed-by": "openlakeforge",
        "openlakeforge.io/profile": deployment.topology.profile_name,
        "openlakeforge.io/scope": "shared",
    }
    metadata = {"name": deployment.shared_namespace, "labels": labels}
    kubectl.apply_from_manifest(
        json.dumps({"apiVersion": "v1", "kind": "Namespace", "metadata": metadata}), **kube
    )


def jobs_with_prefix(
    kubectl: Kubectl,
    prefix: str,
    *,
    namespace: str,
    context: str,
    kubeconfig: Path,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    result = kubectl.get(
        "jobs", namespace=namespace, context=context, kubeconfig=kubeconfig, output="name", env=env, check=False
    )
    names = [line.removeprefix("job.batch/") for line in result.stdout.splitlines() if line]
    return [name for name in names if name.startswith(prefix)]


def cleanup_failed_jobs_by_prefix(
    kubectl: Kubectl,
    prefix: str,
    *,
    namespace: str,
    context: str,
    kubeconfig: Path,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    deleted: list[str] = []
    for job in jobs_with_prefix(kubectl, prefix, namespace=namespace, context=context, kubeconfig=kubeconfig, env=env):
        result = kubectl.get(
            "job",
            name=job,
            namespace=namespace,
            context=context,
            kubeconfig=kubeconfig,
            output="jsonpath={.status.failed}",
            env=env,
            check=False,
        )
        failed = result.stdout.strip()
        if failed and failed != "0":
            kubectl.delete("job", job, namespace=namespace, context=context, kubeconfig=kubeconfig, env=env)
            deleted.append(job)
    return deleted


# What `terraform state show` prints for an address the state lacks, and for a state that does not exist.
_NOT_IN_STATE = ("No instance found for the given address", "No state file was found")


def state_has_resource(
    terraform: Terraform,
    terraform_dir: Path,
    resource_addr: str,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    result = terraform.state_show(terraform_dir, resource_addr, env=env, check=False)
    if result.ok:
        return True
    # Only these two say the address is absent. Any other failure (a state Terraform cannot parse or lock) says
    # nothing about it, and callers delete or import what they believe is missing.
    if any(answer in result.stderr for answer in _NOT_IN_STATE):
        return False
    raise CommandExecutionError(result.argv, result.returncode, stdout=result.stdout, stderr=result.stderr)


def import_namespace_if_missing_in_state(
    terraform: Terraform,
    kubectl: Kubectl,
    *,
    terraform_dir: Path,
    resource_addr: str,
    namespace: str,
    var_files: Sequence[Path | str] = (),
    variables: Mapping[str, str] | None = None,
    context: str,
    kubeconfig: Path,
    env: Mapping[str, str] | None = None,
) -> bool:
    if state_has_resource(terraform, terraform_dir, resource_addr, env=env):
        return False
    if not namespace_exists(kubectl, namespace, context=context, kubeconfig=kubeconfig, env=env):
        return False

    log.step(f"Importing existing namespace '{namespace}' into Terraform state...")
    terraform.import_resource(
        terraform_dir, resource_addr, namespace, var_files=var_files, variables=variables, env=env
    )
    return True
