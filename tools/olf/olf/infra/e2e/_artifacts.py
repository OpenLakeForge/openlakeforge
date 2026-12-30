"""Ops-bucket artifact assertions."""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from openlakeforge_core import LakehouseInventory

from olf.common import log
from olf.infra import k8s
from olf.infra.artifact_store import artifact_storage_client
from olf.infra.auth import aws_session
from olf.infra.e2e._shell import (
    ENVIRONMENTS,
    E2EConfig,
    E2EError,
    aws_stack_region,
    cfg_environ,
    kubectl,
    load_provider_contracts_or_raise,
)
from olf.infra.s3 import ops_store_client, port_forward_client

# Dagster's own compute-log archive path, relative to this stage's own
# activations/<stage> prefix (modules/orchestration/dagster/release.tf
# derives the compute-log-manager prefix from the stage-scoped
# log_base_uri, matching the SeaweedFS grant scoped to that same prefix).
ARTIFACT_PREFIXES = ("logs/dagster/compute/",)
# The collector holds a stage's records for its `upload_timeout` (5m, modules/observability/log-collector) before the
# first object exists, and nothing triggers an upload on local the way the CronJob Job did elsewhere; 7 minutes
# covers that window, the 1 s Flush and the upload itself.
FIRST_V2_OBJECT_TIMEOUT_SECONDS = 420.0
FIRST_V2_OBJECT_POLL_SECONDS = 15.0


def external_store(provider_contracts: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The storage binding of your own S3 store (onprem `spec.storage.endpoint`), which names no S3 Service to
    forward to and gives every stage the same key; None for SeaweedFS. Cloud contracts look the same, so ask only
    on an environment that can run SeaweedFS."""
    stages: Mapping[str, Any] = provider_contracts.get("stages") or {}
    first: Mapping[str, Any] = next(iter(stages.values()), {})
    storage: Mapping[str, Any] = first.get("storage") or {}
    return storage if storage.get("endpoint") and not storage.get("s3_service_name") else None


@contextlib.contextmanager
def external_store_client(
    provider_contracts: Mapping[str, Any],
    storage: Mapping[str, Any],
    *,
    namespace: str,
    environ: Mapping[str, str] | None,
    kube_context: str | None = None,
) -> Iterator[Any]:
    """A client at your own store's endpoint, with the key read from the cluster Secret the contract names."""
    ops = provider_contracts["shared"]["ops_storage"]
    with ops_store_client(
        ops["bucket_name"],
        service=None,
        remote_port=None,
        endpoint=storage["endpoint"],
        namespace=namespace,
        secret_name=ops["credentials_secret_name"],
        access_key_key=ops["access_key_id_key"],
        secret_key_key=ops["secret_access_key_key"],
        region=storage["region"],
        environ=environ,
        kube_context=kube_context,
        bucket_error=E2EError,
    ) as client:
        yield client


def check_ops_artifacts(cfg: E2EConfig) -> None:
    log.step("Checking ops artifact bucket contents...")
    # The local stack has no polling CronJob: the node collector archives pod logs (ADR 0022).
    if not ENVIRONMENTS[cfg.env].node_log_collector:
        trigger_log_archive_job(cfg)
    with ops_bucket_client(cfg) as (client, bucket):
        if ENVIRONMENTS[cfg.env].node_log_collector:
            wait_for_first_object(client, bucket, pod_log_prefix(cfg.namespace, "v2"))
        assert_ops_artifacts(client, bucket, cfg.namespace, cfg.inventory, pod_log_layout=_pod_log_layout(cfg))


def pod_log_prefix(namespace: str, layout: str) -> str:
    """Where a stage's pod logs are archived, in the v1 (`k8s`) or the collector's v2 layout."""
    return f"activations/{namespace.removeprefix('olf-')}/logs/{layout}/namespace={namespace}/"


def wait_for_first_object(
    client: Any,
    bucket: str,
    prefix: str,
    *,
    timeout: float = FIRST_V2_OBJECT_TIMEOUT_SECONDS,
    poll: float = FIRST_V2_OBJECT_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Return once an object exists under `prefix`; an empty prefix past `timeout` is an error, never a pass."""
    deadline = clock() + timeout
    while not client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1).get("Contents"):
        if clock() >= deadline:
            raise E2EError(f"no object under s3://{bucket}/{prefix} after {timeout:.0f}s")
        sleep(poll)


def _pod_log_layout(cfg: E2EConfig) -> str:
    # The node collector writes v2 on local; the polling CronJob writes v1 (`k8s`) elsewhere.
    return "v2" if ENVIRONMENTS[cfg.env].node_log_collector else "k8s"


@contextlib.contextmanager
def seaweedfs_ops_client(cfg: E2EConfig, bucket: str, *, log_name: str) -> Iterator[Any]:
    """An S3 client for `bucket` through the SeaweedFS port-forward on `cfg.seaweedfs_local_port`."""
    assert cfg.seaweedfs_local_port is not None
    access_key_id = k8s.secret_value(
        "seaweedfs-s3-creds",
        "AWS_ACCESS_KEY_ID",
        cfg.platform_namespace,
        kube_context=cfg.kube_context,
        environ=cfg.environ,
    )
    secret_access_key = k8s.secret_value(
        "seaweedfs-s3-creds",
        "AWS_SECRET_ACCESS_KEY",
        cfg.platform_namespace,
        kube_context=cfg.kube_context,
        environ=cfg.environ,
    )
    with port_forward_client(
        bucket,
        service="seaweedfs-s3",
        remote_port=8333,
        namespace=cfg.platform_namespace,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        region="us-east-1",
        environ=cfg.environ,
        local_port=cfg.seaweedfs_local_port,
        kube_context=cfg.kube_context,
        log_path=f"/tmp/openlakeforge-{cfg.env}-{log_name}.log",
        bucket_error=E2EError,
    ) as client:
        yield client


@contextlib.contextmanager
def ops_bucket_client(cfg: E2EConfig) -> Iterator[tuple[Any, str]]:
    """An S3 client for the shared ops bucket, through the provider's own access path, and the bucket's name."""
    provider_contracts = load_provider_contracts_or_raise(cfg)
    bucket = provider_contracts["shared"]["ops_storage"]["bucket_name"]
    if not ENVIRONMENTS[cfg.env].seaweedfs and cfg.env != "aws":
        # S3-compatible cloud: the contract environment carries the endpoint, region and provider; the keys are the
        # operator's own SCW_*/OVH_S3_* variables, which the direct artifact client maps.
        with artifact_storage_client("direct", bucket, environ={**os.environ, **cfg_environ(cfg)}) as client:
            yield client, bucket
        return
    if not ENVIRONMENTS[cfg.env].seaweedfs:
        yield aws_session(cfg_environ(cfg), region=aws_stack_region(cfg)).client("s3"), bucket
        return

    if storage := external_store(provider_contracts):
        with external_store_client(
            provider_contracts,
            storage,
            namespace=cfg.platform_namespace,
            environ=cfg.environ,
            kube_context=cfg.kube_context,
        ) as client:
            yield client, bucket
        return
    with seaweedfs_ops_client(cfg, bucket, log_name="seaweedfs-s3-port-forward") as client:
        yield client, bucket


def trigger_log_archive_job(cfg: E2EConfig) -> None:
    archive_job = f"openlakeforge-k8s-log-archive-e2e-{int(time.time())}"
    kubectl(
        cfg,
        [
            "create",
            "job",
            "--from=cronjob/openlakeforge-k8s-log-archive",
            archive_job,
            "-n",
            cfg.namespace,
        ],
    )
    kubectl(
        cfg,
        [
            "wait",
            "--for=condition=complete",
            f"job/{archive_job}",
            "-n",
            cfg.namespace,
            "--timeout=300s",
        ],
    )


def assert_ops_artifacts(
    client: Any,
    bucket: str,
    namespace: str,
    inventory: LakehouseInventory,
    *,
    pod_log_layout: str = "k8s",
) -> None:
    # A product-less domain (see olf domain new) has no product job selecting
    # its Silver tables, so Floe never runs for it and it never writes a
    # runtime report -- only domains with at least one product produce one.
    floe_prefixes = tuple(
        domain.artifact_prefixes.floe_report_prefix for domain in inventory.domains if domain.products
    )
    # run-artifacts, Dagster compute logs, and k8s logs are all written
    # beneath this stage's own activations/<stage> prefix (see
    # OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI / OPENLAKEFORGE_LOG_BASE_URI).
    # Floe reports follow OPENLAKEFORGE_ARTIFACT_BASE_URI (openlakeforge_runtime/floe_profile.py):
    # bucket-root under `olf infra deploy`, whose v2 contract exports that base URI,
    # but stage-scoped once `olf infra project deploy` activates a revision.
    activation_prefix = f"activations/{namespace.removeprefix('olf-')}"
    for prefix in floe_prefixes:
        require_any_s3_prefix(client, bucket, (prefix, f"{activation_prefix}/{prefix}"))
    dbt_prefixes = tuple(f"{activation_prefix}/{product.dbt_artifact_prefix}" for product in inventory.products)
    scoped_artifact_prefixes = tuple(f"{activation_prefix}/{prefix}" for prefix in ARTIFACT_PREFIXES)
    for prefix in (
        *dbt_prefixes,
        *scoped_artifact_prefixes,
        pod_log_prefix(namespace, pod_log_layout),
    ):
        require_s3_prefix(client, bucket, prefix)


def require_s3_prefix(client: Any, bucket: str, prefix: str) -> None:
    require_any_s3_prefix(client, bucket, (prefix,))


def require_any_s3_prefix(client: Any, bucket: str, prefixes: tuple[str, ...]) -> None:
    for prefix in prefixes:
        if client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1).get("Contents"):
            return
    raise E2EError("expected objects under " + " or ".join(f"s3://{bucket}/{prefix}" for prefix in prefixes))
