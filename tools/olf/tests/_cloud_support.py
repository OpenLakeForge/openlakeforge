"""Test-only `CloudBackend` fake shared by `cloud/*` lifecycle tests.

Deliberately not `conftest.py` for the same reason `_tooling_support.py`
isn't: this only serves the cloud deployment tests.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml
from _local_config_support import _PIN, _write_full_catalog
from _tooling_support import RecordingRunner
from botocore.exceptions import ClientError

from olf.common.deployment.context import DeploymentContext
from olf.common.profile import (
    AccessSpec,
    DeploymentProfile,
    Preset,
    Provider,
    ProviderSpec,
    StageName,
    StageSpec,
    legacy_single_stage_topology,
    resolve_topology,
    validate_deployment_profile,
)
from olf.common.tooling.process import CommandResult
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.portforward import ForwardTarget

# What Scaleway's deploy path reads from the process environment.
SCALEWAY_ENV = {
    "SCW_ACCESS_KEY": "SCWXXXXXXXXXXXXXXXXX",
    "SCW_SECRET_KEY": "scw-secret-key-value",
    "SCW_DEFAULT_PROJECT_ID": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    "SCW_DEFAULT_ORGANIZATION_ID": "99999999-8888-7777-6666-555555555555",
}

# What OVHcloud's deploy path reads from the process environment.
OVHCLOUD_ENV = {
    "OVH_CLIENT_ID": "ovh-client-id",
    "OVH_CLIENT_SECRET": "ovh-client-secret-value",
    "OVH_CLOUD_PROJECT_SERVICE": "0123456789abcdef0123456789abcdef",
    "OVH_S3_ACCESS_KEY": "ovh-s3-access",
    "OVH_S3_SECRET_KEY": "ovh-s3-secret-value",
}


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code}}, "op")


class FakeObjectStore:
    """The few Object Storage calls the state bucket takes, kept in memory."""

    def __init__(self, *, versioning_sticks: bool = True) -> None:
        self.buckets: dict[str, str] = {}
        self.policies: set[str] = set()
        self.versioning_sticks = versioning_sticks

    def head_bucket(self, Bucket: str) -> None:
        if Bucket not in self.buckets:
            raise _client_error("404")

    def create_bucket(self, Bucket: str, CreateBucketConfiguration: dict) -> None:
        self.buckets[Bucket] = ""

    def get_bucket_versioning(self, Bucket: str) -> dict:
        return {"Status": self.buckets[Bucket]} if self.buckets[Bucket] else {}

    def put_bucket_versioning(self, Bucket: str, VersioningConfiguration: dict) -> None:
        if self.versioning_sticks:
            self.buckets[Bucket] = VersioningConfiguration["Status"]

    def get_bucket_policy(self, Bucket: str) -> dict:
        if Bucket not in self.policies:
            raise _client_error("NoSuchBucketPolicy")
        return {}

    def put_bucket_policy(self, Bucket: str, Policy: str) -> None:
        self.policies.add(Bucket)

    def head_object(self, Bucket: str, Key: str) -> None:
        raise _client_error("404")


@dataclass
class FakeCloudBackend:
    scope: str = "fake"
    calls: list[str] = field(default_factory=list)
    cluster_reachable_result: bool = True
    cleanup_polaris: bool = False
    transport: str = "port-forward"
    facts: FoundationFacts | None = None
    manifest_paths: list[Path] = field(default_factory=list)
    adopt_results: list[bool] = field(default_factory=list)  # one answer per adopt_untracked_foundation call
    bucket_counts: dict[str, int] = field(default_factory=dict)  # what bucket_object_counts finds

    def preflight(self, tools: Toolkit, *, env: Mapping[str, str]) -> None:
        self.calls.append("preflight")

    def foundation_state_resource_addr(self) -> str:
        return "fake_cluster.this"

    def foundation_apply_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        self.calls.append("foundation_apply_variables")
        return {"cluster_name": "fake-cluster"}

    def foundation_destroy_variables(self, config: CloudDeploymentConfig, environ: Mapping[str, str]) -> dict[str, str]:
        self.calls.append("foundation_destroy_variables")
        return {"cluster_name": "fake-cluster"}

    def resolve_foundation_facts(
        self,
        tools: Toolkit,
        *,
        foundation_terraform_dir: Path,
        env: Mapping[str, str],
    ) -> FoundationFacts:
        self.calls.append("resolve_foundation_facts")
        return self.facts or FoundationFacts(
            cluster_name="fake-cluster",
            kube_context="fake-cluster",
            project_code_repository="registry/project-code",
        )

    def require_nodes_schedulable(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        self.calls.append("require_nodes_schedulable")

    def cluster_reachable(self, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]) -> bool:
        self.calls.append("cluster_reachable")
        return self.cluster_reachable_result

    def update_kubeconfig(
        self,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        kubeconfig_path: Path,
        env: Mapping[str, str],
    ) -> None:
        self.calls.append("update_kubeconfig")

    def registry_login(
        self,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        repository: str,
        env: Mapping[str, str],
    ) -> None:
        self.calls.append("registry_login")

    def before_platform_apply(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> None:
        self.calls.append("before_platform_apply")

    def check_foundation_state(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, environ: Mapping[str, str], env: Mapping[str, str]
    ) -> None:
        self.calls.append("check_foundation_state")

    def adopt_untracked_foundation(
        self, config: CloudDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]
    ) -> bool:
        return self.adopt_results.pop(0) if self.adopt_results else False

    def bucket_object_counts(
        self, config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
    ) -> dict[str, int]:
        self.calls.append("bucket_object_counts")
        return self.bucket_counts

    def before_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> None:
        self.calls.append(f"before_platform_destroy(empty_buckets={empty_buckets})")

    def after_platform_destroy(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        empty_buckets: bool,
        env: Mapping[str, str],
    ) -> None:
        self.calls.append(f"after_platform_destroy(empty_buckets={empty_buckets})")

    def before_foundation_destroy(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        self.calls.append("before_foundation_destroy")

    def after_foundation_destroy(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        self.calls.append("after_foundation_destroy")

    def report_foundation_leftovers(self, config: CloudDeploymentConfig, *, env: Mapping[str, str]) -> None:
        self.calls.append("report_foundation_leftovers")

    def before_platform_apply_attempt(
        self,
        config: CloudDeploymentConfig,
        tools: Toolkit,
        facts: FoundationFacts,
        *,
        platform_dir: Path,
        variables: Mapping[str, str],
        env: Mapping[str, str],
    ) -> None:
        return None

    def platform_apply_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        self.calls.append("platform_apply_variables")
        return {"namespace": config.namespace}

    def platform_destroy_variables(self, config: CloudDeploymentConfig, facts: FoundationFacts) -> dict[str, str]:
        self.calls.append("platform_destroy_variables")
        return {"namespace": config.namespace}

    def cleanup_polaris_jobs_before_apply(self) -> bool:
        return self.cleanup_polaris

    def forward_base_targets(self) -> tuple[ForwardTarget, ...]:
        return (ForwardTarget("trino", "svc/trino", 8080, 8080),)

    def artifact_transport(self) -> str:
        return self.transport


def scaleway_context(repo_root: Path) -> DeploymentContext:
    """A Scaleway context whose profile names fr-par, as every cloud profile must name its region."""
    profile = DeploymentProfile(
        name="legacy",
        provider=ProviderSpec(type=Provider.SCALEWAY, region="fr-par"),
        preset=Preset.SLIM,
        stages=(StageSpec(name=StageName.DEV),),
    )
    return DeploymentContext.scaleway(repo_root=repo_root, topology=resolve_topology(profile))


def published_access_config(repo_root: Path, provider: Provider) -> CloudDeploymentConfig:
    """A Scaleway or OVHcloud config with a public domain, ACME and an issuer (#1626)."""
    identity = yaml.safe_load((Path(__file__).parent / "fixtures/profiles/valid_github_identity.yaml").read_text())
    document = {
        "apiVersion": "openlakeforge.io/v1beta1",
        "kind": "DeploymentProfile",
        "metadata": {"name": "acme"},
        "spec": {
            "provider": {"type": provider.value, "region": "fr-par" if provider == Provider.SCALEWAY else "GRA11"},
            "preset": "slim",
            "stages": {"dev": {"enabled": True}},
            "access": {"base_domain": "data.example.com", "acme_email": "ops@example.com"},
            "identity": identity["spec"]["identity"],
        },
    }
    build = DeploymentContext.scaleway if provider == Provider.SCALEWAY else DeploymentContext.ovhcloud
    context = build(repo_root=repo_root, topology=resolve_topology(validate_deployment_profile(document)))
    return CloudDeploymentConfig.from_environment({}, context=context)


def unpublished_access_config(repo_root: Path, provider: Provider) -> CloudDeploymentConfig:
    """A Scaleway or OVHcloud config whose profile asks for unpublished `*.localhost` access (#1673)."""
    profile = DeploymentProfile(
        name="legacy",
        provider=ProviderSpec(type=provider, region="fr-par" if provider == Provider.SCALEWAY else "GRA11"),
        preset=Preset.SLIM,
        stages=(StageSpec(name=StageName.DEV),),
        access=AccessSpec(base_domain="olf.localhost", tls="none"),
    )
    build = DeploymentContext.scaleway if provider == Provider.SCALEWAY else DeploymentContext.ovhcloud
    context = build(repo_root=repo_root, topology=resolve_topology(profile))
    return CloudDeploymentConfig.from_environment({}, context=context)


def sized_cloud_config(repo_root: Path, provider: Provider, **stage_sizes: str) -> CloudDeploymentConfig:
    """A Scaleway or OVHcloud config whose enabled stages (`dev`, `uat`, `prod`) carry the given `query.size`."""
    document = {
        "apiVersion": "openlakeforge.io/v1beta1",
        "kind": "DeploymentProfile",
        "metadata": {"name": "sized"},
        "spec": {
            "provider": {"type": provider.value, "region": "fr-par" if provider == Provider.SCALEWAY else "GRA11"},
            "preset": "slim",
            "project": {"image": {"repository": "ghcr.io/acme/code"}},
            "stages": {name: {"enabled": True, "query": {"size": size}} for name, size in stage_sizes.items()},
        },
    }
    build = DeploymentContext.scaleway if provider == Provider.SCALEWAY else DeploymentContext.ovhcloud
    context = build(repo_root=repo_root, topology=resolve_topology(validate_deployment_profile(document)))
    return CloudDeploymentConfig.from_environment({}, context=context)


class FoundationStateRunner(RecordingRunner):
    """Terraform answers for a foundation whose destroy stopped partway.

    `resources` stay in the state while the root outputs are gone, until an `apply -refresh-only` brings the outputs
    back and drops `refresh_drops`. kubectl fails with `namespace_error` when it is set.
    """

    def __init__(
        self,
        resources: Sequence[str],
        *,
        outputs_present: bool = False,
        refresh_drops: Sequence[str] = (),
        namespace_error: str = "",
    ) -> None:
        super().__init__()
        self.resources = list(resources)
        self.outputs_present = outputs_present
        self.refresh_drops = tuple(refresh_drops)
        self.namespace_error = namespace_error

    def run(self, command, **kwargs):  # type: ignore[override]
        super().run(command, **kwargs)
        argv = list(command.argv) if hasattr(command, "argv") else [str(part) for part in command]
        stdout, stderr, returncode = "", "", 0
        if "kubectl" in argv[0]:
            if self.namespace_error:
                stderr, returncode = self.namespace_error, 1
        elif argv[2:4] == ["state", "show"]:
            if argv[4] not in self.resources:
                stderr, returncode = "No instance found for the given address", 1
        elif argv[2:4] == ["state", "list"]:
            if self.resources:
                stdout = "\n".join(self.resources)
            else:
                stderr, returncode = "No state file was found!", 1
        elif argv[2:4] == ["output", "-raw"]:
            # Terraform 1.11 exits 0 here and prints its warning on stdout.
            stdout = "fake-cluster" if self.outputs_present else "Warning: No outputs found"
        elif argv[2:4] == ["output", "-json"]:
            if self.outputs_present:
                stdout = '"fake-cluster"'
            else:
                stderr, returncode = f'Error: Output "{argv[4]}" not found', 1
        elif argv[2] == "apply" and "-refresh-only" in argv:
            self.outputs_present = True
            self.resources = [name for name in self.resources if name not in self.refresh_drops]
        return CommandResult(
            argv=tuple(argv), returncode=returncode, stdout=stdout, stderr=stderr, duration_seconds=0.0
        )


def with_tags(config: CloudDeploymentConfig, tags: Mapping[str, str]) -> CloudDeploymentConfig:
    """`config` for a profile whose `spec.provider.tags` is `tags`."""
    topology = replace(config.context.topology, tags=tags)
    return replace(config, context=replace(config.context, topology=topology))


def _published_cloud_config(
    tmp_path: Path, environ: dict[str, str] | None = None, *, project=None
) -> CloudDeploymentConfig:
    catalog = _write_full_catalog(tmp_path)
    catalog.write_text(catalog.read_text() + f"  images:\n    project_code: {_PIN}\n")
    topology = replace(legacy_single_stage_topology(provider=Provider.AWS, preset=Preset.SLIM), project=project)
    context = DeploymentContext.aws(repo_root=tmp_path, distribution_root=tmp_path, topology=topology)
    return CloudDeploymentConfig.from_environment(environ or {}, context=context)
