"""The customer's S3-compatible store on onprem: its access key, its buckets, and the Secret pods read.

olf never creates or deletes a bucket or an object there, and the key travels environment -> kubectl stdin ->
Secret, never through the profile, Terraform variables, state or logs.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import socket
from collections.abc import Mapping
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.tooling.retry import RetryPolicy, run_with_retry
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.activation import _RELEASE as PROJECT_RELEASE
from olf.infra.s3 import log_prefixes, s3_client

ACCESS_KEY_VARIABLE = "ONPREM_S3_ACCESS_KEY_ID"
SECRET_KEY_VARIABLE = "ONPREM_S3_SECRET_ACCESS_KEY"
# Every consumer reads this one Secret (local.external_s3_secret in environments/local/contracts.tf).
SECRET_NAME = "external-s3-creds"
# The pod-template annotation that rolls a reader when the key changes, as polaris_bootstrap does for Trino.
CREDENTIALS_ANNOTATION = "openlakeforge.io/s3-credentials-digest"


def require_credentials(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    source = os.environ if environ is None else environ
    missing = [name for name in (ACCESS_KEY_VARIABLE, SECRET_KEY_VARIABLE) if not source.get(name)]
    if missing:
        raise DeploymentPreconditionError(
            f"spec.storage uses your own S3 store, so {' and '.join(missing)} must be set in the environment. "
            "Nothing was changed."
        )
    return source[ACCESS_KEY_VARIABLE], source[SECRET_KEY_VARIABLE]


def require_buckets(config: LocalDeploymentConfig, credentials: tuple[str, str]) -> None:
    """Fail naming every bucket the store lacks or will not show these credentials. olf creates none of them."""
    topology = config.context.topology
    assert topology.storage_endpoint is not None
    client = s3_client(
        topology.storage_endpoint,
        access_key_id=credentials[0],
        secret_access_key=credentials[1],
        region=topology.storage_region,
    )
    wanted = [name for layers in topology.bucket_names().values() for name in layers.values()]
    wanted.append(topology.ops_bucket_name())
    problems: list[str] = []
    for bucket in wanted:
        try:
            client.head_bucket(Bucket=bucket)
        except ClientError as exc:
            problems.append(f"{bucket} ({(exc.response.get('Error') or {}).get('Code', 'error')})")
        except BotoCoreError as exc:
            raise DeploymentPreconditionError(
                f"cannot reach the S3 store at {topology.storage_endpoint} from this machine: {exc}. "
                "Nothing was changed."
            ) from exc
    if problems:
        raise DeploymentPreconditionError(
            f"the S3 store at {topology.storage_endpoint} lacks, or does not let this key see, "
            f"bucket(s) {', '.join(problems)}. olf does not create buckets: create them, then deploy again. "
            "Nothing was changed."
        )


def retention_rules(config: LocalDeploymentConfig) -> str:
    """The expiry rules the in-cluster SeaweedFS would set, which on your own store only you can (the same prefixes
    and days as `object_retention` in environments/local/main.tf)."""
    topology = config.context.topology
    days = topology.observability.archive_retention_days
    prefixes = log_prefixes(stage.value for stage in config.context.enabled_stages)
    rules = [f"{prefix} after {days} days" for prefix in prefixes]
    return (
        f"olf sets no lifecycle rules on your own store. On bucket {topology.ops_bucket_name()} expire "
        f"{', '.join(rules)}, alerts/history/ after 30 days; never alerts/state/. "
        "On every bucket, abort unfinished multipart uploads after 7 days."
    )


def egress_cidrs(endpoint: str) -> list[str]:
    """One host CIDR per address the endpoint's host resolves to, from this machine, now.

    A NetworkPolicy can only name addresses for a peer outside the cluster, so a change of address needs a
    redeploy. An unresolvable host fails closed rather than deploying pods that cannot reach their store."""
    parts = urlsplit(endpoint)
    host = parts.hostname or ""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, parts.port or 443, type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise DeploymentPreconditionError(
            f"cannot resolve the S3 store host {host!r} from this machine ({exc}); the NetworkPolicy that lets the "
            "pods reach it needs its addresses. Nothing was changed."
        ) from exc
    addresses = sorted((ipaddress.ip_address(str(a).split("%")[0]) for a in found), key=lambda a: (a.version, a))
    return [f"{a}/{a.max_prefixlen}" for a in addresses]


def write_secrets(
    config: LocalDeploymentConfig, tools: Toolkit, credentials: tuple[str, str], *, env: Mapping[str, str]
) -> list[tuple[str, str]]:
    """The one key, in the shared namespace and every enabled stage's, under the name the contract gives the pods.

    Pods read it through secretKeyRef, which is fixed at start, so the workloads that read it are rolled onto it by a
    digest on their pod template. Returns the platform-owned readers (namespace, kind/name) to wait on once the
    platform apply has run: waiting before it would stop a retry at a workload only that apply can repair."""
    pending: list[tuple[str, str]] = []
    digest = hashlib.sha256(json.dumps(credentials).encode()).hexdigest()
    for namespace in config.context.owned_namespaces:
        manifest = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": SECRET_NAME, "namespace": namespace},
            "type": "Opaque",
            "stringData": {"AWS_ACCESS_KEY_ID": credentials[0], "AWS_SECRET_ACCESS_KEY": credentials[1]},
        }
        tools.kubectl.apply_from_manifest(
            json.dumps(manifest), context=config.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env
        )
        pending += [(namespace, resource) for resource in _roll_readers(config, tools, namespace, digest, env=env)]
    return pending


def wait_for_readers(
    config: LocalDeploymentConfig, tools: Toolkit, pending: list[tuple[str, str]], *, env: Mapping[str, str]
) -> None:
    # A Deployment that was stuck for its progress deadline keeps that verdict until a pod becomes ready, and
    # `rollout status` then fails at once instead of waiting, also when what blocked the pods was just fixed.
    for namespace, resource in pending:
        run_with_retry(
            partial(
                tools.kubectl.rollout_status,
                resource,
                namespace=namespace,
                timeout="300s",
                context=config.kube_context,
                kubeconfig=config.paths.kubeconfig_path,
                env=env,
            ),
            policy=RetryPolicy(max_attempts=31, delay_seconds=10.0),
            retry_if=lambda exc, _attempt: "exceeded its progress deadline" in exc.stderr,
        )


def _reads_the_secret(pod: dict[str, Any]) -> bool:
    containers = [*pod.get("containers", []), *pod.get("initContainers", [])]
    names = {
        name
        for c in containers
        for name in (
            *(e.get("valueFrom", {}).get("secretKeyRef", {}).get("name") for e in c.get("env", [])),
            *(e.get("secretRef", {}).get("name") for e in c.get("envFrom", [])),
        )
    }
    volumes = pod.get("volumes", [])
    return SECRET_NAME in names or any(v.get("secret", {}).get("secretName") == SECRET_NAME for v in volumes)


def _roll_readers(
    config: LocalDeploymentConfig, tools: Toolkit, namespace: str, digest: str, *, env: Mapping[str, str]
) -> list[str]:
    """Patch each reader's pod template with the key's digest where it differs, which rolls it; the platform-owned
    readers, patched or not, are returned to be waited on.

    The template carries the digest, so a run that stopped after storing the key is finished by the next one."""
    waits: list[str] = []
    context, kubeconfig = config.kube_context, config.paths.kubeconfig_path
    try:
        listed = tools.kubectl.get(
            "deployments,daemonsets,statefulsets",
            namespace=namespace,
            output="json",
            context=context,
            kubeconfig=kubeconfig,
            env=env,
        )
    except CommandExecutionError as exc:
        # An empty reader set would pass for a finished rotation while the pods keep the old key.
        raise DeploymentPreconditionError(
            f"could not list the workloads in '{namespace}' that read {SECRET_NAME}, so they were not rolled onto the "
            "new key. Run the deploy again to finish the rotation."
        ) from exc
    if not listed.stdout.strip():
        return waits
    for item in json.loads(listed.stdout).get("items", []):
        template = item["spec"]["template"]
        if not _reads_the_secret(template["spec"]):
            continue
        kind, name = item["kind"].lower(), item["metadata"]["name"]
        # A reader already on this digest is not patched again, but still waited on: the run that patched it may have
        # stopped before its rollout finished.
        if template.get("metadata", {}).get("annotations", {}).get(CREDENTIALS_ANNOTATION) != digest:
            patch = json.dumps({"spec": {"template": {"metadata": {"annotations": {CREDENTIALS_ANNOTATION: digest}}}}})
            tools.kubectl.patch(kind, name, patch, namespace=namespace, context=context, kubeconfig=kubeconfig, env=env)
        # The code servers belong to the artifacts phase (activation's Helm release): they roll onto the new key, but
        # a broken project must not fail the platform phase that precedes the artifacts that fix it.
        if item["metadata"].get("annotations", {}).get("meta.helm.sh/release-name") != PROJECT_RELEASE:
            waits.append(f"{kind}/{name}")
    return waits
