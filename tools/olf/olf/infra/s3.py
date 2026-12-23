"""In-cluster object-storage client for the ops bucket, reached through kubectl port-forward."""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from olf.infra import k8s

# Newer botocore adds CRC checksum headers that S3-compatible stores such as OVHcloud reject (#1721).
WHEN_REQUIRED_CHECKSUMS = Config(
    request_checksum_calculation="when_required", response_checksum_validation="when_required"
)

# Where the log collector writes in the ops bucket, as `log_collector_routes` in the environments' main.tf names them.
PLATFORM_V2_PREFIX = "platform/logs/v2/"


def log_prefixes(stages: Iterable[str]) -> list[str]:
    return [*(f"activations/{stage}/logs/v2/" for stage in stages), PLATFORM_V2_PREFIX]


def s3_client(endpoint: str, *, access_key_id: str, secret_access_key: str, region: str) -> Any:
    """A path-style S3 client against `endpoint`."""
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name=region,
        config=Config(s3={"addressing_style": "path"}).merge(WHEN_REQUIRED_CHECKSUMS),
    )


def count_object_versions(client: Any, bucket: str) -> int:
    """Every object version and delete marker in `bucket`; ListObjectVersions also answers on an unversioned one."""
    pages = client.get_paginator("list_object_versions").paginate(Bucket=bucket)
    return sum(len(page.get("Versions", [])) + len(page.get("DeleteMarkers", [])) for page in pages)


@contextlib.contextmanager
def port_forward_client(
    bucket: str,
    *,
    service: str,
    remote_port: int,
    namespace: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    environ: Mapping[str, str] | None = None,
    local_port: int | None = None,
    kube_context: str | None = None,
    log_path: str | None = None,
    bucket_error: type[Exception] = RuntimeError,
) -> Iterator[Any]:
    """Yield an S3 client connected to in-cluster object storage.

    `bucket_error` is the exception raised when the bucket never becomes available.
    """
    if log_path is None:
        source = os.environ if environ is None else environ
        log_prefix = source.get("OPENLAKEFORGE_PORT_FORWARD_LOG_PREFIX", "/tmp/openlakeforge")
        log_path = f"{log_prefix}-seaweedfs-port-forward.log"
    with k8s.port_forward(
        service,
        remote_port,
        namespace,
        local_port=local_port,
        log_path=log_path,
        kube_context=kube_context,
        environ=environ,
    ) as port:
        endpoint = f"http://127.0.0.1:{port}"
        client = s3_client(endpoint, access_key_id=access_key_id, secret_access_key=secret_access_key, region=region)
        _wait_for_bucket(client, bucket, endpoint, error=bucket_error)
        yield client


@contextlib.contextmanager
def ops_store_client(
    bucket: str,
    *,
    service: str | None,
    remote_port: str | int | None,
    endpoint: str,
    namespace: str,
    secret_name: str,
    access_key_key: str,
    secret_key_key: str,
    region: str,
    environ: Mapping[str, str] | None = None,
    kube_context: str | None = None,
    bucket_error: type[Exception] = RuntimeError,
) -> Iterator[Any]:
    """A client for the ops store, its key read from the cluster Secret that names it (a missing one raises).

    With an in-cluster `service` it is reached through a port-forward; a contract that names none is a customer's own
    store, reached at its `endpoint`.
    """
    access_key_id = k8s.secret_value(secret_name, access_key_key, namespace, kube_context=kube_context, environ=environ)
    secret_access_key = k8s.secret_value(
        secret_name, secret_key_key, namespace, kube_context=kube_context, environ=environ
    )
    if service:
        with port_forward_client(
            bucket,
            service=service,
            remote_port=int(remote_port or 0),
            namespace=namespace,
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            region=region,
            environ=environ,
            kube_context=kube_context,
            bucket_error=bucket_error,
        ) as client:
            yield client
        return
    client = s3_client(endpoint, access_key_id=access_key_id, secret_access_key=secret_access_key, region=region)
    _wait_for_bucket(client, bucket, endpoint, error=bucket_error, attempts=1)
    yield client


def _wait_for_bucket(
    client, bucket: str, endpoint: str, *, error: type[Exception] = RuntimeError, attempts: int = 60, delay: float = 2.0
) -> None:
    for attempt in range(1, attempts + 1):
        try:
            client.head_bucket(Bucket=bucket)
            return
        except (ClientError, BotoCoreError):
            if attempt == attempts:
                raise error(f"bucket '{bucket}' did not become available through {endpoint}.") from None
            time.sleep(delay)
