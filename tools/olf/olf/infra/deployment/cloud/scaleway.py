"""`CloudBackend` for Scaleway Kapsule and Object Storage.

There is no `scw` CLI in the toolchain, so the account is reached over the REST API with the operator's key
(`SCW_*` in the process environment, never the profile). The images come from GHCR, so there is no registry login.
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import requests
import yaml

from olf.common import log
from olf.common.deployment.context import bucket_variables
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.node_sizes import load_node_pool
from olf.common.terraform_state import backend_credentials, bucket_exists, scaleway_key_principal
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.backend import FoundationFacts, api_access_variables, pinned_kubernetes_version
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.s3_cloud import S3CloudBackend
from olf.infra.deployment.cloud.state import init_terraform
from olf.infra.deployment.kube_ops import state_has_resource
from olf.infra.s3 import count_object_versions, s3_client

API = "https://api.scaleway.com"
OPERATOR_SECRET_NAME = "scaleway-operator"
MIN_ROOT_VOLUME_GB = 20  # Kapsule's minimum root disk
REQUIRED_ENV = ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_PROJECT_ID", "SCW_DEFAULT_ORGANIZATION_ID")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ScalewayBackend(S3CloudBackend):
    scope = "scaleway"
    provider_name = "Scaleway"
    operator_secret_name = OPERATOR_SECRET_NAME
    operator_secret_env = ("SCW_SECRET_KEY",)

    def preflight(self, tools: Toolkit, *, env: Mapping[str, str]) -> None:
        missing = [name for name in REQUIRED_ENV if not env.get(name)]
        if missing:
            raise DeploymentPreconditionError(f"Scaleway credentials are incomplete: set {', '.join(missing)}")
        try:
            _get(f"/iam/v1alpha1/api-keys/{env['SCW_ACCESS_KEY']}", env).raise_for_status()
        except requests.RequestException as exc:
            raise DeploymentPreconditionError(
                f"Scaleway did not accept SCW_ACCESS_KEY and SCW_SECRET_KEY: {exc}"
            ) from exc

    def foundation_state_resource_addr(self) -> str:
        return "scaleway_k8s_cluster.this"

    def _foundation_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        topology = config.context.topology
        # The shared Trino's size (the largest stage's) sizes the pool: nothing else scales.
        pool = load_node_pool(config.context.paths.distribution_root, self.scope, topology.query_size)
        variables = {
            "region": topology.region or "",
            "project_id": environ["SCW_DEFAULT_PROJECT_ID"],
            "cluster_name": f"k8s-{topology.profile_name}",
            "private_network_name": f"pn-{topology.profile_name}",
            "node_type": pool.node_type,
            "node_count": str(pool.node_count),
            **pinned_kubernetes_version(config),
            **api_access_variables(config),
        }
        # Unset keeps Kapsule's default root disk, so an existing pool is not replaced.
        if root_volume := environ.get("SCW_ROOT_VOLUME_GB"):
            if not root_volume.isdigit() or int(root_volume) < MIN_ROOT_VOLUME_GB:
                raise DeploymentPreconditionError(
                    f"SCW_ROOT_VOLUME_GB must be a whole number of at least {MIN_ROOT_VOLUME_GB}, got {root_volume!r}"
                )
            variables["root_volume_size_gb"] = root_volume
        if tags := topology.tags:
            variables["tags"] = json.dumps([f"{key}={value}" for key, value in tags.items()])
        return variables

    def resolve_foundation_facts(
        self, tools: Toolkit, *, foundation_terraform_dir: Path, env: Mapping[str, str]
    ) -> FoundationFacts:
        terraform = tools.terraform
        contract = terraform.output_json(foundation_terraform_dir, "foundation_contract", env=env)
        return FoundationFacts(
            cluster_name=terraform.output_raw(foundation_terraform_dir, "cluster_name", env=env),
            kube_context=terraform.output_raw(foundation_terraform_dir, "kube_context", env=env),
            project_code_repository="",
            scaleway_region=contract["region"],
        )

    def cluster_reachable(self, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]) -> bool:
        try:
            return _get(_cluster_path(facts), env).status_code == 200
        except requests.RequestException:
            return False

    def update_kubeconfig(
        self, tools: Toolkit, facts: FoundationFacts, *, kubeconfig_path: Path, env: Mapping[str, str]
    ) -> None:
        response = _get(f"{_cluster_path(facts)}/kubeconfig", env)
        response.raise_for_status()
        document = yaml.safe_load(base64.b64decode(response.json()["content"]))
        # The API names the context admin@<cluster>; the platform root and every kubectl call use the foundation's.
        for context in document["contexts"]:
            if context["name"] == document["current-context"]:
                context["name"] = facts.kube_context
        document["current-context"] = facts.kube_context
        # The file embeds a cluster token: created 0600 and never widened.
        fd = os.open(kubeconfig_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            yaml.safe_dump(document, handle)

    def bucket_object_counts(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> dict[str, int]:
        assert facts.scaleway_region is not None  # foundation facts always carry it on Scaleway
        client = _s3_client(facts.scaleway_region, env)
        # Only the deployment's own buckets: the remote state bucket is never listed, let alone emptied.
        return {
            bucket: count_object_versions(client, bucket)
            for bucket in _store_buckets(bucket_variables(config.context))
            if bucket_exists(client, bucket)
        }

    def before_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> Mapping[str, str] | None:
        if not empty_buckets:
            return None
        # The provider reads `force_destroy` from state, so the buckets get it by a targeted apply before the destroy.
        emptying = {"empty_buckets_on_destroy": "true"}
        platform_dir = config.paths.platform_terraform_dir
        init_terraform(config, tools, platform_dir, env=env)
        tools.terraform.apply(
            platform_dir,
            variables=self.platform_destroy_variables(config, facts) | emptying,
            extra_args=(f"-target={_BUCKETS_ADDRESS}",),
            env=env,
        )
        return emptying

    def before_platform_apply_attempt(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        platform_dir: Path,
        variables: Mapping[str, str],
        env: Mapping[str, str],
    ) -> Mapping[str, str] | None:
        """Scaleway shows a new bucket late (#1707): the provider's read-back 404s and every retry hits
        `BucketAlreadyOwnedByYou`, and workloads write too early. So olf creates each missing bucket and waits
        until it is visible, then the apply adopts it with the root's import block: a CLI `terraform import` cannot
        plan this root's apply-time for_each keys on a fresh stack."""
        region = facts.scaleway_region
        assert region is not None  # foundation facts always carry it on Scaleway
        client = _s3_client(region, env)
        adopt: dict[str, str] = {}
        for bucket in _store_buckets(variables):
            address = f'module.scaleway_object_storage[0].scaleway_object_bucket.this["{bucket}"]'
            if state_has_resource(tools.terraform, platform_dir, address, env=env):
                continue
            if not bucket_exists(client, bucket):
                _create_and_await_bucket(client, bucket)
            log.step(f"Adopting existing bucket '{bucket}' into Terraform state in the apply...")
            adopt[bucket] = f"{region}/{bucket}@{env['SCW_DEFAULT_PROJECT_ID']}"
        return {"adopt_scaleway_buckets": json.dumps(adopt)} if adopt else None

    def _platform_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        tags = config.context.topology.tags
        return (
            super()._platform_variables(config, facts)
            | ({"tags": json.dumps(dict(tags))} if tags else {})
            | {
                "organization_id": self._environ["SCW_DEFAULT_ORGANIZATION_ID"],
                "admin_principal": scaleway_key_principal(self._environ),
            }
        )


_BUCKETS_ADDRESS = "module.scaleway_object_storage[0].scaleway_object_bucket.this"


def _s3_client(region: str, env: Mapping[str, str]) -> Any:
    # Project-scoped key, so HeadBucket looks in the project the import ID names.
    credentials = backend_credentials("scaleway", env)
    return s3_client(
        f"https://s3.{region}.scw.cloud",
        access_key_id=credentials["AWS_ACCESS_KEY_ID"],
        secret_access_key=credentials["AWS_SECRET_ACCESS_KEY"],
        region=region,
    )


def _store_buckets(variables: Mapping[str, str]) -> list[str]:
    # The same list as the root's local.store_bucket_names: every stage's layer buckets, then the ops bucket.
    stages = json.loads(variables["bucket_names"]).values()
    return [name for layers in stages for name in layers.values()] + [variables["ops_bucket_name"]]


def _get(path: str, env: Mapping[str, str]) -> requests.Response:
    return requests.get(API + path, headers={"X-Auth-Token": env["SCW_SECRET_KEY"]}, timeout=30)


def _cluster_path(facts: FoundationFacts) -> str:
    # The foundation names the context <cluster name>-<cluster UUID>, which is the only place the UUID is published.
    cluster_id = facts.kube_context.removeprefix(f"{facts.cluster_name}-")
    if not facts.scaleway_region or not _UUID.fullmatch(cluster_id):
        raise DeploymentPreconditionError(
            f"Scaleway foundation facts carry no cluster UUID or region (context {facts.kube_context!r}); "
            "re-run the foundation apply"
        )
    return f"/k8s/v1/regions/{facts.scaleway_region}/clusters/{cluster_id}"


_BUCKET_VISIBLE_POLLS = 3  # consecutive HeadBucket successes before the bucket counts as visible
_BUCKET_POLL_ATTEMPTS = 60
_BUCKET_POLL_SECONDS = 5  # 60 x 5s is the 5 minute bound


def _create_and_await_bucket(client: Any, bucket: str) -> None:
    from botocore.exceptions import ClientError

    log.step(f"Creating bucket '{bucket}' and waiting for Scaleway to show it (#1707)...")
    try:
        client.create_bucket(Bucket=bucket)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code == "BucketAlreadyExists":
            raise DeploymentPreconditionError(
                f"bucket {bucket!r} is owned by another Scaleway account; bucket names are global, "
                "so change the deployment name"
            ) from exc
        if code != "BucketAlreadyOwnedByYou":
            raise
    seen = 0
    for _ in range(_BUCKET_POLL_ATTEMPTS):
        seen = seen + 1 if bucket_exists(client, bucket) else 0
        if seen == _BUCKET_VISIBLE_POLLS:
            return
        time.sleep(_BUCKET_POLL_SECONDS)
    raise DeploymentPreconditionError(
        f"bucket {bucket!r} was created but is still not visible after "
        f"{_BUCKET_POLL_ATTEMPTS * _BUCKET_POLL_SECONDS}s (#1707); re-run the deploy once Scaleway shows it"
    )
