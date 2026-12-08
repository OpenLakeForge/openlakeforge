terraform {
  required_version = ">= 1.11.0"

  required_providers {
    helm = {
      source  = "hashicorp/helm"
      version = "~> 3.1"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.36"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
    scaleway = {
      source  = "scaleway/scaleway"
      version = "~> 2.94"
    }
  }
}

# The keys come from the process environment (SCW_ACCESS_KEY, SCW_SECRET_KEY), never from a variable.
provider "scaleway" {
  # Unused on ovhcloud: null leaves the provider on its defaults rather than handing it an OVHcloud region or project.
  region          = var.cloud_provider == "scaleway" ? local.foundation_contract.region : null
  project_id      = var.cloud_provider == "scaleway" ? local.foundation_contract.project_id : null
  organization_id = var.organization_id
}

provider "kubernetes" {
  config_path    = local.kubeconfig_path
  config_context = local.foundation_contract.kube_context
}

provider "helm" {
  repository_cache       = var.helm_repository_cache_path
  repository_config_path = var.helm_repository_config_path

  kubernetes = {
    config_path    = local.kubeconfig_path
    config_context = local.foundation_contract.kube_context
  }
}

locals {
  # The providers load no kubeconfig on their own, so null falls back to the standard path here.
  kubeconfig_path = coalesce(var.kubeconfig_path, pathexpand("~/.kube/config"))
  # What differs between the providers this root serves. Everything below branches on none of it.
  providers = {
    scaleway = { s3_endpoint = "https://s3.%s.scw.cloud" }
    ovhcloud = { s3_endpoint = "https://s3.%s.io.cloud.ovh.net" }
  }

  artifact_base_uri     = "s3://${var.ops_bucket_name}"
  log_base_uri          = "${local.artifact_base_uri}/logs"
  run_artifact_base_uri = "${local.artifact_base_uri}/run-artifacts"
  # Catalog namespaces themselves are not declared here. `olf infra catalog
  # sync-namespaces` reconciles them from the lakehouse inventory during
  # artifacts-deploy (ADR 0002); this root only records which naming model
  # those namespaces follow.
  catalog_namespace_model = "medallion-owner"

  # The resolved topology drives every namespace, service instance, and
  # capability gate below. Nothing here re-reads the Deployment Profile.
  enabled_stages   = { for name, stage in var.stages : name => stage if stage.enabled }
  analytics_stages = { for name, stage in local.enabled_stages : name => stage if stage.analytics }
  governed_stages  = { for name, stage in local.enabled_stages : name => stage if stage.governance }
  # Shared services are provisioned once for the whole deployment, so
  # governance follows any enabled stage asking for it.
  governance_enabled = length([for stage in values(local.enabled_stages) : true if stage.governance]) > 0

  stage_namespaces = { for name in keys(local.enabled_stages) : name => "olf-${name}" }

  # The provider contract still exports the v2 single-stage shape, so one
  # stage has to be the one a runtime consumer resolves. DEV is that stage
  # wherever it is enabled -- every promotion sources from it (ADR 0011).
  selected_stage           = contains(keys(local.enabled_stages), "dev") ? "dev" : sort(keys(local.enabled_stages))[0]
  selected_stage_namespace = local.stage_namespaces[local.selected_stage]

  # The one governed stage OpenMetadata registers until the root follows the
  # local one to every governed stage (#131). The selected stage need not have
  # enabled governance, so prefer it when it qualifies, else the first stage
  # that does.
  governance_dagster_stage = contains(keys(local.governed_stages), local.selected_stage) ? local.selected_stage : try(sort(keys(local.governed_stages))[0], local.selected_stage)
  stage_service_accounts   = { for name in keys(local.enabled_stages) : name => "olf-${name}-runtime" }
  stage_storage = {
    for name in keys(local.enabled_stages) : name => {
      bronze_bucket_name      = var.bucket_names[name].bronze,
      silver_bucket_name      = var.bucket_names[name].silver,
      gold_bucket_name        = var.bucket_names[name].gold,
      credentials_secret_name = "${var.cloud_provider}-${name}-s3-creds"
    }
  }
  # What either store module is given. Platform credentials stay in the shared namespace; stage workloads mount
  # only the stage-owned identities below.
  store_bucket_names = concat(flatten([
    for binding in values(local.stage_storage) : [
      binding.bronze_bucket_name,
      binding.silver_bucket_name,
      binding.gold_bucket_name,
    ]
  ]), [var.ops_bucket_name])
  store_stage_credentials = {
    for name, binding in local.stage_storage : name => {
      namespace = local.stage_namespaces[name]
      # The shared Trino reads each stage's catalog with that stage's own key.
      extra_namespaces        = [var.shared_namespace]
      credentials_secret_name = binding.credentials_secret_name
      bronze_bucket_name      = binding.bronze_bucket_name
      silver_bucket_name      = binding.silver_bucket_name
      gold_bucket_name        = binding.gold_bucket_name
      ops_bucket_name         = var.ops_bucket_name
    }
  }
  stage_labels = { for name in keys(local.enabled_stages) : name => {
    "openlakeforge.io/stage"      = name
    "openlakeforge.io/managed-by" = "openlakeforge"
    "openlakeforge.io/profile"    = var.profile_name
  } }

  # One isolated metadata database per stage-scoped service instance, plus the
  # shared OpenMetadata one. Two Dagster instances sharing a database would
  # corrupt each other's run state; #134 completes the rest of that isolation.
  stage_databases = merge(
    {
      for name in keys(local.enabled_stages) : "dagster_${name}" => {
        key                     = "dagster_${name}"
        db_name                 = "dagster_${name}"
        db_user                 = "dagster_${name}"
        credentials_secret_name = "postgresql-dagster-${name}-creds"
        namespaces              = [local.stage_namespaces[name]]
      }
    },
    {
      for name in keys(local.analytics_stages) : "superset_${name}" => {
        key                     = "superset_${name}"
        db_name                 = "superset_${name}"
        db_user                 = "superset_${name}"
        credentials_secret_name = "postgresql-superset-${name}-creds"
        namespaces              = [local.stage_namespaces[name]]
      }
    },
    local.governance_enabled ? {
      openmetadata = {
        key                     = "openmetadata"
        db_name                 = "openmetadata_db"
        db_user                 = "openmetadata_user"
        credentials_secret_name = "postgresql-openmetadata-creds"
        namespaces              = [var.shared_namespace]
      }
    } : {},
    local.identity_dex ? {
      dex = {
        key                     = "dex"
        db_name                 = "dex"
        db_user                 = "dex"
        credentials_secret_name = "postgresql-dex-creds"
        namespaces              = [var.shared_namespace]
      }
    } : {},
  )
}

resource "kubernetes_namespace_v1" "shared" {
  metadata {
    name = var.shared_namespace
    labels = {
      "openlakeforge.io/managed-by" = "openlakeforge"
      "openlakeforge.io/profile"    = var.profile_name
      "openlakeforge.io/scope"      = "shared"
    }
  }
}

resource "kubernetes_namespace_v1" "stage" {
  for_each = local.stage_namespaces

  metadata {
    name   = each.value
    labels = local.stage_labels[each.key]
  }
}

# The identity a stage's workloads run as. Storage and catalog permissions are
# bound to it; here it exists so every stage-scoped pod already has a
# distinct, stage-labelled principal to attach them to.
resource "kubernetes_service_account_v1" "stage_runtime" {
  for_each = local.stage_service_accounts

  metadata {
    name      = each.value
    namespace = kubernetes_namespace_v1.stage[each.key].metadata[0].name
    labels    = local.stage_labels[each.key]
  }
}

module "postgresql" {
  source = "../../modules/storage/postgresql"

  namespace = kubernetes_namespace_v1.shared.metadata[0].name
  databases = values(local.stage_databases)

  depends_on = [
    kubernetes_namespace_v1.stage,
  ]
}

module "scaleway_object_storage" {
  source = "../../modules/storage/scaleway-object-storage"
  count  = var.cloud_provider == "scaleway" ? 1 : 0

  deployment_name           = var.profile_name
  project_id                = local.foundation_contract.project_id
  region                    = local.foundation_contract.region
  admin_principal           = var.admin_principal
  organization_id           = var.organization_id
  namespace                 = kubernetes_namespace_v1.shared.metadata[0].name
  operator_secret_name      = var.operator_secret_name
  operator_secret_namespace = var.operator_secret_namespace
  # The Job mints the platform identity's key into this Secret; olf only supplies the operator's own.
  credentials_secret_name = "${var.cloud_provider}-platform-s3-creds"
  bootstrap_job_image     = yamldecode(file("${path.root}/../../../../release/component-catalog.yaml")).components.images.k8s_bootstrap
  bucket_names            = local.store_bucket_names
  stage_credentials       = local.store_stage_credentials

  depends_on = [
    kubernetes_namespace_v1.stage,
  ]
}

module "ovhcloud_object_storage" {
  source = "../../modules/storage/ovhcloud-object-storage"
  count  = var.cloud_provider == "ovhcloud" ? 1 : 0

  deployment_name             = var.profile_name
  service_name                = local.foundation_contract.project_id
  region                      = local.object_store_region
  namespace                   = kubernetes_namespace_v1.shared.metadata[0].name
  job_namespace               = var.operator_secret_namespace
  api_credentials_secret_name = var.operator_secret_name
  credentials_secret_name     = "${var.cloud_provider}-platform-s3-creds"
  bootstrap_job_image         = yamldecode(file("${path.root}/../../../../release/component-catalog.yaml")).components.images.k8s_bootstrap
  bucket_names                = local.store_bucket_names
  stage_credentials           = local.store_stage_credentials

  depends_on = [
    kubernetes_namespace_v1.stage,
  ]
}

module "polaris" {
  source = "../../modules/catalog/polaris"

  namespace           = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file    = "${path.root}/../../../helm/values/local/polaris.yaml"
  chart_package_path  = var.polaris_chart_package_path
  catalog_name        = "lakehouse_${local.selected_stage}"
  storage_contract    = local.storage_contract
  postgresql_contract = local.metadata_database_contract
  # People's Dex tokens (ADR 0019), forwarded by Superset through Trino.
  person_access = local.identity_dex ? {
    issuer_url     = local.identity_oidc.issuer_url
    client_id      = local.identity_oidc.clients["olf-cli"].client_id
    principal_name = module.dex[0].connector_id
    role_mapping   = local.identity_oidc.role_mapping
    data_access    = local.identity_roles.data_access
    internal_url   = local.identity_oidc.internal_url
  } : null
  stage_catalogs = {
    for name in keys(local.stage_storage) : name => {
      catalog_name                     = "lakehouse_${name}"
      trino_credentials_secret_name    = "polaris-${name}-trino-catalog-creds"
      floe_credentials_secret_name     = "polaris-${name}-processing-creds"
      deployer_credentials_secret_name = "polaris-${name}-deployer-creds"
    }
  }

  depends_on = [
    kubernetes_namespace_v1.stage,
  ]
}

module "trino" {
  source = "../../modules/query/trino"

  namespace               = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file        = "${path.root}/../../../helm/values/local/trino.yaml"
  chart_package_path      = var.trino_chart_package_path
  storage_contract        = local.storage_contract
  catalog_contract        = local.catalog_contract
  stage_catalog_contracts = local.stage_catalog_contracts
  stage_storage_secrets   = { for name, binding in local.stage_storage : name => binding.credentials_secret_name }

  depends_on = [
    module.polaris,
  ]
}

module "openmetadata" {
  source = "../../modules/governance/openmetadata"
  count  = local.governance_enabled ? 1 : 0

  namespace               = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file        = "${path.root}/../../../helm/values/local/openmetadata.yaml"
  deps_values_file        = "${path.root}/../../../helm/values/local/openmetadata-deps.yaml"
  chart_package_path      = var.openmetadata_chart_package_path
  deps_chart_package_path = var.openmetadata_deps_chart_package_path
  storage_contract = merge(local.storage_contract, {
    bucket_name        = local.stage_storage[local.governance_dagster_stage].bronze_bucket_name
    bronze_bucket_name = local.stage_storage[local.governance_dagster_stage].bronze_bucket_name
    silver_bucket_name = local.stage_storage[local.governance_dagster_stage].silver_bucket_name
    gold_bucket_name   = local.stage_storage[local.governance_dagster_stage].gold_bucket_name
  })
  postgresql_contract = local.metadata_database_contract

  depends_on = [
    module.polaris,
    module.postgresql,
    kubernetes_namespace_v1.stage,
  ]
}

# A precondition, not a check: a check only warns, and a second governed stage would get no OpenMetadata connection.
resource "terraform_data" "one_governed_stage" {
  lifecycle {
    precondition {
      condition     = length(local.governed_stages) <= 1
      error_message = "OpenMetadata currently has one Iceberg connection. Enable governance for one stage only; multi-stage OpenMetadata catalog connections are tracked by #131."
    }
  }
}

module "superset" {
  source   = "../../modules/analytics/superset"
  for_each = local.analytics_stages

  namespace           = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  base_values_file    = "${path.root}/../../../helm/values/local/superset.yaml"
  chart_package_path  = var.superset_chart_package_path
  bootstrap_job_image = yamldecode(file("${path.root}/../../../../release/component-catalog.yaml")).components.images.k8s_bootstrap
  postgresql_contract = local.stage_metadata_database_contracts[each.key]
  public_admin        = local.public_admin
  oidc = !local.identity_deployed ? null : {
    issuer_url   = local.identity_oidc.issuer_url
    role_claim   = local.identity_oidc.role_claim
    role_mapping = local.identity_oidc.role_mapping
    grants       = local.identity_roles.grants.reporting
    sign_out_url = local.sign_out_url
    scope        = local.identity_scope
    client_id    = local.identity_oidc.clients.superset.client_id
    secret_ref   = local.identity_oidc.clients.superset.secret_ref
    # Let's Encrypt chains to a public root, so there is no CA to append.
    ca_configmap_name = null
    secret_namespace  = kubernetes_namespace_v1.shared.metadata[0].name

    database_redirect_uri = "${local.route_scheme}://superset-${each.key}.${local.base_domain}/api/v1/database/oauth2/"
    people_catalog        = "lakehouse_${each.key}"
  }

  depends_on = [
    module.postgresql,
    module.trino,
  ]
}

module "dagster" {
  source   = "../../modules/orchestration/dagster"
  for_each = local.enabled_stages
  stage    = each.key

  namespace                      = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  base_values_file               = "${path.root}/../../../helm/values/local/dagster.yaml"
  chart_package_path             = var.dagster_chart_package_path
  project_code_image_repository  = var.project_code_image_repository
  project_code_image_tag         = var.project_code_image_tag
  project_code_image_pull_policy = var.project_code_image_pull_policy
  project_code_image_revision    = var.project_code_image_revision
  storage_contract               = local.stage_storage_contracts[each.key]
  catalog_contract               = local.stage_catalog_contracts[each.key]
  # The shared governance service exists whenever any stage enables it, but a
  # stage that did not ask for governance must not receive OpenLineage
  # configuration or the ingestion-bot credential: capabilities are per stage
  # (ADR 0011).
  governance_contract = merge(local.governance_contract, {
    enabled = local.governance_enabled && each.value.governance
  })
  query_contract = merge(local.query_contract, {
    catalog_name               = local.stage_catalog_contracts[each.key].catalog_name
    runtime_identity_principal = local.stage_service_accounts[each.key]
  })
  postgresql_contract   = local.stage_metadata_database_contracts[each.key]
  code_locations        = local.orchestration_contract.code_locations
  artifact_bucket_name  = var.ops_bucket_name
  artifact_base_uri     = "${local.artifact_base_uri}/activations/${each.key}"
  log_base_uri          = "${local.artifact_base_uri}/activations/${each.key}/logs"
  run_artifact_base_uri = "${local.artifact_base_uri}/activations/${each.key}/run-artifacts"

  # Not module.openmetadata: olf writes the ingestion-bot Secret these pods mount
  # after the apply (#562), and the release does not wait for its pods.
  depends_on = [
    module.trino,
    module.postgresql,
    module.superset,
  ]
}
