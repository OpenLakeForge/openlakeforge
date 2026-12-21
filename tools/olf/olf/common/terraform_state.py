"""Remote Terraform state in a cloud provider's S3-compatible Object Storage (#905's `s3` backend, #1599).

A cloud foundation creates the cluster, so its state can live neither in that cluster nor on one operator's
workstation. A root that keeps its state remotely declares an empty `backend "s3" {}` in `backend.tf`
(`olf.common.tooling.terraform.declares_remote_backend`); `terraform init` completes it from the `.tfbackend` file
`write_backend_config` renders, which holds no credential. Keys reach Terraform and boto3 through the process
environment only, never the profile, a file, an output or a log.

The state bucket is never one of the buckets OpenLakeForge manages, and nothing in `olf infra destroy` deletes it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from olf.common.deployment.errors import DeploymentPreconditionError

STATE_SCOPES = ("foundation", "platform")
_LOCK_SUFFIX = ".tflock"
_BUCKET_NAME_LIMIT = 63


def _same_region(region: str) -> str:
    return region


def _ovh_state_region(region: str) -> str:
    """`GRA11` -> `gra`, `EU-WEST-PAR` -> `eu-west-par`; digits go only from a single-token code."""
    region = region.lower()
    return region if "-" in region else region.rstrip("0123456789")


def _first_block(project: str) -> str:
    return project.split("-", 1)[0]


@dataclass(frozen=True)
class StateProvider:
    """One provider's Object Storage, as the state backend sees it.

    `credentials` maps each variable Terraform's S3 backend and boto3 read to the provider's own variable, since no
    provider here uses AWS names for its keys. `options` are the backend switches that provider needs: none of them
    has STS or the AWS account APIs the backend calls by default. `state_region` turns the profile's region into the
    Object Storage region when the two differ (OVHcloud's MKS and S3 region codes do).
    """

    endpoint: str
    credentials: Mapping[str, str]
    project_env: str
    options: Mapping[str, bool]
    state_region: Callable[[str], str] = _same_region
    # What of the project ID the default bucket name carries; OVHcloud's has no dash, so it is cut to fit.
    project_suffix: Callable[[str], str] = _first_block
    # Who the operator's key is, for the state bucket's owner-only policy; None leaves the bucket without one.
    key_principal: Callable[[Mapping[str, str]], str] | None = None
    # Scaleway reads `<access key>@<project ID>` as "this key, in that project" for Object Storage calls.
    project_scoped_key: bool = False


_COMPATIBLE_STORE_OPTIONS = {
    "skip_credentials_validation": True,
    "skip_region_validation": True,
    "skip_requesting_account_id": True,
    "skip_metadata_api_check": True,
    "skip_s3_checksum": True,
}

STATE_PROVIDERS: Mapping[str, StateProvider] = {
    "scaleway": StateProvider(
        endpoint="https://s3.{region}.scw.cloud",
        credentials={"AWS_ACCESS_KEY_ID": "SCW_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY": "SCW_SECRET_KEY"},
        project_env="SCW_DEFAULT_PROJECT_ID",
        options=_COMPATIBLE_STORE_OPTIONS,
        key_principal=lambda environ: scaleway_key_principal(environ),
        project_scoped_key=True,
    ),
    "ovhcloud": StateProvider(
        endpoint="https://s3.{region}.io.cloud.ovh.net",
        credentials={"AWS_ACCESS_KEY_ID": "OVH_S3_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY": "OVH_S3_SECRET_KEY"},
        project_env="OVH_CLOUD_PROJECT_SERVICE",
        options=_COMPATIBLE_STORE_OPTIONS,
        state_region=_ovh_state_region,
        project_suffix=lambda project: project[:8],
    ),
}


def state_provider(provider: str) -> StateProvider:
    try:
        return STATE_PROVIDERS[provider]
    except KeyError:
        raise DeploymentPreconditionError(
            f"provider {provider!r} has no remote Terraform state backend; known: {sorted(STATE_PROVIDERS)}"
        ) from None


@dataclass(frozen=True)
class S3StateBackend:
    provider: str
    bucket: str
    key_prefix: str
    region: str
    endpoint: str
    options: Mapping[str, bool]

    def key(self, scope: str) -> str:
        if scope not in STATE_SCOPES:
            raise ValueError(f"unknown state scope {scope!r}; expected one of {STATE_SCOPES}")
        return f"{self.key_prefix}/{scope}.tfstate"

    def backend_config(self, scope: str) -> str:
        """The `.tfbackend` body for one scope. Locking is S3-native (`use_lockfile`): a `<key>.tflock` object
        written with a conditional `If-None-Match`, so a second writer is refused rather than queued."""
        lines = [
            f"bucket       = {json.dumps(self.bucket)}",
            f"key          = {json.dumps(self.key(scope))}",
            f"region       = {json.dumps(self.region)}",
            f"endpoints    = {{ s3 = {json.dumps(self.endpoint)} }}",
            "use_lockfile = true",
            *(f"{name} = {str(value).lower()}" for name, value in sorted(self.options.items())),
        ]
        return "\n".join(lines) + "\n"

    def write_backend_config(self, scope: str, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{scope}.s3.tfbackend"
        path.write_text(self.backend_config(scope))
        return path

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": "s3",
            "provider": self.provider,
            "bucket": self.bucket,
            "region": self.region,
            "endpoint": self.endpoint,
            "keys": {scope: self.key(scope) for scope in STATE_SCOPES},
        }


def s3_state_backend(
    provider: str, *, deployment: str, region: str, environ: Mapping[str, str], bucket: str | None = None
) -> S3StateBackend:
    """The deployment's state location. Bucket names are global across every customer of the store, so the default
    name carries a short part of the project ID: deterministic for one project, unlikely to collide outside it."""
    row = state_provider(provider)
    state_region = row.state_region(region)
    if bucket is None:
        project = environ.get(row.project_env, "")
        if not project:
            raise DeploymentPreconditionError(
                f"set {row.project_env} to the project that holds the Terraform state bucket"
            )
        suffix = f"-tfstate-{row.project_suffix(project)}"
        stem = deployment
        if len(deployment) + len(suffix) > _BUCKET_NAME_LIMIT:
            # A hash of the whole name keeps two long names that share a prefix in two buckets.
            digest = hashlib.sha256(deployment.encode()).hexdigest()[:6]
            stem = deployment[: _BUCKET_NAME_LIMIT - len(suffix) - len(digest) - 1].rstrip("-") + "-" + digest
        bucket = stem + suffix
    return S3StateBackend(
        provider=provider,
        bucket=bucket,
        key_prefix=f"openlakeforge/{deployment}",
        region=state_region,
        endpoint=row.endpoint.format(region=state_region),
        options=row.options,
    )


ONPREM_STATE_KEYS = {
    "AWS_ACCESS_KEY_ID": "OLF_STATE_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY": "OLF_STATE_SECRET_ACCESS_KEY",
}


def onprem_state_backend(deployment: str, *, endpoint: str, bucket: str, region: str) -> S3StateBackend:
    """A customer-owned store's backend for onprem's platform root. Such stores are path-style; the bucket is the
    customer's, so no default name is derived."""
    return S3StateBackend(
        provider="onprem",
        bucket=bucket,
        key_prefix=f"openlakeforge/{deployment}",
        region=region,
        endpoint=endpoint,
        options={**_COMPATIBLE_STORE_OPTIONS, "use_path_style": True},
    )


def onprem_state_credentials(environ: Mapping[str, str], *, require: bool = True) -> dict[str, str]:
    """The AWS-named variables Terraform's S3 backend and boto3 read. They come from `OLF_STATE_*` so the state
    store's keys stay apart from the data store's; with `require=False` an incomplete pair gives an empty mapping."""
    missing = [source for source in ONPREM_STATE_KEYS.values() if not environ.get(source)]
    if missing and require:
        raise DeploymentPreconditionError(
            f"the onprem S3 Terraform state backend needs {', '.join(missing)} in the environment. Nothing was changed."
        )
    return {} if missing else {target: environ[source] for target, source in ONPREM_STATE_KEYS.items()}


def with_account(provider: str, account: str | None, environ: Mapping[str, str]) -> Mapping[str, str]:
    """`environ` with the project the profile pins (`spec.provider.account`) under the variable every read uses.
    A shell naming another project is refused, so a stale variable cannot send a deploy or destroy elsewhere."""
    if account is None:
        return environ
    name = state_provider(provider).project_env
    current = environ.get(name)
    if current and current != account:
        raise DeploymentPreconditionError(
            f"{name} is {current!r} but spec.provider.account in the profile names {account!r}: "
            f"unset {name} or make them the same"
        )
    return {**environ, name: account}


def backend_credentials(provider: str, environ: Mapping[str, str]) -> dict[str, str]:
    """The AWS-named variables Terraform's S3 backend and boto3 read, filled from the provider's own variables."""
    row = state_provider(provider)
    missing = sorted(source for source in row.credentials.values() if not environ.get(source))
    if missing:
        raise DeploymentPreconditionError(
            f"the {provider} Terraform state backend needs {', '.join(missing)} in the environment"
        )
    credentials = {target: environ[source] for target, source in row.credentials.items()}
    project = environ.get(row.project_env)
    if row.project_scoped_key and project:
        # Without it, Object Storage serves the key's own default project, which can differ from the one named.
        credentials["AWS_ACCESS_KEY_ID"] += f"@{project}"
    return credentials


@dataclass(frozen=True)
class StateStatus:
    """What the store reports about the state. Holds names and flags only, never an object's content."""

    backend: S3StateBackend
    bucket_exists: bool
    versioning: str | None
    # True: the bucket is closed to everyone but the operator. Scaleway reads this from a bucket policy; OVHcloud has
    # none, so it reads the bucket ACL (private: its only grant is FULL_CONTROL to the owner). None: no bucket.
    policy: bool | None
    states: Mapping[str, bool]
    locks: Mapping[str, bool]

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.backend.as_dict(),
            "bucket_exists": self.bucket_exists,
            "versioning": self.versioning,
            "policy": self.policy,
            "states": dict(self.states),
            "locked": dict(self.locks),
        }


def s3_client(backend: S3StateBackend, credentials: Mapping[str, str]) -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        region_name=backend.region,
        endpoint_url=backend.endpoint,
        aws_access_key_id=credentials["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=credentials["AWS_SECRET_ACCESS_KEY"],
        # botocore's default CRC checksums are an AWS extension S3-compatible stores do not all accept. Standard
        # retries: one 500 from the store must not stop a deploy before Terraform runs (#1864). A
        # literal per client: botocore rewrites the dict it is given.
        config=Config(
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            retries={"mode": "standard", "max_attempts": 8},
        ),
    )


def ensure_state_bucket(backend: S3StateBackend, client: Any, *, owner_principal: str | None = None) -> StateStatus:
    """Create the bucket when it is missing, turn versioning on and, given the key's principal, close the bucket to
    every other principal; a second run changes nothing.

    Versioning is what makes a bad apply recoverable: restoring a previous `<scope>.tfstate` version is the
    recovery drill (#1599). The policy matters because a bucket without one is open to every principal whose IAM
    policy grants Object Storage on the project, and the platform's own storage identities hold exactly that
    (verified on Scaleway, 2026-12-07); the state names every resource the platform runs.
    """
    if not bucket_exists(client, backend.bucket):
        client.create_bucket(Bucket=backend.bucket, CreateBucketConfiguration={"LocationConstraint": backend.region})
    if client.get_bucket_versioning(Bucket=backend.bucket).get("Status") != "Enabled":
        client.put_bucket_versioning(Bucket=backend.bucket, VersioningConfiguration={"Status": "Enabled"})
    # Only a bucket with no policy gets one: an operator added to it later must keep their access.
    if owner_principal is not None and not _has_bucket_policy(client, backend.bucket):
        client.put_bucket_policy(Bucket=backend.bucket, Policy=json.dumps(owner_only_policy(backend, owner_principal)))
    return state_status(backend, client)


def _has_bucket_policy(client: Any, bucket: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        client.get_bucket_policy(Bucket=bucket)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "NoSuchBucketPolicy":
            return False
        raise
    return True


def _acl_is_private(client: Any, bucket: str) -> bool:
    """Whether the only grants are FULL_CONTROL to the bucket's owner. Read only: the ACL is never changed."""
    acl = client.get_bucket_acl(Bucket=bucket)
    owner = acl["Owner"]["ID"]
    return all(grant["Permission"] == "FULL_CONTROL" and grant["Grantee"].get("ID") == owner for grant in acl["Grants"])


def owner_only_policy(backend: S3StateBackend, principal: str) -> dict[str, Any]:
    return {
        "Version": "2023-04-17",
        "Id": "openlakeforge-terraform-state",
        "Statement": [
            {
                "Sid": "operator",
                "Effect": "Allow",
                "Principal": {"SCW": principal},
                "Action": ["s3:*"],
                "Resource": [backend.bucket, f"{backend.bucket}/*"],
            }
        ],
    }


def scaleway_key_principal(environ: Mapping[str, str]) -> str:
    """The IAM principal (`user_id:` or `application_id:`) that owns `SCW_ACCESS_KEY`, as bucket policies name it."""
    import requests

    response = requests.get(
        f"https://api.scaleway.com/iam/v1alpha1/api-keys/{environ['SCW_ACCESS_KEY']}",
        headers={"X-Auth-Token": environ["SCW_SECRET_KEY"]},
        timeout=30,
    )
    response.raise_for_status()
    key = response.json()
    if key.get("application_id"):
        return f"application_id:{key['application_id']}"
    return f"user_id:{key['user_id']}"


def state_status(backend: S3StateBackend, client: Any, scopes: tuple[str, ...] = STATE_SCOPES) -> StateStatus:
    # A customer-owned store has no provider row: who else may read its bucket is the customer's to judge.
    row = STATE_PROVIDERS.get(backend.provider)
    has_policies = row is not None and row.key_principal is not None
    if not bucket_exists(client, backend.bucket):
        absent = {scope: False for scope in scopes}
        policy = False if has_policies else None
        return StateStatus(backend, bucket_exists=False, versioning=None, policy=policy, states=absent, locks=absent)
    versioning = client.get_bucket_versioning(Bucket=backend.bucket).get("Status")
    if row is None:
        policy = None
    else:
        policy = _has_bucket_policy(client, backend.bucket) if has_policies else _acl_is_private(client, backend.bucket)
    return StateStatus(
        backend,
        bucket_exists=True,
        versioning=versioning,
        policy=policy,
        states={scope: _object_exists(client, backend.bucket, backend.key(scope)) for scope in scopes},
        locks={scope: _object_exists(client, backend.bucket, backend.key(scope) + _LOCK_SUFFIX) for scope in scopes},
    )


def conditional_writes_honoured(backend: S3StateBackend, client: Any) -> bool:
    """Whether the store refuses a second `If-None-Match: *` write with 412: what S3-native locking depends on.

    The probe key sits beside, never on, a state key or its `.tflock`, and is deleted whatever the answer."""
    from botocore.exceptions import ClientError

    key = f"{backend.key_prefix}/.olf-lock-probe"

    def write() -> None:
        client.put_object(Bucket=backend.bucket, Key=key, Body=b"", IfNoneMatch="*")

    try:
        write()
        try:
            write()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"PreconditionFailed", "412"}:
                return True
            raise
        return False
    finally:
        client.delete_object(Bucket=backend.bucket, Key=key)


def bucket_exists(client: Any, bucket: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        client.head_bucket(Bucket=bucket)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in {"404", "NoSuchBucket", "NotFound"}:
            return False
        if code in {"403", "AccessDenied", "Forbidden"}:
            raise DeploymentPreconditionError(
                f"state bucket {bucket!r} exists but these keys cannot read it; "
                "bucket names are global, so another account may own it"
            ) from exc
        raise
    return True


def _object_exists(client: Any, bucket: str, key: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise
    return True
