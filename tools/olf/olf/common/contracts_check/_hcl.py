"""Terraform HCL checks: parsed `contracts.tf`/`main.tf` and applied provider contracts."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import hcl2

from olf.common import contract_state
from olf.common.contracts_check._report import CheckResult

# Terraform environment roots that carry a `contracts.tf` provider-contract
# surface (ADR-defined; local, azure-poc, aws-poc and the shared s3-cloud root).
_ENVIRONMENT_ROOTS = ("local", "azure-poc", "aws-poc", "s3-cloud")

# The shared module that declares the cross-field checks for roots migrated to it.
_SHARED_CONTRACT_MODULE = "contracts/provider-contract"

# Every `provider_contracts` capability local that `contracts.tf` must
# declare in each environment (order matches `provider_contracts`' keys).
_REQUIRED_CONTRACT_LOCALS = (
    "foundation_contract",
    "kubernetes_platform_contract",
    "storage_contract",
    "metadata_database_contract",
    "catalog_contract",
    "query_contract",
    "orchestration_contract",
    "governance_contract",
    "reporting_contract",
    "artifact_registry_contract",
    "artifact_bucket_contract",
    "artifact_contract",
    "secrets_contract",
    "identity_contract",
    "access_contract",
    "observability_contract",
    "provider_contracts",
)

# The shared module assembles these from the root's inputs, so a root that calls it declares no local for them.
_SHARED_MODULE_CONTRACT_LOCALS = frozenset(
    {
        "kubernetes_platform_contract",
        "artifact_registry_contract",
        "artifact_bucket_contract",
        "artifact_contract",
        "secrets_contract",
        "identity_contract",
        "access_contract",
        "observability_contract",
    }
)

# Stage-scoped contract locals. Required of every root: all three now index
# their per-stage service instances -- Dagster included -- off these.
_REQUIRED_STAGE_CONTRACT_LOCALS = (
    "stage_metadata_database_contracts",
    "selected_stage_analytics",
)

# Stage-topology locals every root derives in `main.tf` rather than in its
# contract surface.
_REQUIRED_TOPOLOGY_LOCALS = (
    "enabled_stages",
    "analytics_stages",
    "governance_enabled",
    "stage_namespaces",
    "stage_service_accounts",
    "stage_databases",
    "selected_stage",
)

# Cross-field invariants each environment's `contracts.tf` must declare as a
# native Terraform `check` block (ADR-defined; these only evaluate under
# `terraform plan`/`apply`, so this tier only confirms they are declared).
#
# The stage-isolation invariants are required of every root: without a
# namespace per stage, its service instances pinned to it, and a metadata
# database nobody else holds, two stages' Dagster run history and schedule
# state mix.
_REQUIRED_STAGE_CONTRACT_CHECKS = (
    "stage_namespaces_are_distinct",
    "stage_services_stay_in_their_own_stage",
    "stage_metadata_state_is_not_shared",
)

# The "adapters are explicit" check is named per-provider; the OpenMetadata
# FQN check only applies where a Polaris-backed catalog names a database.
_REQUIRED_CONTRACT_CHECKS_BY_ENV = {
    "local": (
        "foundation_contract_matches_platform_context",
        "local_contract_adapters_are_explicit",
        "catalog_contract_consumer_support",
        "openmetadata_catalog_fqn_uses_lakehouse_database",
    ),
    "azure-poc": (
        "foundation_contract_matches_platform_context",
        "azure_contract_adapters_are_explicit",
        "catalog_contract_consumer_support",
        "openmetadata_catalog_fqn_uses_lakehouse_database",
    ),
    "aws-poc": (
        "foundation_contract_matches_platform_context",
        "aws_contract_adapters_are_explicit",
        "catalog_contract_consumer_support",
    ),
    # No per-provider adapter check: the root has no adapter choice, the shared module's checks are all it has.
    "s3-cloud": (
        "foundation_contract_matches_platform_context",
        "catalog_contract_consumer_support",
    ),
}

# ADR 0002: catalog namespace/database lifecycle belongs to Phase 2
# (`olf infra catalog sync-namespaces`), never to Terraform-owned locals or module
# arguments in `main.tf`/`contracts.tf`.
_FORBIDDEN_PHASE_TWO_FIELDS = (
    "catalog_namespaces",
    "silver_namespaces",
    "gold_namespaces",
    "silver_schema_fqns",
    "gold_schema_fqns",
)


# Roots and the provider contract carry Secret *references* (name/key),
# never values. A key that names a secret but is not a reference is a value.
_SECRET_KEY = re.compile(r"secret|password|token|credential", re.IGNORECASE)
_REFERENCE_KEY_SUFFIXES = ("_name", "_ref", "_uri", "_url", "_mode")
# `*_key` fields name a key inside a Secret (`AWS_SECRET_ACCESS_KEY`,
# `client-secret`), but `secret_access_key` would be the value itself, so the
# suffix alone is not enough. ponytail: shape heuristic; a generated value that
# is all-caps snake or lower-kebab would pass, tighten if one ever does.
_SECRET_KEY_NAME = re.compile(r"[A-Z][A-Z0-9_]*|[a-z][a-z0-9]*(-[a-z0-9]+)+")


def _is_reference(key: str, value: str) -> bool:
    if value.startswith("${"):  # unevaluated HCL in contracts.tf: only a generated value is a leak
        return not any(marker in value for marker in ("random_password", ".result", "nonsensitive("))
    if key.endswith("_key"):
        return _SECRET_KEY_NAME.fullmatch(value) is not None
    return key.endswith(_REFERENCE_KEY_SUFFIXES)


def secret_value_fields(node: Any, path: str = "") -> list[str]:
    """Paths of string fields in a rendered contract that look like secret
    values: a secret-ish key that is not a `*_name`/`*_key`/... reference."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, child in node.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(child, str) and child and _SECRET_KEY.search(key) and not _is_reference(key, child):
                found.append(where)
            else:
                found.extend(secret_value_fields(child, where))
    elif isinstance(node, list):
        for index, child in enumerate(node):
            found.extend(secret_value_fields(child, f"{path}[{index}]"))
    return found


def _root_output_errors(env: str, tf_path: Path) -> list[str]:
    """A root output must not be sensitive (sensitive means it carries a
    value), unwrap one with `nonsensitive()`, or read a generated password."""
    errors: list[str] = []
    for block in _parse_hcl(tf_path).get("output", []):
        for output_name, body in block.items():
            value = str(body.get("value", ""))
            if body.get("sensitive") in (True, "true"):
                errors.append(
                    f"{env}/{tf_path.name}: output {output_name!r} is sensitive; roots expose Secret references only"
                )
            if "nonsensitive(" in value or "random_password" in value:
                errors.append(f"{env}/{tf_path.name}: output {output_name!r} exposes a secret value")
    return errors


# Modules whose credentials an in-cluster Job creates. The rest of
# the modules are added here as they migrate.
_JOB_CREDENTIAL_MODULES = (
    "identity",
    "storage/postgresql",
    "catalog/polaris",
    "analytics/superset",
    "storage/seaweedfs",
)


def _job_credential_module_errors(repo_root: Path) -> list[str]:
    """These modules never generate or read a credential. An
    in-cluster Job creates the Secret; Terraform only names it. A `random_*`
    resource, a Terraform-written Secret or a read of one puts the value in
    state."""
    errors: list[str] = []
    modules = repo_root / "infra/terraform/modules"
    for tf_path in sorted(path for module in _JOB_CREDENTIAL_MODULES for path in (modules / module).rglob("*.tf")):
        where = tf_path.relative_to(repo_root).as_posix()
        document = _parse_hcl(tf_path)
        for kind, banned in (("resource", ("random_", "kubernetes_secret")), ("data", ("kubernetes_secret",))):
            for block in document.get(kind, []):
                errors.extend(
                    f"{where}: {kind} {resource_type}.{name} handles a credential value; create the Secret "
                    "in a bootstrap Job and reference it by name"
                    for resource_type, instances in block.items()
                    if resource_type.startswith(banned)
                    for name in instances
                )
        errors.extend(_root_output_errors(where, tf_path))
    return errors


def _parse_hcl(path: Path) -> dict[str, Any]:
    return hcl2.loads(path.read_text(encoding="utf-8"))


def _merged_locals(document: dict[str, Any]) -> dict[str, Any]:
    """Flatten every `locals { }` block's name -> value map. Values built
    from `merge(module.X.contract, {...})` collapse to an opaque
    '${merge(...)}' expression string -- hcl2 parses HCL syntax, not
    Terraform semantics, so it never resolves module references or function
    calls. Callers that need those scope their check to that string."""
    merged: dict[str, Any] = {}
    for block in document.get("locals", []):
        merged.update(block)
    return merged


def _declared_checks(document: dict[str, Any]) -> set[str]:
    return {key for block in document.get("check", []) for key in block}


def _shared_module_checks(repo_root: Path, document: dict[str, Any]) -> set[str]:
    """Checks a root inherits by calling the shared provider-contract module;
    the module declares them once, so the root need not repeat them."""
    calls_module = any(
        _SHARED_CONTRACT_MODULE in str(body.get("source", ""))
        for block in document.get("module", [])
        for body in block.values()
    )
    if not calls_module:
        return set()
    return _declared_checks(_parse_hcl(repo_root / "infra/terraform/modules" / _SHARED_CONTRACT_MODULE / "main.tf"))


def _check_hcl_structured_contracts(repo_root: Path) -> CheckResult:
    """Tier 1+2: parse each environment's `contracts.tf` and assert on the
    parsed tree -- required locals exist, required `check` blocks are
    declared, and Phase-2-forbidden fields are absent from the named local's
    own (possibly opaque) expression text. This is authoring-time guarding:
    nobody should write a forbidden key at all, regardless of whether it
    would ever evaluate truthy (see `_check_hcl_phase_two_invariants` for the
    tier that needs actually-resolved values)."""
    name = "hcl_structured_contracts"
    errors: list[str] = []
    environments_checked = 0

    for env in _ENVIRONMENT_ROOTS:
        contracts_path = repo_root / "infra/terraform/environments" / env / "contracts.tf"
        if not contracts_path.is_file():
            errors.append(f"{env}: missing contracts.tf at {contracts_path}")
            continue
        environments_checked += 1
        document = _parse_hcl(contracts_path)
        locals_map = _merged_locals(document)

        shared_checks = _shared_module_checks(repo_root, document)
        inherited_locals = _SHARED_MODULE_CONTRACT_LOCALS if shared_checks else frozenset()
        for required_local in (*_REQUIRED_CONTRACT_LOCALS, *_REQUIRED_STAGE_CONTRACT_LOCALS):
            if required_local not in locals_map and required_local not in inherited_locals:
                errors.append(f"{env}/contracts.tf: missing required local {required_local!r}")

        declared_checks = _declared_checks(document) | shared_checks
        for required_check in (*_REQUIRED_STAGE_CONTRACT_CHECKS, *_REQUIRED_CONTRACT_CHECKS_BY_ENV.get(env, ())):
            if required_check not in declared_checks:
                errors.append(f"{env}/contracts.tf: missing required check block {required_check!r}")

        for local_name, value in locals_map.items():
            if not isinstance(value, str):
                continue
            for forbidden_field in _FORBIDDEN_PHASE_TWO_FIELDS:
                if f'"{forbidden_field}"' in value or f"{forbidden_field} " in value:
                    errors.append(
                        f"{env}/contracts.tf: local {local_name!r} references Phase-2-owned field "
                        f"{forbidden_field!r} (ADR 0002: namespaces/schemas are reconciled by "
                        f"`olf infra catalog sync-namespaces`, not declared in Terraform)"
                    )

        # Terraform loads output blocks from every .tf file in the root.
        for tf_path in sorted(contracts_path.parent.glob("*.tf")):
            errors.extend(_root_output_errors(env, tf_path))
        errors.extend(
            f"{env}/contracts.tf: local {local_name!r} field {field} looks like a secret value; "
            "carry a Secret name/key reference instead"
            for local_name, value in locals_map.items()
            for field in secret_value_fields(value)
        )

        if env == _ENVIRONMENT_ROOTS[0]:
            errors.extend(_job_credential_module_errors(repo_root))

        main_path = repo_root / "infra/terraform/environments" / env / "main.tf"
        if not main_path.is_file():
            errors.append(f"{env}: missing main.tf at {main_path}")
            continue
        main_document = _parse_hcl(main_path)
        main_locals = _merged_locals(main_document)
        if main_locals.get("catalog_namespace_model") != "medallion-owner":
            errors.append(f"{env}/main.tf: local.catalog_namespace_model must be 'medallion-owner'")
        for required_local in _REQUIRED_TOPOLOGY_LOCALS:
            if required_local not in main_locals:
                errors.append(f"{env}/main.tf: missing required topology local {required_local!r}")
        for forbidden_field in _FORBIDDEN_PHASE_TWO_FIELDS:
            if forbidden_field in main_locals:
                errors.append(f"{env}/main.tf: locals must not declare Phase-2-owned field {forbidden_field!r}")
        for module_block in main_document.get("module", []):
            for module_name, module_body in module_block.items():
                if not isinstance(module_body, dict):
                    continue
                for forbidden_field in _FORBIDDEN_PHASE_TWO_FIELDS:
                    if forbidden_field in module_body:
                        errors.append(
                            f"{env}/main.tf: module {module_name!r} must not receive Phase-2-owned "
                            f"argument {forbidden_field!r}"
                        )

    glue_main_path = repo_root / "infra/terraform/modules/catalog/aws-glue/main.tf"
    if glue_main_path.is_file():
        glue_document = _parse_hcl(glue_main_path)
        glue_resources = {
            f"{resource_type}.{resource_name}"
            for resource_block in glue_document.get("resource", [])
            for resource_type, instances in resource_block.items()
            for resource_name in instances
        }
        if "aws_glue_catalog_database" in {rtype for rtype, _ in (r.split(".", 1) for r in glue_resources)}:
            errors.append(
                "infra/terraform/modules/catalog/aws-glue/main.tf: must not create aws_glue_catalog_database "
                "resources (ADR 0002: Phase 2 owns database lifecycle)"
            )
        removed_blocks = glue_document.get("removed", [])
        has_namespace_removal = any(
            block.get("from") == "${aws_glue_catalog_database.namespace}"
            and any(lc.get("destroy") is False for lc in block.get("lifecycle", []))
            for block in removed_blocks
        )
        if not has_namespace_removal:
            errors.append(
                "infra/terraform/modules/catalog/aws-glue/main.tf: missing a `removed { from = "
                "aws_glue_catalog_database.namespace, lifecycle { destroy = false } }` block handing "
                "existing databases to Phase 2 without destroying them"
            )
    else:
        errors.append(f"missing {glue_main_path}")

    if errors:
        return CheckResult(name, ok=False, detail="; ".join(errors))
    return CheckResult(name, ok=True, detail=f"{environments_checked} environment(s) validated")


# The s3-cloud root serves two providers, each with state of its own; the first is the one a source checkout reads.
_ENV_TO_PROVIDERS = {
    "local": ("local",),
    "azure-poc": ("azure",),
    "aws-poc": ("aws",),
    "s3-cloud": ("scaleway", "ovhcloud"),
}


def _installed_contract_environ(env: str, provider: str | None = None) -> dict[str, str] | None:
    """Overlay `OPENLAKEFORGE_TERRAFORM_{STATE,DATA}_ROOT` for an installed
    distribution, matching `DeploymentContext.command_env()` exactly.

    `load_provider_contracts()` defaults to `os.environ`, which never has
    these vars outside an active `olf infra deploy` invocation. Without this, an
    installed distribution's `terraform output` reads the read-only
    payload's absent default state instead of what `olf infra deploy` wrote under
    `OLF_HOME`, and every environment is silently reported as unapplied
    (see `olf.common.tooling.terraform.external_state_options`). Returns `None`
    for a source checkout, where Terraform's own directory-relative default
    state is correct and `load_provider_contracts` already handles it.
    """
    import os

    from olf.common.deployment.context import DeploymentContext
    from olf.common.distribution import runtime_layout

    layout = runtime_layout()
    if layout.is_source:
        return None
    context = DeploymentContext.for_provider(
        provider or _ENV_TO_PROVIDERS[env][0],
        repo_root=layout.project_root,
        distribution_root=layout.distribution_root,
        state_root=layout.state_root,
        work_root=layout.work_root,
        cache_root=layout.cache_root,
    )
    return context.command_env(base=os.environ)


def _check_hcl_phase_two_invariants(repo_root: Path) -> CheckResult:
    """Tier 3: assert Phase-2-forbidden fields are absent from the *resolved*
    `provider_contracts.catalog` value, reusing the already-existing
    `contract_state.load_provider_contracts()` (reads `terraform output -json` from
    applied state). Skips (does not fail) when no environment has been
    applied yet -- the normal case for a bare CI checkout -- matching
    `contracts.env`'s own fallback behavior."""
    name = "hcl_phase_two_invariants"
    errors: list[str] = []
    checked_environments: list[str] = []
    skipped_environments: list[str] = []

    for env, provider in ((env, provider) for env in _ENVIRONMENT_ROOTS for provider in _ENV_TO_PROVIDERS[env]):
        terraform_dir = repo_root / "infra/terraform/environments" / env
        environ = _installed_contract_environ(env, provider)
        if environ is None and provider != _ENV_TO_PROVIDERS[env][0]:
            continue  # a source checkout has one state per root; the first provider already read it
        contracts = contract_state.load_provider_contracts(str(terraform_dir), environ=environ)
        if contracts is None:
            skipped_environments.append(env)
            continue
        checked_environments.append(env)
        # v2 exposes one catalog binding; v3 one per enabled stage. Both are
        # subject to the same Phase-2 ownership rule.
        stages = contracts.get("stages")
        catalogs = (
            {stage_name: stage.get("catalog") for stage_name, stage in stages.items()}
            if isinstance(stages, dict)
            else {"": contracts.get("catalog")}
        )
        errors.extend(
            f"{env}: applied provider_contracts.{field} looks like a secret value; carry a Secret name/key instead"
            for field in secret_value_fields(contracts)
        )
        for stage_name, catalog in catalogs.items():
            if not isinstance(catalog, dict):
                located = f"stages.{stage_name}." if stage_name else ""
                errors.append(f"{env}: applied provider_contracts is missing a '{located}catalog' entry")
                continue
            for forbidden_field in _FORBIDDEN_PHASE_TWO_FIELDS:
                if forbidden_field in catalog:
                    located = f"stages.{stage_name}.catalog" if stage_name else "catalog"
                    errors.append(
                        f"{env}: applied provider_contracts.{located} resolves Phase-2-owned field "
                        f"{forbidden_field!r} (ADR 0002 violation)"
                    )

    if errors:
        return CheckResult(name, ok=False, detail="; ".join(errors))
    if checked_environments:
        detail = f"{len(checked_environments)} applied environment(s) validated"
        if skipped_environments:
            detail += f"; skipped (no applied state): {', '.join(skipped_environments)}"
        return CheckResult(name, ok=True, detail=detail)
    return CheckResult(name, ok=True, detail="skipped: no applied Terraform state for any environment")
