"""`CloudBackend` for OVHcloud Managed Kubernetes and Object Storage.

There is no OVHcloud CLI in the toolchain, so the account is reached over the REST API with the operator's IAM service
account (`OVH_CLIENT_ID` and `OVH_CLIENT_SECRET` in the process environment, never the profile, and never the
`ovh.conf` files the Terraform provider would fall back to). The images come from GHCR, so there is no registry login.
OVHcloud has no CLI step that writes a kubeconfig either: the foundation publishes it as a sensitive output.
"""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import requests
from botocore.exceptions import ClientError
from openlakeforge_core.stages import StageName

from olf.common import log
from olf.common.deployment.charts import TERRAFORM_VARIABLE_KEY
from olf.common.deployment.context import (
    alert_receiver_secrets_variables,
    bucket_variables,
    job_variables,
    observability_variables,
    shared_query_variables,
    source_egress_variables,
    topology_variables,
)
from olf.common.deployment.env_settings import env as _env
from olf.common.deployment.errors import DeploymentPreconditionError
from olf.common.node_sizes import load_node_pool
from olf.common.profile import BUCKET_LAYERS, bucket_name
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.access import access_variables, require_platform_api_image
from olf.infra.deployment.cloud.backend import FoundationFacts, api_access_variables, pinned_kubernetes_version
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.state import deployment_state_backend
from olf.infra.deployment.kube_ops import state_has_resource
from olf.infra.deployment.portforward import ForwardTarget
from olf.infra.s3 import count_object_versions

API = "https://eu.api.ovh.com/1.0"
TOKEN_URL = "https://www.ovh.com/auth/oauth2/token"
OPERATOR_SECRET_NAME = "ovhcloud-api-credentials"
# The platform identity's key, minted by the Job into the shared namespace: it alone reaches the Job's buckets.
PLATFORM_KEYS_OBJECT = "ovhcloud-platform-s3-creds"
# Not a namespace the platform root creates: Terraform cannot create one kubectl already made.
OPERATOR_NAMESPACE = "olf-operator"
NODE_POOL_ADDR = "ovh_cloud_project_kube_nodepool.this"
# The name infra/terraform/foundations/ovhcloud-mks/main.tf gives the pool.
NODE_POOL_NAME = "default"
# A new cluster installs for about 3 minutes; wait up to 15 for it, or its node pool, to be READY before importing it.
ADOPT_POLL_SECONDS = 15
ADOPT_ATTEMPTS = 60
# A gateway goes in about a minute; wait up to 5.
GATEWAY_POLL_SECONDS = 10
GATEWAY_ATTEMPTS = 30
_sleep = time.sleep
REQUIRED_ENV: tuple[str, ...] = (
    "OVH_CLIENT_ID",
    "OVH_CLIENT_SECRET",
    "OVH_CLOUD_PROJECT_SERVICE",
    "OVH_S3_ACCESS_KEY",
    "OVH_S3_SECRET_KEY",
)


class OvhcloudBackend:
    scope = "ovhcloud"

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        # The process environment, read when needed: the `CloudBackend` methods that build variables take no environ.
        self._environ = environ if environ is not None else os.environ
        # The platform key's client and the Job's buckets, kept from the count to the cleanup after the destroy.
        self._store: tuple[Any, list[str]] | None = None
        # The cluster's id, read while it still exists: once the foundation destroy deletes it, its gateway's name
        # (`k8s-cluster-<id>`) is all that is left of it.
        self._cluster_id: str | None = None

    def preflight(self, tools: Toolkit, *, env: Mapping[str, str]) -> None:
        missing = [name for name in REQUIRED_ENV if not env.get(name)]
        if missing:
            raise DeploymentPreconditionError(f"OVHcloud credentials are incomplete: set {', '.join(missing)}")
        # The token and API URLs here, and the key-minting Job's, are the EU ones.
        if _env(env, "OVH_ENDPOINT", "ovh-eu") != "ovh-eu":
            raise DeploymentPreconditionError("OVH_ENDPOINT must be ovh-eu: only ovh-eu is supported")
        try:
            token = _token(env)
            _get(f"/cloud/project/{env['OVH_CLOUD_PROJECT_SERVICE']}", token).raise_for_status()
        except (requests.RequestException, KeyError, ValueError) as exc:
            raise DeploymentPreconditionError(
                "OVHcloud did not accept OVH_CLIENT_ID and OVH_CLIENT_SECRET for the project in "
                f"OVH_CLOUD_PROJECT_SERVICE: {type(exc).__name__}"
            ) from exc

    def foundation_state_resource_addr(self) -> str:
        return "ovh_cloud_project_kube.this"

    def _foundation_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        topology = config.context.topology
        # The shared Trino's size (the largest stage's) sizes the pool: nothing else scales.
        pool = load_node_pool(config.context.paths.distribution_root, self.scope, topology.query_size)
        return {
            "ovh_endpoint": _env(environ, "OVH_ENDPOINT", "ovh-eu"),
            "service_name": environ["OVH_CLOUD_PROJECT_SERVICE"],
            "region": str(topology.region),
            "cluster_name": f"k8s-{topology.profile_name}",
            "flavor_name": pool.node_type,
            "node_count": str(pool.node_count),
            **pinned_kubernetes_version(config),
            **api_access_variables(config),
        }

    def foundation_apply_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        # Checked before the cluster exists, so a deployment that cannot place its image costs nothing; destroy
        # never needs it.
        _require_project_repository(config.images.project_code_repository)
        return self._foundation_variables(config, environ)

    def foundation_destroy_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        return self._foundation_variables(config, environ)

    def foundation_tfvars_file(
        self, environ: Mapping[str, str], *, repo_root: Path, foundation_terraform_dir: Path
    ) -> Path | None:
        return None

    def resolve_foundation_facts(
        self, tools: Toolkit, *, foundation_terraform_dir: Path, env: Mapping[str, str]
    ) -> FoundationFacts:
        terraform = tools.terraform
        return FoundationFacts(
            cluster_name=terraform.output_raw(foundation_terraform_dir, "cluster_name", env=env),
            kube_context=terraform.output_raw(foundation_terraform_dir, "kube_context", env=env),
            project_code_repository="",
            kubeconfig=terraform.output_raw(foundation_terraform_dir, "kubeconfig", env=env),
        )

    def cluster_reachable(self, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]) -> bool:
        # A live check: a stale kubeconfig output outlives a deleted cluster. The listing holds IDs, so each is read.
        try:
            match = _scan_clusters(env, _token(env), facts.cluster_name)[0]
        except (requests.RequestException, KeyError, ValueError):
            return False
        # The foundation destroy asks this first, so the id is known when the cluster's gateway is cleaned up.
        self._cluster_id = match[0] if match is not None else None
        return match is not None

    def check_foundation_state(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, environ: Mapping[str, str], env: Mapping[str, str]
    ) -> None:
        return None

    def adopt_untracked_foundation(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
    ) -> bool:
        """The provider polls the new cluster while it installs (~3 min), the API answers 500 meanwhile, and the
        provider gives up: the cluster exists, billed, and Terraform never recorded it. Wait for it and import it.
        The same goes for the node pool of a cluster that is recorded."""
        terraform_dir = config.paths.foundation_terraform_dir
        if state_has_resource(tools.terraform, terraform_dir, self.foundation_state_resource_addr(), env=env):
            return self._adopt_untracked_node_pool(config, tools, env=env)
        variables = self.foundation_apply_variables(config, env)
        service = variables["service_name"]
        token = _token(env)
        match: tuple[str, str] | None = None
        pending: list[str] = []
        for _ in range(ADOPT_ATTEMPTS):
            try:
                match, pending = _scan_clusters(env, token, variables["cluster_name"])
            except requests.HTTPError:
                # A failed listing is not an empty project: ask again rather than give up on a cluster installing.
                _sleep(ADOPT_POLL_SECONDS)
                continue
            # A cluster that answers 500 may be ours still installing, from this run or an interrupted one: wait
            # until its name is readable rather than apply and make a second, billed cluster.
            if match is None and not pending:
                return False
            if match is not None and match[1] == "READY":
                log.step(f"Adopting OVHcloud cluster {match[0]} that Terraform did not record...")
                self._import(config, tools, self.foundation_state_resource_addr(), f"{service}/{match[0]}", env=env)
                return True
            _sleep(ADOPT_POLL_SECONDS)
        # A cluster that answers 500 has no readable name yet, so its id is all there is to name.
        named = [match[0]] if match is not None else pending
        if not named:
            raise DeploymentPreconditionError(
                "the OVHcloud cluster listing kept failing, so olf cannot tell whether this deployment's cluster "
                "exists: rerun the deploy once the OVHcloud API answers"
            )
        raise DeploymentPreconditionError(
            f"OVHcloud cluster {', '.join(named)} is not READY after {ADOPT_ATTEMPTS * ADOPT_POLL_SECONDS} seconds: "
            "it may be this deployment's cluster still installing, or another one that is broken. Check it in the "
            "OVHcloud control panel, wait or delete it, then rerun the deploy"
        )

    def _adopt_untracked_node_pool(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
    ) -> bool:
        terraform_dir = config.paths.foundation_terraform_dir
        if state_has_resource(tools.terraform, terraform_dir, NODE_POOL_ADDR, env=env):
            return False
        # The id comes from the state, not from a cluster name: only the recorded cluster's pools are ever read.
        cluster_id = _recorded_cluster_id(tools.terraform.state_pull(terraform_dir, env=env))
        service = env["OVH_CLOUD_PROJECT_SERVICE"]
        token = _token(env)
        found = "its node pools could not be listed"
        for _ in range(ADOPT_ATTEMPTS):
            try:
                listing = _get(f"/cloud/project/{service}/kube/{cluster_id}/nodepool", token)
                if listing.status_code == 404:  # the cluster was deleted outside Terraform, whose plan handles that
                    return False
                listing.raise_for_status()
                pool = next((pool for pool in listing.json() if pool.get("name") == NODE_POOL_NAME), None)
            except requests.RequestException:
                _sleep(ADOPT_POLL_SECONDS)
                continue
            if pool is None:
                return False
            if pool.get("status") == "READY":
                log.step(f"Adopting OVHcloud node pool {pool['id']} that Terraform did not record...")
                self._import(config, tools, NODE_POOL_ADDR, f"{service}/{cluster_id}/{pool['id']}", env=env)
                return True
            found = f"its node pool {pool['id']} is {pool.get('status')}, not READY"
            _sleep(ADOPT_POLL_SECONDS)
        raise DeploymentPreconditionError(
            f"OVHcloud cluster {cluster_id}: {found}, after {ADOPT_ATTEMPTS * ADOPT_POLL_SECONDS} seconds. Terraform "
            "has no record of a pool there. Check the cluster in the OVHcloud control panel, then rerun the deploy"
        )

    def _import(
        self, config: CloudDeploymentConfig, tools: Toolkit, address: str, resource_id: str, *, env: Mapping[str, str]
    ) -> None:
        var_file = config.terraform.foundation_var_file
        tools.terraform.import_resource(
            config.paths.foundation_terraform_dir,
            address,
            resource_id,
            var_files=(str(var_file),) if var_file is not None else (),
            variables=self.foundation_apply_variables(config, env),
            env=env,
        )

    def update_kubeconfig(
        self, tools: Toolkit, facts: FoundationFacts, *, kubeconfig_path: Path, env: Mapping[str, str]
    ) -> None:
        if not facts.kubeconfig:
            raise DeploymentPreconditionError(
                "the OVHcloud foundation published an empty kubeconfig output. If a destroy stopped partway, run "
                "the destroy again; otherwise re-run the foundation apply"
            )
        # The file embeds cluster credentials: created 0600 and never widened.
        fd = os.open(kubeconfig_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(facts.kubeconfig)

    def registry_login(
        self, tools: Toolkit, facts: FoundationFacts, *, repository: str, env: Mapping[str, str]
    ) -> None:
        return None

    def before_platform_apply(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        """The store module's key-minting Job reads the service account from this Secret, so it is in the cluster
        before the apply. It goes on stdin, never argv, into a namespace of its own that the platform root never
        manages; the Job runs there too, since a Secret reference cannot cross namespaces."""
        namespace = OPERATOR_NAMESPACE
        manifest = {
            "apiVersion": "v1",
            "kind": "List",
            "items": [
                {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}},
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": OPERATOR_SECRET_NAME, "namespace": namespace},
                    "stringData": {
                        "OVH_CLIENT_ID": env["OVH_CLIENT_ID"],
                        "OVH_CLIENT_SECRET": env["OVH_CLIENT_SECRET"],
                    },
                },
            ],
        }
        tools.kubectl.apply_from_manifest(
            json.dumps(manifest), context=facts.kube_context, kubeconfig=config.paths.kubeconfig_path, env=env
        )

    def bucket_object_counts(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> dict[str, int]:
        """The buckets the key-minting Job made, counted with the platform key. That key is in a Secret the platform
        destroy removes, so its client is kept here for `after_platform_destroy`, which empties and deletes them."""
        topology = config.context.topology
        profile = topology.profile_name
        namespace = config.context.shared_namespace
        notice = (
            f"The platform key in Secret {PLATFORM_KEYS_OBJECT!r} (namespace {namespace!r}) cannot be used, so the "
            f"buckets and users the key-minting Job made are left alone. Remove any {profile}-ops and "
            f"{profile}-<stage>-<layer> buckets and 'openlakeforge:{profile}:*' users by hand: "
            "docs/reference/storage-identities.md#ovhcloud-object-storage"
        )
        # Only the names the Job makes, for every stage (one disabled since keeps its buckets and their owner): a
        # prefix match would take another deployment's `<profile>-x-...` buckets.
        ours = [topology.ops_bucket_name()] + [
            bucket_name(profile, stage, layer) for stage in StageName for layer in BUCKET_LAYERS
        ]
        keys = {}
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            result = tools.kubectl.get(
                "secret",
                name=PLATFORM_KEYS_OBJECT,
                namespace=namespace,
                output=f"jsonpath={{.data.{name}}}",
                context=facts.kube_context,
                kubeconfig=config.paths.kubeconfig_path,
                env=env,
                check=False,
            )
            if result.returncode != 0 or not result.stdout.strip():
                # Nothing can empty what is left once the foundation goes: stop here if anything is.
                _require_nothing_left(env, profile, ours, _object_store_region(topology.region or "").upper(), notice)
                return {}
            keys[name] = base64.b64decode(result.stdout).decode("utf-8")
        client = _s3_client(keys, _object_store_region(topology.region or ""))
        try:
            listed = {bucket["Name"] for bucket in client.list_buckets()["Buckets"]}
            # Names come from `ours`, not the listing: what came back on the platform key is not logged.
            buckets = [name for name in ours if name in listed]
        except ClientError as error:
            # A rerun after a partial destroy: the key belongs to a user already deleted. Any other failure stops
            # destroy, which then still holds the key to retry with.
            if error.response.get("Error", {}).get("Code") != "InvalidAccessKeyId":
                raise
            log.warn(notice)
            return {}
        self._store = (client, buckets)
        return {name: count_object_versions(client, name) for name in buckets}

    def before_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> None:
        return None  # the Job's buckets and users go after the platform destroy

    def after_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> None:
        """Remove what the key-minting Job made outside Terraform: its buckets, then its users. The platform destroy
        has removed the writers by now, so nothing refills a bucket. Objects go only once the operator confirmed."""
        if self._store is None:  # the platform key was unusable: bucket_object_counts told the operator
            return
        client, buckets = self._store
        profile = config.context.topology.profile_name
        for name in buckets:
            try:
                if empty_buckets:
                    log.step(f"Deleting every object version in bucket {name}...")
                    _empty_bucket(client, name)
                log.step(f"Deleting bucket {name}...")
                client.delete_bucket(Bucket=name)
            except ClientError as error:
                # Gone already (a destroy that stopped part-way): go on to the next bucket and the users.
                if error.response.get("Error", {}).get("Code") not in {"404", "NoSuchBucket", "NotFound"}:
                    raise
                log.step(f"Bucket {name} is already gone.")
        # Users last: a bucket is private to its creator, so one left behind by a deleted user has no reader.
        token = _token(env)
        service = env["OVH_CLOUD_PROJECT_SERVICE"]
        headers = {"Authorization": f"Bearer {token}"}
        listing = _get(f"/cloud/project/{service}/user", token)
        listing.raise_for_status()
        # The listing came back on the API token, so it is not logged.
        log.step(f"Deleting the 'openlakeforge:{profile}:*' Public Cloud users...")
        for user in listing.json():
            if str(user.get("description", "")).startswith(f"openlakeforge:{profile}:"):
                requests.delete(
                    f"{API}/cloud/project/{service}/user/{user['id']}", headers=headers, timeout=30
                ).raise_for_status()

    def after_foundation_destroy(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        """MKS makes a `k8s-cluster-<id>` gateway and private network for the cluster's load balancer and keeps both
        when the cluster goes. The gateway bills hourly, and a project holds four: the fifth deployment's load
        balancer fails (#1813). Only this cluster's gateway goes, the destroy waits until it is gone, then its
        network goes."""
        if self._cluster_id is None:  # the cluster was already gone: no id names its gateway
            log.warn(
                "The OVHcloud cluster was not found before the destroy, so its k8s-cluster-<id> gateway and private "
                "network, if any, were not deleted: check the project's gateways and private networks"
            )
            return
        name = f"k8s-cluster-{self._cluster_id}"
        token = _token(env)
        base = f"/cloud/project/{env['OVH_CLOUD_PROJECT_SERVICE']}/region/{config.context.topology.region}/gateway"
        listing = _get(base, token)
        listing.raise_for_status()
        for gateway in listing.json():
            if gateway.get("name") != name:
                continue
            log.step(f"Deleting gateway {name}...")
            requests.delete(
                f"{API}{base}/{gateway['id']}", headers={"Authorization": f"Bearer {token}"}, timeout=30
            ).raise_for_status()
            for _ in range(GATEWAY_ATTEMPTS):
                if _get(f"{base}/{gateway['id']}", token).status_code == 404:
                    break
                _sleep(GATEWAY_POLL_SECONDS)
            else:
                log.warn(f"Gateway {name} was still there after {GATEWAY_ATTEMPTS * GATEWAY_POLL_SECONDS} seconds")
        networks = f"/cloud/project/{env['OVH_CLOUD_PROJECT_SERVICE']}/network/private"
        listing = _get(networks, token)
        listing.raise_for_status()
        for network in listing.json():
            if network.get("name") != name:
                continue
            log.step(f"Deleting private network {name}...")
            requests.delete(
                f"{API}{networks}/{network['id']}", headers={"Authorization": f"Bearer {token}"}, timeout=30
            ).raise_for_status()

    def before_platform_apply_attempt(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        platform_dir: Path,
        var_files: Sequence[Path | str],
        variables: Mapping[str, str],
        env: Mapping[str, str],
    ) -> None:
        return None

    def platform_apply_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        variables = self._platform_variables(config, facts)
        _require_project_repository(variables["project_code_image_repository"])
        require_platform_api_image(config, variables)
        return variables

    def _platform_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        from olf.infra.deployment.cloud.images import resolve_effective_images

        images = resolve_effective_images(config.images, facts)
        topology = config.context.topology
        state = deployment_state_backend(self.scope, topology.profile_name, topology.region, self._environ)
        return (
            topology_variables(config.context)
            | bucket_variables(config.context)
            | observability_variables(config.context)
            | alert_receiver_secrets_variables(config.context)
            | shared_query_variables(config.context)
            | job_variables(config.context)
            # Sizes the metrics volume: a managed store has none to size.
            | {"storage_size": topology.storage_size.value}
            | access_variables(config, self._environ)
            | source_egress_variables(config.context)
            | {
                "cloud_provider": self.scope,
                "foundation_state_bucket": state.bucket,
                "foundation_state_key": state.key("foundation"),
                "foundation_state_region": state.region,
                "operator_secret_name": OPERATOR_SECRET_NAME,
                "operator_secret_namespace": OPERATOR_NAMESPACE,
                "kubeconfig_path": str(config.paths.kubeconfig_path),
                "helm_repository_cache_path": str(config.paths.helm_repository_cache),
                "helm_repository_config_path": str(config.paths.helm_repository_config),
                "project_code_image_repository": images.project_code_repository,
                "project_code_image_tag": images.project_code_tag,
                "project_code_image_pull_policy": images.project_code_pull_policy,
                "project_code_image_revision": images.project_code_revision,
            }
            | {TERRAFORM_VARIABLE_KEY[setting.name]: str(setting.package_path) for setting in config.charts.values()}
        )

    def platform_destroy_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        # Not a subset: the root declares required variables (the state location, the image tag) that Terraform asks
        # for on destroy too. Destroy never refuses for a missing image repository.
        return self._platform_variables(config, facts)

    def cleanup_polaris_jobs_before_apply(self) -> bool:
        return False

    def forward_base_targets(self) -> tuple[ForwardTarget, ...]:
        return (ForwardTarget("trino", "svc/trino", 8080, 8080),)

    def artifact_transport(self) -> str:
        return "direct"


def _scan_clusters(env: Mapping[str, str], token: str, name: str) -> tuple[tuple[str, str] | None, list[str]]:
    """The project's cluster called `name` as (id, status), and the ids whose record would not answer (a cluster
    that is installing answers 500, so its name is unreadable). The listing holds ids, so each is read."""
    base = f"/cloud/project/{env['OVH_CLOUD_PROJECT_SERVICE']}/kube"
    listing = _get(base, token)
    listing.raise_for_status()
    match: tuple[str, str] | None = None
    unreadable: list[str] = []
    for cluster_id in listing.json():
        try:
            record = _get(f"{base}/{cluster_id}", token)
            body = record.json() if record.status_code == 200 else None
        except (requests.RequestException, ValueError):
            body = None
        if not isinstance(body, dict):
            unreadable.append(cluster_id)
        elif body.get("name") == name:
            match = (cluster_id, str(body.get("status")))
    return match, unreadable


def _recorded_cluster_id(state: str) -> str:
    return next(
        resource["instances"][0]["attributes"]["id"]
        for resource in json.loads(state)["resources"]
        if resource["type"] == "ovh_cloud_project_kube" and resource["name"] == "this"
    )


def _require_project_repository(repository: str) -> None:
    # No registry of OVHcloud's to fall back on: an empty name would reach Terraform and the image tag.
    if not repository:
        raise DeploymentPreconditionError(
            "OVHcloud needs a project-code image repository: set spec.project.image.repository in the profile "
            "or PROJECT_CODE_IMAGE_REPOSITORY"
        )


def _token(env: Mapping[str, str]) -> str:
    response = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": env["OVH_CLIENT_ID"],
            "client_secret": env["OVH_CLIENT_SECRET"],
            "scope": "all",
        },
        timeout=30,
    )
    response.raise_for_status()
    return response.json()["access_token"]


def _object_store_region(region: str) -> str:
    # The contracts.tf rule: "GRA11" is the S3 region "gra"; a region with a dash ("eu-west-par") is only lowercased.
    region = region.lower()
    return region if "-" in region else region.rstrip("0123456789")


def _s3_client(keys: Mapping[str, str], region: str) -> Any:
    import boto3

    from olf.infra.s3 import WHEN_REQUIRED_CHECKSUMS

    return boto3.Session(
        aws_access_key_id=keys["AWS_ACCESS_KEY_ID"], aws_secret_access_key=keys["AWS_SECRET_ACCESS_KEY"]
    ).client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.io.cloud.ovh.net",
        config=WHEN_REQUIRED_CHECKSUMS,
    )


def _empty_bucket(client: Any, bucket: str) -> None:
    for page in client.get_paginator("list_object_versions").paginate(Bucket=bucket):
        objects = [{"Key": o["Key"], "VersionId": o["VersionId"]} for o in page.get("Versions", [])]
        objects += [{"Key": o["Key"], "VersionId": o["VersionId"]} for o in page.get("DeleteMarkers", [])]
        if objects:
            client.delete_objects(Bucket=bucket, Delete={"Objects": objects, "Quiet": True})


def _require_nothing_left(env: Mapping[str, str], profile: str, ours: Sequence[str], region: str, notice: str) -> None:
    """With the platform key gone, ask the API (the operator's own credentials still work) whether the Job's buckets or
    users remain, and stop before the foundation goes if so."""
    token = _token(env)
    service = env["OVH_CLOUD_PROJECT_SERVICE"]
    containers = _get(f"/cloud/project/{service}/region/{region}/storage", token)
    containers.raise_for_status()
    users = _get(f"/cloud/project/{service}/user", token)
    users.raise_for_status()
    left = [name for name in ours if name in {str(item.get("name")) for item in containers.json()}]
    left += [
        f"user {user.get('description')}"
        for user in users.json()
        if str(user.get("description", "")).startswith(f"openlakeforge:{profile}:")
    ]
    if left:
        raise DeploymentPreconditionError(
            f"{notice}. Destroy stops before the foundation goes, because these are still there: {', '.join(left)}"
        )


def _get(path: str, token: str) -> requests.Response:
    return requests.get(API + path, headers={"Authorization": f"Bearer {token}"}, timeout=30)
