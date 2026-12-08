"""`olf infra state` for onprem's Kubernetes backend (#1728): the Secret and Lease Terraform keeps in the customer's
namespace. Nothing here writes to the cluster, and nothing of the state is read beyond its `serial` and `lineage`."""

from __future__ import annotations

import base64
import binascii
import gzip
import json
from collections.abc import Mapping
from typing import Any

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment import kube_ops
from olf.infra.deployment.local.platform import _backend_coordinates, _require_kubernetes_state

_LEASES = "leases.coordination.k8s.io"
# What the backend needs in the namespace: it reads, creates and rewrites the state Secret, and takes the Lease.
_REQUIRED = (
    *(("get", "secrets"), ("list", "secrets"), ("create", "secrets"), ("update", "secrets"), ("patch", "secrets")),
    *(("get", _LEASES), ("create", _LEASES), ("update", _LEASES)),
)


def _read(
    config: LocalDeploymentConfig,
    tools: Toolkit,
    env: Mapping[str, str],
    namespace: str,
    resource: str,
    name: str,
    path: str,
) -> str | None:
    """One field of one object, or None when the object is absent; any other failure is an error."""
    result = tools.kubectl.get(
        resource,
        name=name,
        namespace=namespace,
        context=config.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        output=f"jsonpath={path}",
        env=env,
        check=False,
    )
    if result.ok:
        return result.stdout.strip()
    if "NotFound" in result.stderr:
        return None
    raise DeploymentPreconditionError(
        f"could not read {resource} '{name}' in namespace '{namespace}': "
        f"{(result.stderr or result.stdout).strip() or 'kubectl failed'}"
    )


def _serial_and_lineage(encoded: str) -> tuple[Any, Any]:
    try:
        state = json.loads(gzip.decompress(base64.b64decode(encoded)))
        return state["serial"], state["lineage"]
    except (binascii.Error, OSError, EOFError, ValueError, KeyError, TypeError):
        # No detail: a decoder's message may quote the content.
        raise DeploymentPreconditionError("the Terraform state Secret does not hold a readable state") from None


def kubernetes_state_status(config: LocalDeploymentConfig, tools: Toolkit, env: Mapping[str, str]) -> dict[str, Any]:
    namespace = config.context.topology.state_namespace or ""
    secret = f"tfstate-default-{_backend_coordinates(config, namespace)['secret_suffix']}"
    lease = f"lock-{secret}"
    report: dict[str, Any] = {
        "backend": "kubernetes",
        "namespace": namespace,
        "context": config.kube_context,
        "namespace_exists": kube_ops.namespace_exists(
            tools.kubectl,
            namespace,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
            strict=True,
        ),
        "secret": secret,
        "lease": lease,
    }
    exists = report["namespace_exists"]
    state = _read(config, tools, env, namespace, "secret", secret, "{.data.tfstate}") if exists else None
    holder = _read(config, tools, env, namespace, _LEASES, lease, "{.spec.holderIdentity}") if exists else None
    serial, lineage = _serial_and_lineage(state) if state else (None, None)
    return {
        **report,
        "secret_exists": state is not None,
        "serial": serial,
        "lineage": lineage,
        # Terraform may leave a released lock's Lease behind with no holder.
        "lease_held": bool(holder),
        "lease_holder": holder or None,
    }


def check_kubernetes_state_access(
    config: LocalDeploymentConfig, tools: Toolkit, env: Mapping[str, str]
) -> tuple[dict[str, Any], list[str]]:
    """The namespace must exist and the current identity must hold every verb the backend uses. Returns the report and
    the verbs it lacks; creates and labels nothing."""
    namespace = config.context.topology.state_namespace or ""
    _require_kubernetes_state(config, tools, namespace, env)
    granted = {
        f"{verb} {resource}": tools.kubectl.auth_can_i(
            verb,
            resource,
            namespace=namespace,
            context=config.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
        )
        for verb, resource in _REQUIRED
    }
    report = {
        "backend": "kubernetes",
        "namespace": namespace,
        "context": config.kube_context,
        "namespace_exists": True,
        "permissions": granted,
        "note": f"namespace '{namespace}' is yours to create; olf never creates, labels or deletes it",
    }
    return report, [verb for verb, ok in granted.items() if not ok]
