"""`olf check structure`: repository skeleton, shell-script ban, release guard."""

from __future__ import annotations

import shlex
from pathlib import Path

import typer
import yaml

from olf.common.commands.checks._shared import _root
from olf.common.log import fail
from olf.common.tooling.toolkit import Toolkit

REQUIRED_PATHS: tuple[str, ...] = (
    "README.md",
    "AGENTS.md",
    "CLAUDE.md",
    "openlakeforge.yaml",
    "openlakeforge.conformance.yaml",
    ".gitignore",
    ".github/workflows/checks.yml",
    ".github/actions/build-revision/action.yml",
    ".github/actions/deploy-stage/action.yml",
    "docs/navigation.yaml",
    "skills/README.md",
    "skills/deploying-openlakeforge/SKILL.md",
    "docs/guides/promote-dev-to-prod.md",
    "docs/architecture/README.md",
    "docs/architecture/overview.md",
    "docs/architecture/floe-validation.md",
    "docs/architecture/azure-aks-poc.md",
    "docs/architecture/aws-eks-poc.md",
    "docs/architecture/provider-contracts.md",
    "docs/schema/provider-contracts.schema.json",
    "docs/schema/governance.schema.json",
    "docs/schema/glossary.schema.json",
    "docs/schema/alert-policy.schema.json",
    "docs/schema/job-profiles.schema.json",
    "docs/schema/maintenance-policy.schema.json",
    "docs/schema/ossie-0.1.1.schema.json",
    "docs/schema/ossie-0.1.1.schema.provenance.json",
    "docs/schema/platform-api.openapi.json",
    "docs/technical-debt.md",
    "docs/testing/floe-openlineage-capture-test-plan.md",
    "docs/adr/README.md",
    "docs/adr/0001-platform-baseline-and-component-stack.md",
    "docs/adr/0002-deployment-lifecycle.md",
    "docs/adr/0003-provider-contracts.md",
    "docs/adr/0004-medallion-layout-and-catalog-namespaces.md",
    "docs/adr/0005-descriptor-model.md",
    "docs/adr/0006-dagster-runtime-and-code-locations.md",
    "docs/adr/0007-governance-and-lineage.md",
    "docs/adr/0008-olf-owns-orchestration-and-toolchain.md",
    "docs/adr/0009-distribution.md",
    "docs/adr/0010-cloud-provider-implementations.md",
    "docs/adr/0011-deployment-profile-and-stages.md",
    "docs/adr/0012-project-revisions-and-promotion.md",
    "docs/adr/0013-service-access-and-ingress.md",
    "docs/adr/0014-identity-and-authorization.md",
    "docs/adr/0016-trino-workload-authentication.md",
    "docs/adr/0017-local-network-policy-and-rbac.md",
    "docs/architecture/identity/identity-service-permissions.md",
    "docs/testing/trino_workload_auth_proof.py",
    "release/identity-roles.yaml",
    "release/job-sizes.yaml",
    "release/query-sizes.yaml",
    "release/service-requests.yaml",
    "release/network-flows.yaml",
    "release/node-sizes.yaml",
    "release/storage-sizes.yaml",
    "infra/terraform/modules/security/network-policy/main.tf",
    "infra/terraform/modules/security/network-policy/variables.tf",
    "infra/terraform/modules/security/network-policy/outputs.tf",
    "infra/terraform/modules/contracts/provider-contract/main.tf",
    "infra/terraform/modules/contracts/provider-contract/variables.tf",
    "infra/terraform/modules/contracts/provider-contract/outputs.tf",
    "docs/setup/github-oauth-app.md",
    "infra/README.md",
    "infra/terraform/README.md",
    "infra/terraform/environments/local/contracts.tf",
    "infra/terraform/environments/azure-poc/main.tf",
    "infra/terraform/environments/azure-poc/variables.tf",
    "infra/terraform/environments/azure-poc/outputs.tf",
    "infra/terraform/environments/azure-poc/contracts.tf",
    "infra/terraform/environments/aws-poc/main.tf",
    "infra/terraform/environments/aws-poc/variables.tf",
    "infra/terraform/environments/aws-poc/outputs.tf",
    "infra/terraform/environments/aws-poc/contracts.tf",
    "infra/terraform/environments/s3-cloud/main.tf",
    "infra/terraform/environments/s3-cloud/variables.tf",
    "infra/terraform/environments/s3-cloud/outputs.tf",
    "infra/terraform/environments/s3-cloud/contracts.tf",
    "infra/terraform/environments/s3-cloud/backend.tf",
    "infra/terraform/foundations/local-kind/main.tf",
    "infra/terraform/foundations/local-kind/variables.tf",
    "infra/terraform/foundations/local-kind/outputs.tf",
    "infra/terraform/foundations/azure-aks/main.tf",
    "infra/terraform/foundations/azure-aks/variables.tf",
    "infra/terraform/foundations/azure-aks/outputs.tf",
    "infra/terraform/foundations/aws-eks/main.tf",
    "infra/terraform/foundations/aws-eks/variables.tf",
    "infra/terraform/foundations/aws-eks/outputs.tf",
    "infra/terraform/foundations/scaleway-kapsule/main.tf",
    "infra/terraform/foundations/scaleway-kapsule/variables.tf",
    "infra/terraform/foundations/scaleway-kapsule/outputs.tf",
    "infra/terraform/foundations/scaleway-kapsule/backend.tf",
    "infra/terraform/foundations/ovhcloud-mks/main.tf",
    "infra/terraform/foundations/ovhcloud-mks/variables.tf",
    "infra/terraform/foundations/ovhcloud-mks/outputs.tf",
    "infra/terraform/modules/storage/aws-s3/main.tf",
    "infra/terraform/modules/storage/aws-s3/variables.tf",
    "infra/terraform/modules/storage/aws-s3/outputs.tf",
    "infra/terraform/modules/storage/identities/main.tf",
    "infra/terraform/modules/storage/identities/variables.tf",
    "infra/terraform/modules/storage/identities/outputs.tf",
    "infra/terraform/modules/storage/key-job/main.tf",
    "infra/terraform/modules/storage/key-job/variables.tf",
    "infra/terraform/modules/storage/key-job/outputs.tf",
    "infra/terraform/modules/storage/ovhcloud-object-storage/main.tf",
    "infra/terraform/modules/storage/ovhcloud-object-storage/variables.tf",
    "infra/terraform/modules/storage/ovhcloud-object-storage/outputs.tf",
    "infra/terraform/modules/storage/rds-postgresql/main.tf",
    "infra/terraform/modules/storage/rds-postgresql/variables.tf",
    "infra/terraform/modules/storage/rds-postgresql/outputs.tf",
    "infra/terraform/modules/storage/scaleway-object-storage/main.tf",
    "infra/terraform/modules/storage/scaleway-object-storage/variables.tf",
    "infra/terraform/modules/storage/scaleway-object-storage/outputs.tf",
    "infra/terraform/modules/catalog/aws-glue/main.tf",
    "infra/terraform/modules/catalog/aws-glue/variables.tf",
    "infra/terraform/modules/catalog/aws-glue/outputs.tf",
    "infra/terraform/modules/access/traefik/main.tf",
    "infra/terraform/modules/access/traefik/variables.tf",
    "infra/terraform/modules/access/traefik/outputs.tf",
    "infra/terraform/modules/observability/log-collector/main.tf",
    "infra/terraform/modules/observability/log-collector/variables.tf",
    "infra/terraform/modules/observability/log-collector/outputs.tf",
    "infra/terraform/modules/observability/alerts/main.tf",
    "infra/terraform/modules/observability/alerts/variables.tf",
    "infra/terraform/modules/observability/alerts/outputs.tf",
    "infra/terraform/modules/observability/metrics/main.tf",
    "infra/terraform/modules/observability/metrics/variables.tf",
    "infra/terraform/modules/observability/metrics/outputs.tf",
    "infra/terraform/modules/governance/quality-reconciler/main.tf",
    "infra/terraform/modules/governance/quality-reconciler/variables.tf",
    "infra/terraform/modules/governance/quality-reconciler/outputs.tf",
    "infra/terraform/modules/access/portal/main.tf",
    "infra/terraform/modules/access/portal/variables.tf",
    "infra/terraform/modules/access/portal/outputs.tf",
    "infra/terraform/modules/access/static-pages/main.tf",
    "infra/terraform/modules/access/static-pages/variables.tf",
    "infra/terraform/modules/access/static-pages/outputs.tf",
    "infra/terraform/modules/access/platform-api/main.tf",
    "infra/terraform/modules/access/platform-api/variables.tf",
    "infra/terraform/modules/access/platform-api/outputs.tf",
    "infra/terraform/modules/access/perimeter/main.tf",
    "infra/terraform/modules/access/perimeter/variables.tf",
    "infra/terraform/modules/access/perimeter/outputs.tf",
    "infra/terraform/modules/access/cert-manager/main.tf",
    "infra/terraform/modules/access/cert-manager/variables.tf",
    "infra/terraform/modules/access/cert-manager/outputs.tf",
    "infra/terraform/modules/access/cert-manager/local-ca/Chart.yaml",
    "infra/terraform/modules/access/cert-manager/local-ca/templates/issuers.yaml",
    "infra/terraform/modules/access/in-cluster-resolution/main.tf",
    "infra/terraform/modules/access/in-cluster-resolution/variables.tf",
    "infra/terraform/modules/access/in-cluster-resolution/outputs.tf",
    "infra/terraform/modules/access/in-cluster-resolution/templates/publish-ca.sh.tftpl",
    "infra/terraform/modules/identity/dex/main.tf",
    "infra/terraform/modules/identity/dex/credentials.tf",
    "infra/terraform/modules/identity/dex/variables.tf",
    "infra/terraform/modules/identity/dex/outputs.tf",
    "infra/terraform/modules/identity/dex/templates/credentials.sh.tftpl",
    "infra/helm/values/local/traefik.yaml",
    "infra/helm/values/local/cert-manager.yaml",
    "infra/helm/README.md",
    "infra/helm/values/local/dagster.yaml",
    "infra/helm/values/local/superset.yaml",
    "images/README.md",
    "images/project-code/README.md",
    "images/project-code/Dockerfile",
    "images/project-code/pyproject.toml",
    "images/project-code/spark/requirements.lock",
    "images/project-code/spark/jars.txt",
    "images/superset/README.md",
    "images/superset/Dockerfile",
    "images/platform-api/README.md",
    "images/platform-api/Dockerfile",
    "images/platform-api/requirements.lock",
    "images/query-gateway/README.md",
    "images/query-gateway/Dockerfile",
    "images/query-gateway/requirements.lock",
    "images/duckdb-query/README.md",
    "images/duckdb-query/Dockerfile",
    "images/duckdb-query/requirements.in",
    "images/duckdb-query/requirements.lock",
    "images/duckdb-query/server.py",
    "images/duckdb-query/tls_proxy.py",
    "images/duckdb-query/probe.py",
    "packages/runtime/openlakeforge_runtime/README.md",
    "packages/runtime/openlakeforge_runtime/__init__.py",
    "packages/runtime/openlakeforge_runtime/bronze_csv.py",
    "packages/runtime/openlakeforge_runtime/floe_profile.py",
    "packages/runtime/openlakeforge_runtime/k8s_log_archive.py",
    "packages/runtime/openlakeforge_runtime/openlakeforge_logging.py",
    "packages/runtime/openlakeforge_runtime/dbt/__init__.py",
    "packages/runtime/openlakeforge_runtime/dbt/openlakeforge_dbt/dbt_project.yml",
    "packages/runtime/openlakeforge_runtime/dbt/openlakeforge_dbt/macros/generate_schema_name.sql",
    "packages/runtime/openlakeforge_runtime/dbt/openlakeforge_dbt/macros/materialization_table_duckdb.sql",
    "packages/runtime/openlakeforge_runtime/dbt/openlakeforge_dbt/macros/unique_combination_of_columns.sql",
    "packages/runtime/openlakeforge_runtime/dbt/duckdb_iceberg.py",
    "packages/runtime/openlakeforge_runtime/dbt/profiles/duckdb.yml",
    "packages/runtime/openlakeforge_runtime/dbt/profiles/polars.yml",
    "packages/runtime/openlakeforge_runtime/dbt/profiles/spark.yml",
    "packages/runtime/openlakeforge_runtime/dbt/profiles/trino.yml",
    "packages/runtime/openlakeforge_runtime/dbt/render_profiles.py",
    "packages/runtime/openlakeforge_runtime/product_dagster.py",
    "packages/runtime/openlakeforge_runtime/run_evidence.py",
    "packages/runtime/openlakeforge_runtime/s3_artifacts.py",
    "lakehouse_code/__init__.py",
    "lakehouse_code/governance.yml",
    "lakehouse_code/glossaries/sales.yml",
    "lakehouse_code/alerts.yml",
    "lakehouse_code/bronze/__init__.py",
    "lakehouse_code/bronze/crm/source.yaml",
    "lakehouse_code/bronze/crm/dlt/crm.py",
    "lakehouse_code/bronze/crm/examples/orders.csv",
    "lakehouse_code/bronze/crm/examples/accounts.csv",
    "lakehouse_code/bronze/erp/source.yaml",
    "lakehouse_code/bronze/erp/dlt/erp.py",
    "lakehouse_code/bronze/erp/examples/inventory_snapshots.csv",
    "lakehouse_code/pipelines/__init__.py",
    "lakehouse_code/pipelines/definitions.py",
    "lakehouse_code/pipelines/products.py",
    "lakehouse_code/silver/__init__.py",
    "lakehouse_code/silver/floe.yml",
    "lakehouse_code/silver/sources.yml",
    "lakehouse_code/silver/sales/__init__.py",
    "lakehouse_code/silver/sales/domain.yml",
    "lakehouse_code/silver/supply_chain/__init__.py",
    "lakehouse_code/silver/supply_chain/domain.yml",
    "lakehouse_code/gold/__init__.py",
    "lakehouse_code/gold/dbt_project.yml",
    "lakehouse_code/gold/packages.yml",
    "lakehouse_code/gold/macros/generate_schema_name.sql",
    "lakehouse_code/gold/macros/materialization_table_duckdb.sql",
    "lakehouse_code/gold/models/_sources/sales.yml",
    "lakehouse_code/gold/models/_sources/supply_chain.yml",
    "lakehouse_code/gold/models/order_revenue/schema.yml",
    "lakehouse_code/gold/models/customer_health/schema.yml",
    "lakehouse_code/gold/models/inventory_reliability/schema.yml",
    "lakehouse_code/dashboards/__init__.py",
    "lakehouse_code/dashboards/superset/__init__.py",
    "lakehouse_code/dashboards/superset/sales_order_revenue/metadata.yaml",
    "lakehouse_code/dashboards/superset/sales_order_revenue/charts/Daily_Net_Revenue_1.yaml",
    "lakehouse_code/dashboards/superset/sales_customer_health/metadata.yaml",
    "lakehouse_code/dashboards/superset/sales_customer_health/charts/Health_Score_by_Segment_1.yaml",
    "lakehouse_code/dashboards/superset/supply_chain_inventory_reliability/metadata.yaml",
    "lakehouse_code/dashboards/superset/supply_chain_inventory_reliability/charts/Available_Inventory_by_Status_1.yaml",
    "tools/olf/pyproject.toml",
    "tools/olf/uv.lock",
    "tools/olf/olf/cli.py",
    "tools/olf/olf/common/project.py",
    "tools/olf/olf/infra/commands/project.py",
    "tools/olf/olf/common/commands/checks/__init__.py",
    "tools/olf/olf/common/commands/checks/_components.py",
    "tools/olf/olf/common/commands/checks/_contracts.py",
    "tools/olf/olf/common/commands/checks/_dbt.py",
    "tools/olf/olf/common/commands/checks/_docs.py",
    "tools/olf/olf/common/commands/checks/_infra.py",
    "tools/olf/olf/common/commands/checks/_project_code.py",
    "tools/olf/olf/common/commands/checks/_shared.py",
    "tools/olf/olf/common/commands/checks/_skills.py",
    "tools/olf/olf/common/commands/checks/_structure.py",
    "tools/olf/olf/common/profile.py",
    "tools/olf/olf/common/commands/profile.py",
    "tools/olf/olf/common/initialization.py",
    "tools/olf/olf/infra/contracts.py",
    "tools/olf/olf/common/contracts_check/__init__.py",
    "tools/olf/olf/common/contracts_check/_report.py",
    "tools/olf/olf/common/contracts_check/_descriptors.py",
    "tools/olf/olf/common/contracts_check/_hcl.py",
    "tools/olf/olf/common/contracts_check/_rendered.py",
    "tools/olf/olf/infra/catalog.py",
    "tools/olf/olf/infra/glue.py",
    "tools/olf/olf/infra/polaris.py",
    "packages/core/pyproject.toml",
    "packages/core/openlakeforge_core/__init__.py",
    "packages/core/openlakeforge_core/descriptors.py",
    "packages/core/openlakeforge_core/inventory.py",
    "packages/lakehouse-services/pyproject.toml",
    "packages/lakehouse-services/openlakeforge_services/__init__.py",
    "packages/lakehouse-services/openlakeforge_services/py.typed",
    "packages/runtime/pyproject.toml",
    "packages/runtime/openlakeforge_runtime/py.typed",
    "packages/platform-api/pyproject.toml",
    "packages/platform-api/uv.lock",
    "packages/query-gateway/pyproject.toml",
    "packages/query-gateway/uv.lock",
    "packages/query-gateway/openlakeforge_query_gateway/__init__.py",
    "packages/query-gateway/openlakeforge_query_gateway/claims.py",
    "packages/query-gateway/openlakeforge_query_gateway/app.py",
    "packages/platform-api/openlakeforge_platform_api/__init__.py",
    "packages/platform-api/openlakeforge_platform_api/permissions.toml",
    "tools/olf/olf/infra/k8s.py",
    "tools/olf/olf/infra/e2e/__init__.py",
    "tools/olf/olf/infra/s3.py",
    "tools/olf/olf/infra/superset.py",
    "tools/olf/olf/infra/access.py",
    "tools/olf/olf/infra/commands/access.py",
    "tools/olf/olf/infra/commands/query.py",
    "tools/olf/olf/infra/trino.py",
    "tools/olf/olf/infra/commands/github.py",
    "tools/olf/olf/infra/github_app.py",
    "tools/olf/olf/infra/commands/secrets.py",
    "tools/olf/olf/infra/secrets_rotation.py",
    "tools/olf/olf/infra/e2e/_rotation.py",
    "tools/olf/olf/infra/openmetadata/__init__.py",
    "tools/olf/olf/common/scaffold/__init__.py",
    "tools/olf/olf/common/scaffold/_shared.py",
    "tools/olf/olf/common/scaffold/_yaml_edit.py",
    "tools/olf/olf/common/scaffold/_commit.py",
    "tools/olf/olf/common/scaffold/_csv.py",
    "tools/olf/olf/common/scaffold/_templates.py",
    "tools/olf/olf/common/scaffold/source.py",
    "tools/olf/olf/common/scaffold/domain.py",
    "tools/olf/olf/common/scaffold/product.py",
    "tools/olf/olf/common/commands/source.py",
    "tools/olf/olf/common/commands/domain.py",
    "tools/olf/olf/infra/commands/product.py",
    "tools/olf/olf/common/commands/init.py",
    "tools/olf/olf/infra/deployment/engine.py",
    "tools/olf/olf/infra/deployment/local/provider.py",
    "tools/olf/olf/common/deployment/local/config.py",
    "tools/olf/olf/infra/deployment/cloud/provider.py",
    "tools/olf/olf/infra/deployment/cloud/config.py",
    "tools/olf/olf/infra/deployment/cloud/backend.py",
    "tools/olf/olf/infra/deployment/cloud/aws.py",
    "tools/olf/olf/infra/deployment/cloud/azure.py",
    "tools/olf/olf/infra/deployment/cloud/foundation.py",
    "tools/olf/olf/infra/deployment/cloud/platform.py",
    "tools/olf/olf/infra/deployment/cloud/artifacts.py",
    "tools/olf/olf/infra/deployment/cloud/teardown.py",
    "tools/olf/olf/infra/deployment/cloud/forward.py",
    "tools/olf/olf/infra/deployment/cloud/images.py",
    "tools/olf/olf/infra/deployment/artifact_steps.py",
    "tools/olf/olf/infra/deployment/contract_env.py",
    "tools/olf/olf/common/deployment/env_settings.py",
    "tools/olf/olf/infra/tooling/aws.py",
    "tools/olf/olf/infra/tooling/azure.py",
    ".github/workflows/release.yml",
    ".github/workflows/security.yml",
    ".trivyignore.yaml",
    "docs/adr/0008-olf-owns-orchestration-and-toolchain.md",
)


def _missing_required_paths(root: Path) -> list[str]:
    """Return required skeleton entries absent from a checkout."""
    return [path for path in REQUIRED_PATHS if not (root / path).exists()]


def structure(repo_root: str = typer.Option("", "--repo-root", help="Checkout root to validate.")) -> None:
    """Validate the essential repository skeleton and prohibit shell scripts."""
    from olf.common.dashboard_checks import validate_superset_assets

    root = _root(repo_root)
    missing = _missing_required_paths(root)
    modules_root = root / "infra/terraform/modules"
    module_errors: list[str] = []
    if modules_root.is_dir():
        module_dirs = {path.parent for path in modules_root.rglob("*.tf")}
        for module in sorted(module_dirs):
            for filename in ("main.tf", "variables.tf", "outputs.tf"):
                if not (module / filename).is_file():
                    module_errors.append(f"Terraform module {module.relative_to(root)} is missing {filename}")
    tracked = Toolkit.default().runner.run(["git", "ls-files", "-z"], cwd=root).stdout.split("\0")
    scripts = [root / path for path in tracked if path.endswith(".sh") and (root / path).is_file()]
    release_workflow_errors = _release_publication_guard_errors(root)
    template_errors = _shell_template_errors(tracked)
    if missing or scripts or module_errors or release_workflow_errors or template_errors:
        details = [
            *(f"missing required path: {path}" for path in missing),
            *module_errors,
            *(f"shell script is forbidden: {path.relative_to(root)}" for path in scripts),
            *template_errors,
            *release_workflow_errors,
        ]
        raise typer.Exit(code=fail("\n".join(details)))
    dashboard_errors = validate_superset_assets(root)
    if dashboard_errors:
        raise typer.Exit(code=fail("\n".join(dashboard_errors)))
    typer.echo("Repository structure is valid.")


# Shell that Terraform renders into a Job or a container hook, by template -> why it stays shell.
# A ratchet: a new `*.sh.tftpl` fails until it is listed here with a reason, and an entry whose file is gone
# fails until it is removed. Every one runs inside the apply, before the release that reads its output, so an
# `olf` step after the apply (the platform phase) would make that release wait on `olf`, as Polaris had to.
_CREDENTIALS_JOB = (
    "create-if-missing credential Job: mints the Secrets its release reads at start inside the cluster, so no "
    "value enters Terraform state, and keeps an existing Secret (redeploy is not rotation); tested by "
)
SHELL_TEMPLATES = {
    "infra/terraform/modules/identity/dex/templates/credentials.sh.tftpl": (
        _CREDENTIALS_JOB.removesuffix("tested by ") + "no unit test of its own yet; `helm_release.dex` depends on it"
    ),
    "infra/terraform/modules/storage/seaweedfs/templates/credentials.sh.tftpl": (
        _CREDENTIALS_JOB + "`tests/infra/test_seaweedfs_credentials_job.py`; SeaweedFS and every S3 consumer "
        "read the keys it writes into their namespaces"
    ),
    "infra/terraform/modules/storage/key-job/templates/keys.sh.tftpl": (
        _CREDENTIALS_JOB + "`tests/infra/test_scaleway_keys_job.py`; the Kubernetes side shared by the S3 stores whose "
        "keys a provider API mints, so it writes them straight into the Secrets every S3 consumer reads"
    ),
    "infra/terraform/modules/storage/scaleway-object-storage/templates/scaleway.sh.tftpl": (
        _CREDENTIALS_JOB + "`tests/infra/test_scaleway_keys_job.py`; Scaleway returns a key's secret once, so its "
        "IAM calls run inside the shared key Job and the key goes straight into the Secrets"
    ),
    "infra/terraform/modules/storage/ovhcloud-object-storage/templates/ovhcloud.sh.tftpl": (
        _CREDENTIALS_JOB + "`tests/infra/test_ovhcloud_credentials_job.py`; OVHcloud shows a key's secret once, so its "
        "Public Cloud calls run inside the shared key Job and the key goes straight into the Secrets"
    ),
    "infra/terraform/modules/storage/postgresql/templates/credentials.sh.tftpl": (
        _CREDENTIALS_JOB + "`tests/infra/test_postgresql_credentials_job.py`; the database and its clients read them"
    ),
    "infra/terraform/modules/storage/rds-postgresql/templates/credentials.sh.tftpl": (
        _CREDENTIALS_JOB + "`tests/infra/test_rds_credentials_job.py`; the database's clients read them"
    ),
    "infra/terraform/modules/access/platform-api/templates/superset-users.sh.tftpl": (
        _CREDENTIALS_JOB + "`tests/infra/test_platform_api_superset_users_job.py`; Superset's init reads the copy "
        "in the stage namespace to create the platform API's service user"
    ),
    "infra/terraform/modules/storage/postgresql/templates/init.sh.tftpl": (
        "the postgres image's own `/docker-entrypoint-initdb.d` hook, run by the database container on first "
        "start, where only shell and `psql` exist; tested by `tests/infra/test_postgresql_init_template.py`"
    ),
    "infra/terraform/modules/storage/rds-postgresql/templates/init.sh.tftpl": (
        "creates roles and databases on RDS from a Job in the cluster, the only place with a route to the "
        "private instance (the operator's machine has none); tested by `tests/infra/test_postgresql_init_template.py`"
    ),
    "infra/terraform/modules/catalog/polaris/templates/metastore-bootstrap.sh.tftpl": (
        "runs `polaris-admin-tool.jar bootstrap`, which only the Polaris image ships, before the Polaris server "
        "can issue the root token that `olf`'s Polaris bootstrap logs in with"
    ),
    "infra/terraform/modules/access/in-cluster-resolution/templates/publish-ca.sh.tftpl": (
        "waits for cert-manager to issue the local CA and publishes its public root as a ConfigMap in each trust "
        "namespace (a pod cannot read another namespace's Secret); the routed-https callers in the same apply "
        "mount it at start"
    ),
}


def _shell_template_errors(tracked: list[str]) -> list[str]:
    """A tracked `*.sh.tftpl` needs a recorded reason in `SHELL_TEMPLATES`, and a listed one must still exist."""
    templates = {path for path in tracked if path.endswith(".sh.tftpl")}
    return [
        *(
            f"shell template has no recorded reason in SHELL_TEMPLATES: {path}"
            for path in sorted(templates - set(SHELL_TEMPLATES))
        ),
        *(
            f"SHELL_TEMPLATES lists a template that is gone: {path}"
            for path in sorted(set(SHELL_TEMPLATES) - templates)
        ),
    ]


def _release_publication_guard_errors(root: Path) -> list[str]:
    """Require release publication to delegate its main/checks guard to ``olf``."""
    workflow_path = root / ".github/workflows/release.yml"
    try:
        workflow = yaml.safe_load(workflow_path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        return [f"cannot parse release workflow: {exc}"]
    if not isinstance(workflow, dict):
        return ["release workflow must be a YAML mapping"]
    jobs = workflow.get("jobs")
    prepare = jobs.get("prepare") if isinstance(jobs, dict) else None
    steps = prepare.get("steps") if isinstance(prepare, dict) else None
    if not isinstance(steps, list):
        return ["release workflow must define prepare steps"]
    guard = next(
        (
            step
            for step in steps
            if isinstance(step, dict) and step.get("name") == "Require a green main commit before publishing"
        ),
        None,
    )
    if not isinstance(guard, dict):
        return ["release workflow must require a green main commit before publishing"]
    if guard.get("if") != "steps.mode.outputs.dry_run == 'false'":
        return ["release workflow green-main guard must run for non-dry releases only"]
    environment = guard.get("env")
    if not isinstance(environment, dict) or environment.get("GH_TOKEN") != "${{ github.token }}":
        return ["release workflow green-main guard must provide GH_TOKEN"]
    command = guard.get("run")
    if not isinstance(command, str):
        return ["release workflow green-main guard must invoke olf"]
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return [f"release workflow green-main guard has invalid command syntax: {exc}"]
    expected = ["uv", "run", "--project", "tools/olf", "--locked", "olf", "release", "workflow", "require-green-main"]
    has_expected_command = argv[: len(expected)] == expected
    has_repository = _option_value(argv, "--repo") == "${{ github.repository }}"
    has_sha = _option_value(argv, "--sha") == "${{ github.sha }}"
    if not (has_expected_command and has_repository and has_sha):
        return ["release workflow green-main guard must delegate repository and SHA validation to olf"]
    return []


def _option_value(argv: list[str], option: str) -> str | None:
    """Return a long option's following argument from a structured workflow command."""
    try:
        return argv[argv.index(option) + 1]
    except (ValueError, IndexError):
        return None
