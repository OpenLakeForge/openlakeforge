"""The customer's S3-compatible store on onprem (#1697): its access key, its buckets, and the Secret pods read.

olf never creates or deletes a bucket or an object there, and the key travels environment -> kubectl stdin ->
Secret, never through the profile, Terraform variables, state or logs.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

from botocore.exceptions import BotoCoreError, ClientError

from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.deployment.local.config import LocalDeploymentConfig
from olf.common.tooling.toolkit import Toolkit
from olf.infra.s3 import s3_client

ACCESS_KEY_VARIABLE = "ONPREM_S3_ACCESS_KEY_ID"
SECRET_KEY_VARIABLE = "ONPREM_S3_SECRET_ACCESS_KEY"
# Every consumer reads this one Secret (local.external_s3_secret in environments/local/contracts.tf).
SECRET_NAME = "external-s3-creds"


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


def write_secrets(
    config: LocalDeploymentConfig, tools: Toolkit, credentials: tuple[str, str], *, env: Mapping[str, str]
) -> None:
    """The one key, in the shared namespace and every enabled stage's, under the name the contract gives the pods."""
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
