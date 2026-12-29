"""Cloud (AWS/Azure) platform teardown.

Destroys the
Terraform-managed platform (Helm releases, namespace) while leaving the
foundation (EKS/AKS, ECR/ACR) running; foundation teardown is a separate
step (`olf.infra.deployment.cloud.foundation`).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from olf.common import log
from olf.common.deployment.context import LOG_COLLECTOR_NAMESPACE
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.address import release_public_address
from olf.infra.deployment.cloud.backend import CloudBackend, FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.state import init_terraform
from olf.infra.deployment.state_repair import repair_null_identities

# The providers on the s3-cloud root, whose bucket destroy checks or needs empty.
_S3_CLOUD_SCOPES = ("scaleway", "ovhcloud")


def _stop_bucket_writers(
    config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
) -> None:
    """Stop what writes to the platform's buckets, so buckets the operator emptied stay empty.

    Destroy is taking the platform down anyway. Listing a missing namespace returns nothing and the DaemonSet is
    patched only when it exists, so a partial stack or a second destroy works.
    """
    log.step("Stopping the platform's bucket writers before destroy...")
    kube: dict[str, Any] = {"context": facts.kube_context, "kubeconfig": config.paths.kubeconfig_path, "env": env}

    def names(resource: str, namespace: str) -> list[str]:
        listed = tools.kubectl.get(resource, namespace=namespace, output="name", **kube)
        return [line.rpartition("/")[2] for line in listed.stdout.split()]

    for namespace in config.context.owned_namespaces:
        for name in names("cronjob", namespace):
            tools.kubectl.patch("cronjob", name, '{"spec":{"suspend":true}}', namespace=namespace, **kube)
        for name in names("deployment", namespace):
            # The shared namespace also runs query and catalog services that do not write; only the audit writer
            # there. A stage namespace holds Dagster's daemon and user-code servers, which launch the runs.
            if namespace == config.context.shared_namespace and name != "platform-api":
                continue
            tools.kubectl.patch("deployment", name, '{"spec":{"replicas":0}}', namespace=namespace, **kube)
    if "log-collector" in names("daemonset", LOG_COLLECTOR_NAMESPACE):
        # A DaemonSet cannot scale to zero; a node selector no node matches removes every pod.
        patch = json.dumps({"spec": {"template": {"spec": {"nodeSelector": {"olf.io/destroying": "none"}}}}})
        tools.kubectl.patch("daemonset", "log-collector", patch, namespace=LOG_COLLECTOR_NAMESPACE, **kube)
        tools.kubectl.wait(
            "pod",
            for_condition="delete",
            namespace=LOG_COLLECTOR_NAMESPACE,
            selector="app.kubernetes.io/name=log-collector",
            timeout="120s",
            check=False,
            **kube,
        )


def _confirm_emptying(counts: Mapping[str, int], confirm_empty: Callable[[str], bool] | None) -> bool:
    """Whether destroy empties the buckets: asked before anything changes; a refusal raises."""
    held = {bucket: count for bucket, count in counts.items() if count}
    if not held:
        return False
    names = ", ".join(sorted(held))
    notice = f"This permanently deletes {sum(held.values()):,} objects in {len(held)} buckets ({names})."
    if confirm_empty is None:
        raise DeploymentPreconditionError(f"{notice} Re-run with --empty-buckets to confirm; nothing was changed.")
    if not confirm_empty(f"{notice} Continue?"):
        raise DeploymentPreconditionError("destroy cancelled; nothing was changed")
    log.step(f"Emptying {len(held)} buckets before destroy: {names}")
    return True


def platform_down(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    facts: FoundationFacts,
    *,
    env: Mapping[str, str],
    confirm_empty: Callable[[str], bool] | None = None,
) -> None:
    platform_dir = config.paths.platform_terraform_dir

    empty_buckets = _confirm_emptying(backend.bucket_object_counts(config, tools, facts, env=env), confirm_empty)
    if backend.scope in _S3_CLOUD_SCOPES:
        _stop_bucket_writers(config, tools, facts, env=env)

    extra_variables = backend.before_platform_destroy(config, tools, facts, empty_buckets=empty_buckets, env=env)

    log.step("Removing completed Superset init hook job if present...")
    tools.kubectl.delete(
        "job",
        "superset-init-db",
        namespace=config.namespace,
        context=facts.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        ignore_not_found=True,
        extra_args=("--wait=true",),
        env=env,
    )

    log.step(f"Destroying Terraform {backend.scope} platform...")
    variables = {**backend.platform_destroy_variables(config, facts), **(extra_variables or {})}
    init_terraform(config, tools, platform_dir, env=env)
    repair_null_identities(config.paths, tools, env=env)
    tools.terraform.destroy(platform_dir, variables=variables, env=env)
    release_public_address(config, tools, facts, env=env)
    backend.after_platform_destroy(config, tools, facts, empty_buckets=empty_buckets, env=env)

    log.step(f"Deleting namespace '{config.namespace}' if it still exists...")
    tools.kubectl.delete(
        "namespace",
        config.namespace,
        context=facts.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        ignore_not_found=True,
        env=env,
    )

    log.step(f"{backend.scope.capitalize()} platform teardown complete.")
