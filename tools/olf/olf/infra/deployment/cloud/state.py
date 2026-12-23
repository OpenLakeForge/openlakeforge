"""Remote Terraform state in the cloud deploy path (#1599): the one `terraform init` every cloud root goes through.

A root that declares `backend "s3" {}` keeps its state in the provider's Object Storage; the helpers here complete
that block at init and put the provider's keys in the Terraform environment. A root without one (AWS, Azure) is
initialised as before.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.terraform_state import (
    S3StateBackend,
    StateStatus,
    backend_credentials,
    bucket_exists,
    ensure_state_bucket,
    s3_client,
    s3_state_backend,
    state_provider,
)
from olf.common.tooling.terraform import declares_remote_backend, terraform_scope
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.config import CloudDeploymentConfig


def deployment_state_backend(
    provider: str, name: str, region: str | None, environ: Mapping[str, str]
) -> S3StateBackend:
    assert region, "profile validation requires a region for every cloud provider"
    return s3_state_backend(provider, deployment=name, region=region, environ=environ)


def local_foundation_state_missing(config: CloudDeploymentConfig) -> bool:
    """A remote foundation has no local state file to look for: Terraform's own output says whether it exists."""
    return not declares_remote_backend(config.paths.foundation_terraform_dir) and not (
        config.paths.foundation_state_path.is_file()
    )


def remote_foundation_missing(
    config: CloudDeploymentConfig, tools: Toolkit, resource_addr: str, *, env: Mapping[str, str]
) -> bool:
    """A remote foundation exists once its cluster is in the state; a bucket and an init alone are not one."""
    foundation_dir = config.paths.foundation_terraform_dir
    if not declares_remote_backend(foundation_dir):
        return False
    init_terraform(config, tools, foundation_dir, env=env)
    result = tools.terraform.state_show(foundation_dir, resource_addr, env=env, check=False)
    if result.returncode == 0:
        return False
    # Only Terraform's own "not there" answers mean no foundation; a failed read must not pass for one.
    if "No instance found" in result.stderr or "No state file was found" in result.stderr:
        return True
    raise DeploymentPreconditionError(
        f"could not read the remote foundation state for {resource_addr}: {result.stderr.strip()}"
    )


def init_terraform(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    terraform_dir: Path,
    *,
    env: Mapping[str, str],
    create_bucket: bool = False,
    stream_output: bool = True,
) -> None:
    """`terraform init`, with the backend file when the root keeps remote state. Never `-reconfigure`: moving a
    deployment to another bucket is the operator's decision, and Terraform asks for it by name."""
    if not declares_remote_backend(terraform_dir):
        tools.terraform.init(terraform_dir, env=env, stream_output=stream_output)
        return
    provider = config.context.provider.value
    topology = config.context.topology
    backend = deployment_state_backend(provider, topology.profile_name, topology.region, env)
    credentials = backend_credentials(provider, env)
    if create_bucket:
        ensure_versioned_bucket(backend, credentials, env)
    elif not bucket_exists(s3_client(backend, credentials), backend.bucket):
        # Read-only phases never create it: name the fix instead of letting `terraform init` fail on the backend.
        raise DeploymentPreconditionError(
            f"state bucket {backend.bucket!r} does not exist. For a new deployment, run `olf infra state init` "
            "first. If this deployment was applied before, its state is gone: restore the bucket before any "
            "deploy, or the foundation apply starts from an empty state"
        )
    path = backend.write_backend_config(terraform_scope(terraform_dir), config.paths.work_root / "terraform-backend")
    tools.terraform.init(
        terraform_dir,
        extra_args=(f"-backend-config={path}",),
        env={**env, **credentials},
        stream_output=stream_output,
    )


def ensure_versioned_bucket(
    backend: S3StateBackend, credentials: Mapping[str, str], env: Mapping[str, str]
) -> StateStatus:
    principal = state_provider(backend.provider).key_principal
    status = ensure_state_bucket(
        backend, s3_client(backend, credentials), owner_principal=principal(env) if principal else None
    )
    # Versioning is the recovery path for a bad apply, so a bucket that cannot keep versions is not a state bucket.
    if status.versioning != "Enabled":
        raise DeploymentPreconditionError(
            f"state bucket {backend.bucket!r} does not keep object versions (versioning: {status.versioning}); "
            "refusing to keep Terraform state in it"
        )
    return status
