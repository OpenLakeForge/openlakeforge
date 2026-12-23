"""Transport-neutral content-addressed artifact storage.

Bucket and client resolution for the project revision (`olf infra project build`)
and stage activations, through the in-cluster/cloud S3 access path.
`RevisionStore` additionally lets the project revision publish to a local
directory (`olf infra project build --output DIR`) without a cluster or cloud
credentials.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from olf.common import config, log

# About two minutes: OVHcloud has refused a valid key for a short while (#1983).
_KEY_REFUSALS = frozenset({"InvalidAccessKeyId", "SignatureDoesNotMatch"})
_KEY_REFUSAL_RETRIES = 24
_KEY_REFUSAL_DELAY_SECONDS = 5


class ArtifactStoreError(RuntimeError):
    """An artifact store cannot be reached, resolved, or written to safely."""


def artifact_bucket(*, environ: Mapping[str, str] | None = None) -> str:
    bucket = config.env("OPENLAKEFORGE_OPS_BUCKET_NAME", environ=environ) or config.env(
        "OPENLAKEFORGE_ARTIFACT_BUCKET_NAME", environ=environ
    )
    if not bucket:
        raise ArtifactStoreError("no ops/artifact bucket resolved from the contract environment.")
    return bucket


@contextmanager
def artifact_storage_client(via: str, bucket: str, *, environ: Mapping[str, str] | None = None) -> Iterator[Any]:
    from olf.infra import s3

    if via == "direct":
        from olf.infra.auth import aws_session, client_options

        source = os.environ if environ is None else environ
        region = config.env("OPENLAKEFORGE_STORAGE_REGION", environ=environ) or None
        options = client_options(source, region=region, endpoint_variable="AWS_ENDPOINT_URL_S3")
        provider = config.env("OPENLAKEFORGE_STORAGE_PROVIDER", environ=environ)
        # Without an endpoint boto3 goes to AWS, and would send it another provider's key.
        if provider in ("scaleway", "ovhcloud", "onprem") and not options["endpoint_url"]:
            raise ArtifactStoreError(f"no S3 endpoint for the {provider} store: AWS_ENDPOINT_URL_S3 is empty.")
        if provider in ("scaleway", "ovhcloud"):
            # Their keys live in SCW_* or OVH_S3_* in this process; botocore reads only AWS_* from it, so name them.
            import boto3

            from olf.common.terraform_state import backend_credentials

            # OVHcloud buckets are private to their creator, the platform identity: use its key, not the operator's.
            keys = _platform_keys_or_raise(environ) if provider == "ovhcloud" else backend_credentials(provider, source)
            client = boto3.Session(
                aws_access_key_id=keys["AWS_ACCESS_KEY_ID"],
                aws_secret_access_key=keys["AWS_SECRET_ACCESS_KEY"],
                region_name=region,
            ).client("s3", **options | {"config": options["config"].merge(s3.WHEN_REQUIRED_CHECKSUMS)})
            if provider == "ovhcloud":
                _retry_key_refusals(client)
            yield client
            return
        if provider == "onprem":
            # The customer's own store: its key is the operator's, not an AWS credential chain.
            import boto3
            from botocore.config import Config

            from olf.infra.deployment.local.external_store import require_credentials

            access_key_id, secret_access_key = require_credentials(source)
            # The contract's path_style_access is true; the operator's own AWS config must not switch it to virtual.
            options["config"] = (
                options["config"].merge(Config(s3={"addressing_style": "path"})).merge(s3.WHEN_REQUIRED_CHECKSUMS)
            )
            yield boto3.Session(
                aws_access_key_id=access_key_id, aws_secret_access_key=secret_access_key, region_name=region
            ).client("s3", **options)
            return
        yield aws_session(source, region=region).client("s3", **options)
        return
    if via != "port-forward":
        raise ArtifactStoreError(f"unknown --via mode: {via!r} (expected 'port-forward' or 'direct')")

    # This is the shared admin storage identity (OPENLAKEFORGE_OPS_STORAGE_*),
    # not a stage's own OPENLAKEFORGE_STORAGE_* one: immutable project
    # revisions (olf.infra.project_revision.REVISION_PREFIX) are published
    # outside any stage's activations/<stage> prefix, so a stage's own
    # narrower identity cannot reach it, and it lives only in the shared
    # namespace, not config.namespace()'s stage-selected one.
    namespace = config.shared_namespace(environ=environ)
    service = config.env("OPENLAKEFORGE_STORAGE_S3_SERVICE_NAME", "seaweedfs-s3", environ=environ)
    remote_port = int(config.env("OPENLAKEFORGE_STORAGE_S3_SERVICE_PORT", "8333", environ=environ))
    service_namespace = config.env("OPENLAKEFORGE_STORAGE_S3_SERVICE_NAMESPACE", environ=environ) or namespace
    keys = _ops_storage_keys(environ)
    with s3.port_forward_client(
        bucket,
        service=service,
        remote_port=remote_port,
        namespace=service_namespace,
        access_key_id=keys["AWS_ACCESS_KEY_ID"],
        secret_access_key=keys["AWS_SECRET_ACCESS_KEY"],
        region=config.env("OPENLAKEFORGE_STORAGE_REGION", "us-east-1", environ=environ),
        environ=environ,
    ) as client:
        yield client


def _retry_key_refusals(client: Any) -> None:
    """Have botocore re-send, and re-sign, a request refused for its key, for a bounded time."""

    def delay(response: Any, attempts: int, **_: Any) -> int | None:
        code = response[1].get("Error", {}).get("Code") if response else None
        if code not in _KEY_REFUSALS or attempts > _KEY_REFUSAL_RETRIES:
            return None
        if attempts == 1:
            log.warn(
                f"{client.meta.endpoint_url} refused the platform key ({code}); retrying for up to "
                f"{_KEY_REFUSAL_RETRIES * _KEY_REFUSAL_DELAY_SECONDS}s..."
            )
        return _KEY_REFUSAL_DELAY_SECONDS

    client.meta.events.register("needs-retry.s3", delay)


def _ops_storage_keys(environ: Mapping[str, str] | None) -> dict[str, str]:
    """The shared ops identity's key, read from its cluster Secret in the shared namespace."""
    from olf.infra import k8s

    namespace = config.shared_namespace(environ=environ)
    secret_name = config.env("OPENLAKEFORGE_OPS_STORAGE_CREDENTIALS_SECRET_NAME", environ=environ)
    access_key_key = config.env("OPENLAKEFORGE_OPS_STORAGE_ACCESS_KEY_ID_KEY", "AWS_ACCESS_KEY_ID", environ=environ)
    secret_key_key = config.env(
        "OPENLAKEFORGE_OPS_STORAGE_SECRET_ACCESS_KEY_KEY", "AWS_SECRET_ACCESS_KEY", environ=environ
    )
    return {
        "AWS_ACCESS_KEY_ID": k8s.secret_value(secret_name, access_key_key, namespace, environ=environ),
        "AWS_SECRET_ACCESS_KEY": k8s.secret_value(secret_name, secret_key_key, namespace, environ=environ),
    }


def _platform_keys_or_raise(environ: Mapping[str, str] | None) -> dict[str, str]:
    try:
        return _ops_storage_keys(environ)
    except Exception as exc:
        secret = config.env("OPENLAKEFORGE_OPS_STORAGE_CREDENTIALS_SECRET_NAME", environ=environ)
        raise ArtifactStoreError(
            f"cannot read the ops credentials Secret {secret!r} in namespace "
            f"{config.shared_namespace(environ=environ)!r} ({type(exc).__name__}); "
            "run olf infra deploy --phase platform first."
        ) from exc


class RevisionStore(Protocol):
    """Read/write immutable content-addressed objects by key."""

    def read(self, key: str) -> bytes | None: ...

    def write(self, key: str, content: bytes, *, content_type: str) -> None: ...


class S3RevisionStore:
    """Publishes through an S3-compatible client (in-cluster port-forward or direct cloud S3)."""

    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self._bucket = bucket

    def read(self, key: str) -> bytes | None:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
            # The body streams after the request succeeds, so a dropped
            # connection surfaces here, not from `get_object`.
            content = response["Body"].read()
        except ClientError as exc:
            code = str((exc.response.get("Error") or {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise self._failure("read", key, exc) from exc
        except BotoCoreError as exc:
            raise self._failure("read", key, exc) from exc
        return content if isinstance(content, bytes) else content.encode("utf-8")

    def write(self, key: str, content: bytes, *, content_type: str) -> None:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            self._client.put_object(Bucket=self._bucket, Key=key, Body=content, ContentType=content_type)
        except (BotoCoreError, ClientError) as exc:
            raise self._failure("publish", key, exc) from exc

    def _failure(self, action: str, key: str, exc: Exception) -> ArtifactStoreError:
        # The S3 code and endpoint tell a refused key from a wrong endpoint; neither is secret.
        response = getattr(exc, "response", None) or {}
        code = (response.get("Error") or {}).get("Code") or type(exc).__name__
        return ArtifactStoreError(
            f"failed to {action} s3://{self._bucket}/{key}: {code} from {self._client.meta.endpoint_url}"
        )


class FilesystemRevisionStore:
    """Publishes into a local directory tree, for offline builds and tests."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def read(self, key: str) -> bytes | None:
        path = self._root / key
        try:
            return path.read_bytes() if path.is_file() else None
        except OSError as exc:
            raise ArtifactStoreError(f"failed to read {path}") from exc

    def write(self, key: str, content: bytes, *, content_type: str) -> None:
        path = self._root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def publish_immutable(store: RevisionStore, key: str, content: bytes, *, content_type: str) -> None:
    """Publish a content-addressed object without overwriting a different one.

    A failed or partial publish leaves at most an unreferenced key; it never
    changes the content behind an already-published one.
    """
    existing = store.read(key)
    if existing is None:
        store.write(key, content, content_type=content_type)
        return
    if existing != content:
        raise ArtifactStoreError(f"immutable artifact collision at {key!r}; existing content differs.")


def read_required(store: RevisionStore, key: str) -> bytes:
    content = store.read(key)
    if content is None:
        raise ArtifactStoreError(f"missing immutable artifact {key!r}.")
    return content
