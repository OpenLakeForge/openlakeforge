"""Cloud (AWS/Azure) static platform Terraform orchestration.

Reuses `deployment.
charts.prepare_cached_chart`/`prepare_cached_dagster_chart_no_schema` and
`deployment.kube_ops` exactly as the local provider does; only the
Terraform variables differ by provider, routed through `CloudBackend`.
"""

from __future__ import annotations

from collections.abc import Mapping

from olf.common import log
from olf.common.deployment.charts import prepare_chart
from olf.common.deployment.errors import CommandExecutionError, DeploymentPreconditionError
from olf.common.profile import Provider
from olf.common.provider_traits import provider_traits
from olf.common.tooling.retry import RetryPolicy, run_with_retry
from olf.common.tooling.toolkit import Toolkit
from olf.infra.deployment import kube_ops
from olf.infra.deployment.cloud.backend import CloudBackend, FoundationFacts
from olf.infra.deployment.cloud.config import CloudDeploymentConfig
from olf.infra.deployment.cloud.state import init_terraform
from olf.infra.deployment.local.platform import (
    require_no_bucket_rename,
    require_no_shared_namespace_replacement,
    require_no_stage_removal,
)
from olf.infra.deployment.storage_resize import grow_seaweedfs_volumes, plan_storage_resize

_NAMESPACE_RESOURCE_ADDR = "kubernetes_namespace_v1.shared"
_POLARIS_JOB_PREFIXES = ("polaris-metastore-bootstrap-", "postgresql-credentials-")


def _retry_if_logging(description: str, policy: RetryPolicy):
    def _predicate(exc: CommandExecutionError, attempt: int) -> bool:
        if "Error acquiring the state lock" in exc.stderr:
            log.error(
                f"{description} failed: another operator holds the Terraform state lock; "
                "`olf infra state status` shows who."
            )
            return False
        if attempt < policy.max_attempts:
            delay = policy.delay_for_attempt(attempt)
            log.warn(f"{description} failed on attempt {attempt}/{policy.max_attempts}; retrying in {delay:g}s...")
        else:
            log.error(f"{description} failed after {attempt} attempt(s).")
        return True

    return _predicate


# Only the shared s3-cloud root runs Dex from this Secret; AWS and Azure take no GitHub sign-in.
_GITHUB_IDENTITY_PROVIDERS = (Provider.SCALEWAY, Provider.OVHCLOUD)


def require_github_oauth_secret(
    config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
) -> None:
    """Dex reads the GitHub App through `secretKeyRef`, and a cloud deploy cannot make it mid-apply (the browser step
    is `olf infra github connect`), so refuse before the apply. Only key names are read."""
    identity = config.context.topology.identity
    if config.context.provider not in _GITHUB_IDENTITY_PROVIDERS or identity is None or identity.github is None:
        return
    ref, namespace = identity.github.oauth_app_secret_ref, config.context.shared_namespace
    result = tools.kubectl.get(
        "secret",
        name=ref.name,
        namespace=namespace,
        output=r'go-template={{range $key, $_ := .data}}{{$key}}{{"\n"}}{{end}}',
        context=facts.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
        check=False,
    )
    if not result.ok:
        raise DeploymentPreconditionError(
            f"spec.identity.github needs the GitHub App Secret '{ref.name}' in namespace '{namespace}' "
            f"(docs/guides/identity/connect-github.md); kubectl could not read it: "
            f"{result.stderr.strip() or 'non-zero status'}. Run `olf infra github connect`, then re-run this deploy."
        )
    missing = {ref.client_id_key, ref.client_secret_key} - set(result.stdout.split())
    if missing:
        raise DeploymentPreconditionError(
            f"Secret '{ref.name}' in namespace '{namespace}' lacks key(s) {sorted(missing)}; "
            f"spec.identity.github.oauth_app_secret_ref names them. Re-run `olf infra github connect`."
        )


def require_acme_dns01_secret(
    config: CloudDeploymentConfig, tools: Toolkit, facts: FoundationFacts, *, env: Mapping[str, str]
) -> None:
    """The ClusterIssuer reads the Cloudflare token from cert-manager's cluster resource namespace, which is the shared
    namespace it is installed in. The operator makes the Secret (olf never sees the token), so refuse before the
    apply; only key names are read."""
    access = config.context.topology.access
    if config.context.provider not in _GITHUB_IDENTITY_PROVIDERS or access is None or access.acme_dns01 is None:
        return
    ref, namespace = access.acme_dns01, config.context.shared_namespace
    result = tools.kubectl.get(
        "secret",
        name=ref.secret_name,
        namespace=namespace,
        output=r'go-template={{range $key, $_ := .data}}{{$key}}{{"\n"}}{{end}}',
        context=facts.kube_context,
        kubeconfig=config.paths.kubeconfig_path,
        env=env,
        check=False,
    )
    # The platform apply adopts a namespace made first (the import block), so creating it by hand is safe.
    create = (
        f"kubectl create namespace {namespace}  # skip if it exists\n"
        f"kubectl -n {namespace} create secret generic {ref.secret_name} "
        f"--from-literal={ref.secret_key}=<cloudflare-api-token>"
    )
    if not result.ok:
        raise DeploymentPreconditionError(
            f"spec.access.acme_dns01 needs the Cloudflare token Secret '{ref.secret_name}' in namespace '{namespace}'; "
            f"kubectl could not read it: {result.stderr.strip() or 'non-zero status'}. "
            f"Create it, then re-run this deploy:\n{create}"
        )
    if ref.secret_key not in result.stdout.split():
        raise DeploymentPreconditionError(
            f"Secret '{ref.secret_name}' in namespace '{namespace}' lacks key '{ref.secret_key}', which "
            f"spec.access.acme_dns01.api_token_secret_ref names. Create it:\n{create}"
        )


def prepare_charts(config: CloudDeploymentConfig, tools: Toolkit, *, env: Mapping[str, str]) -> None:
    for setting in config.charts.values():
        prepare_chart(
            setting,
            helm=tools.helm,
            paths=config.paths,
            env=env,
            retry_policy=config.terraform.apply_retry,
        )


def platform_up(
    config: CloudDeploymentConfig,
    tools: Toolkit,
    backend: CloudBackend,
    facts: FoundationFacts,
    *,
    env: Mapping[str, str],
) -> None:
    require_github_oauth_secret(config, tools, facts, env=env)
    require_acme_dns01_secret(config, tools, facts, env=env)
    platform_dir = config.paths.platform_terraform_dir

    config.context.prepare_directories()
    prepare_charts(config, tools, env=env)

    log.step(f"Initializing Terraform {backend.scope} platform...")
    init_terraform(config, tools, platform_dir, env=env)

    require_no_stage_removal(config, tools, kube_context=facts.kube_context, env=env)
    require_no_shared_namespace_replacement(config, tools, kube_context=facts.kube_context, env=env)
    # AWS bucket names are not derived by the resolver (they keep their suffix, ADR 0004), so there is no rename
    # to guard.
    if provider_traits(config.context.topology.provider).self_hosted_object_store:
        require_no_bucket_rename(config, tools, env=env)
    plan_storage_resize(config, tools, kube_context=facts.kube_context, env=env)

    variables = backend.platform_apply_variables(config, facts)
    var_files = (str(config.terraform.var_file),) if config.terraform.var_file is not None else ()

    backend.before_platform_apply(config, tools, facts, env=env)
    if config.context.provider in _GITHUB_IDENTITY_PROVIDERS:
        # olf infra github connect made the namespace; s3-cloud adopts it with an import block in the apply, because
        # a CLI `terraform import` cannot plan this root's apply-time for_each keys on a fresh stack.
        if not kube_ops.state_has_resource(
            tools.terraform, platform_dir, _NAMESPACE_RESOURCE_ADDR, env=env
        ) and kube_ops.namespace_exists(
            tools.kubectl,
            config.context.shared_namespace,
            context=facts.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
        ):
            variables = {**variables, "adopt_shared_namespace": "true"}
    else:
        kube_ops.import_namespace_if_missing_in_state(
            tools.terraform,
            tools.kubectl,
            terraform_dir=platform_dir,
            resource_addr=_NAMESPACE_RESOURCE_ADDR,
            namespace=config.context.shared_namespace,
            var_files=var_files,
            variables=variables,
            context=facts.kube_context,
            kubeconfig=config.paths.kubeconfig_path,
            env=env,
        )

    def _apply_once() -> None:
        adopt = backend.before_platform_apply_attempt(
            config, tools, facts, platform_dir=platform_dir, var_files=var_files, variables=variables, env=env
        )
        if backend.cleanup_polaris_jobs_before_apply():
            for prefix in _POLARIS_JOB_PREFIXES:
                kube_ops.cleanup_failed_jobs_by_prefix(
                    tools.kubectl,
                    prefix,
                    namespace=config.context.shared_namespace,
                    context=facts.kube_context,
                    kubeconfig=config.paths.kubeconfig_path,
                    env=env,
                )
        tools.terraform.apply(platform_dir, var_files=var_files, variables={**variables, **(adopt or {})}, env=env)

    grow_seaweedfs_volumes(config, tools, kube_context=facts.kube_context, env=env)
    log.step(f"Applying Terraform {backend.scope} platform...")
    run_with_retry(
        _apply_once,
        policy=config.terraform.apply_retry,
        retry_if=_retry_if_logging("Terraform apply", config.terraform.apply_retry),
    )

    log.step(f"Static OpenLakeForge {backend.scope} platform is applied.")
