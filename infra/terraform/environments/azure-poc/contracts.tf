data "terraform_remote_state" "azure_foundation" {
  backend = "local"

  config = {
    path = local.foundation_state_path
  }
}

locals {
  azure_provider_name   = "azure"
  foundation_state_path = var.foundation_state_path != null ? abspath(pathexpand(var.foundation_state_path)) : abspath("${path.root}/../../foundations/azure-aks/terraform.tfstate")

  foundation_contract = merge(data.terraform_remote_state.azure_foundation.outputs.foundation_contract, {
    provider       = local.azure_provider_name
    implementation = "foundation.aks"
    adapter        = "foundation.aks"
    cluster_type   = "aks"
  })

  kube_context = coalesce(try(local.foundation_contract.kube_context, null), var.kube_context)

  stage_storage_contracts = {
    for name, binding in local.stage_storage : name => merge(module.seaweedfs.contract, {
      provider                = local.azure_provider_name
      implementation          = "storage.s3_compatible.seaweedfs_on_aks"
      adapter                 = "storage.s3_compatible.seaweedfs_on_aks"
      logical_name            = "stage/${name}/storage"
      protocol                = "s3"
      auth_mode               = "static-access-key-secret"
      ssl_mode                = "disabled"
      ingress_mode            = "cluster-internal"
      local_only              = false
      bronze_bucket_name      = binding.bronze_bucket_name
      silver_bucket_name      = binding.silver_bucket_name
      gold_bucket_name        = binding.gold_bucket_name
      credentials_secret_name = module.seaweedfs.identities.stage_credentials[name].credentials_secret_name
      access_key_id_key       = module.seaweedfs.identities.stage_credentials[name].access_key_id_key
      secret_access_key_key   = module.seaweedfs.identities.stage_credentials[name].secret_access_key_key
    })
  }

  # Shared platform services keep their own administrative S3 binding. Runtime
  # workloads below receive only the corresponding stage_storage_contract.
  storage_contract = merge(module.seaweedfs.contract, {
    provider           = local.azure_provider_name
    implementation     = "storage.s3_compatible.seaweedfs_on_aks"
    adapter            = "storage.s3_compatible.seaweedfs_on_aks"
    logical_name       = "lakehouse_storage"
    protocol           = "s3"
    auth_mode          = "static-access-key-secret"
    ssl_mode           = "disabled"
    ingress_mode       = "cluster-internal"
    local_only         = false
    bronze_bucket_name = local.stage_storage[local.selected_stage].bronze_bucket_name
    silver_bucket_name = local.stage_storage[local.selected_stage].silver_bucket_name
    gold_bucket_name   = local.stage_storage[local.selected_stage].gold_bucket_name
  })

  # One contract per stage-scoped service instance: the shared PostgreSQL
  # server with that stage's own database, user, and credentials Secret.
  stage_metadata_database_contracts = module.provider_contract.stage_metadata_database_contracts

  # The shared OpenMetadata database, flattened onto the contract the
  # governance module's typed input expects. Stage-scoped services take their
  # own database through `stage_metadata_database_contracts` instead.
  governance_database = local.governance_enabled ? local.stage_databases["openmetadata"] : null

  metadata_database_contract = merge(module.postgresql.contract, {
    openmetadata_db_name                 = try(local.governance_database.db_name, null)
    openmetadata_db_user                 = try(local.governance_database.db_user, null)
    openmetadata_credentials_secret_name = try(local.governance_database.credentials_secret_name, null)

    provider       = local.azure_provider_name
    implementation = "metadata_database.postgresql.in_cluster_on_aks"
    adapter        = "metadata_database.postgresql.in_cluster_on_aks"
    engine         = "postgresql"
    logical_name   = "platform_metadata"
    auth_mode      = "static-password-secret"
    ssl_mode       = "disabled"
    endpoint       = "${module.postgresql.contract.host}:${module.postgresql.contract.port}"
    local_only     = false
  })

  catalog_contract = merge(module.polaris.contract, {
    provider                   = local.azure_provider_name
    implementation             = "catalog.iceberg_rest.polaris_on_aks"
    adapter                    = "catalog.iceberg_rest.polaris_on_aks"
    logical_name               = "iceberg_catalog"
    catalog_provider           = "polaris"
    catalog_type               = "rest"
    catalog_name               = "lakehouse_${local.selected_stage}"
    runtime_profile            = "polaris-rest"
    trino_catalog_name         = "iceberg"
    default_warehouse_location = "s3://${local.stage_storage[local.selected_stage].silver_bucket_name}"
    catalog_namespace_model    = local.catalog_namespace_model
    auth_mode                  = "oauth-client-secret"
    ssl_mode                   = "disabled"
    endpoint                   = module.polaris.contract.rest_uri
    ingress_mode               = "cluster-internal"
    local_only                 = false
    catalog_database_fqn       = "polaris.lakehouse_${local.selected_stage}"
    # Per-product namespaces and schema FQNs are deliberately absent: Phase 2
    # reconciles them from the descriptors (ADR 0002), and olf/infra/contracts.py
    # derives both from the same inventory when the contract omits them.
  })

  stage_catalog_contracts = {
    for name, binding in module.polaris.stage_contracts : name => merge(binding, {
      provider                = local.azure_provider_name
      implementation          = "catalog.iceberg_rest.polaris_on_aks"
      adapter                 = "catalog.iceberg_rest.polaris_on_aks"
      logical_name            = "stage/${name}/catalog"
      catalog_provider        = "polaris"
      catalog_type            = "rest"
      runtime_profile         = "polaris-rest"
      catalog_namespace_model = local.catalog_namespace_model
      auth_mode               = "oauth-client-secret"
      ssl_mode                = "disabled"
      endpoint                = module.polaris.contract.rest_uri
      ingress_mode            = "cluster-internal"
      local_only              = false
      catalog_database_fqn    = "polaris.${binding.catalog_name}"
    })
  }

  governance_contract = merge(local.governance_enabled ? module.openmetadata[0].contract : {}, {
    enabled        = local.governance_enabled
    provider       = local.azure_provider_name
    implementation = "governance.openmetadata_on_aks"
    adapter        = "governance.openmetadata_on_aks"
    logical_name   = "governance_catalog"
    auth_mode      = "local-development"
    endpoint       = local.governance_enabled ? "http://${module.openmetadata[0].contract.service_name}.${module.openmetadata[0].contract.service_namespace}:${module.openmetadata[0].contract.http_port}" : null
    ingress_mode   = "cluster-internal"
    local_only     = false
  })

  query_contract = {
    provider          = local.azure_provider_name
    implementation    = "query.trino_on_aks"
    adapter           = "query.trino_on_aks"
    logical_name      = "sql_query"
    service_name      = "trino"
    service_namespace = var.shared_namespace
    http_port         = 8080
    # Namespace-qualified: stage-scoped Dagster and Superset resolve this
    # from their own namespace, where a bare service name would not resolve.
    endpoint     = "http://trino.${var.shared_namespace}:8080"
    catalog_name = local.catalog_contract.trino_catalog_name
    catalog_ref  = local.catalog_contract.logical_name
    ingress_mode = "cluster-internal"
  }

  orchestration_contract = {
    code_locations = [
      {
        name               = "openlakeforge-dagster"
        definitions_module = "lakehouse_code.pipelines.definitions"
      },
    ]
  }

  artifact_bucket_contract = {
    implementation           = "artifacts.s3_compatible_bucket.seaweedfs_on_aks"
    bucket_name              = var.ops_bucket_name
    artifact_base_uri        = local.artifact_base_uri
    access_mode              = "remote"
    credentials_secret_name  = local.storage_contract.credentials_secret_name
    access_key_id_key        = local.storage_contract.access_key_id_key
    secret_access_key_key    = local.storage_contract.secret_access_key_key
    local_upload_access_mode = "kubectl-port-forward"
    local_only               = false
  }

  # ADR 0014: the product-level role model, identical on every provider.
  identity_roles = yamldecode(file("${path.root}/../../../../release/identity-roles.yaml"))

  provider_contracts = module.provider_contract.provider_contracts
}

# The contract document, the per-stage metadata database contracts and the
# cross-field checks come from the shared module; this root supplies only what
# is specific to the Azure provider.
module "provider_contract" {
  source = "../../modules/contracts/provider-contract"

  profile_name            = var.profile_name
  provider_name           = local.azure_provider_name
  environment_label       = "Azure POC"
  shared_namespace        = var.shared_namespace
  stage_namespaces        = local.stage_namespaces
  kube_context            = local.kube_context
  foundation_kube_context = local.foundation_contract.kube_context

  observability = var.observability
  # Archive only. Loki, Azure Monitor and managed Prometheus are future adapter shapes.
  observability_support = {
    logs_archive = true
    # The requested retention is reported, not applied: no lifecycle rule
    # reaches the log prefix. logs_archive_retention and
    # metrics_retention flip once the adapter enforces them.
    logs_archive_retention = false
    logs_search            = false
    metrics                = false
    metrics_retention      = false
    grafana                = false
    alerts                 = false
  }

  implementations = {
    foundation          = local.foundation_contract.implementation
    kubernetes_platform = "kubernetes.aks"
    metadata_database   = local.metadata_database_contract.implementation
    secrets             = "secrets.kubernetes_secret_on_aks"
    observability       = "observability.object_log_archive_on_aks"
    artifact_registry   = "artifacts.azure_acr"
  }

  query           = local.query_contract
  catalog_service = local.catalog_contract
  ops_storage     = local.artifact_bucket_contract

  identity = {
    implementation = "identity.azure_workload_identity_ready"
    roles          = local.identity_roles
  }

  access = {
    implementation = "access.kubectl_port_forward"
  }

  # OpenMetadata is one shared instance across every governed stage, so its
  # binding is shared rather than duplicated per stage.
  governance_service = local.governance_enabled ? local.governance_contract : null

  # The same list the Dagster module renders workspace.yaml from, and the set
  # a stage's user deployments are rendered from.
  code_locations = local.orchestration_contract.code_locations

  metadata_database = local.metadata_database_contract
  stage_databases   = local.stage_databases

  stage_service_namespaces = concat(
    [for name, instance in module.dagster : { stage = name, namespace = instance.namespace }],
    [for name, instance in module.superset : { stage = name, namespace = instance.namespace }],
  )

  stages = {
    for name, stage in local.enabled_stages : name => {
      namespace            = local.stage_namespaces[name]
      analytics            = stage.analytics
      governance           = stage.governance
      service_account      = local.stage_service_accounts[name]
      catalog_endpoint_ref = "shared/catalog_service"
      query_catalog_name   = local.stage_catalog_contracts[name].catalog_name
      storage = {
        provider                = local.azure_provider_name
        implementation          = "storage.s3_compatible.seaweedfs_on_aks"
        protocol                = "s3"
        region                  = var.s3_region
        endpoint                = local.stage_storage_contracts[name].endpoint
        virtual_host_endpoint   = local.stage_storage_contracts[name].virtual_host_endpoint
        path_style_access       = true
        ssl_mode                = "disabled"
        credentials_secret_name = local.stage_storage_contracts[name].credentials_secret_name
        access_key_id_key       = local.stage_storage_contracts[name].access_key_id_key
        secret_access_key_key   = local.stage_storage_contracts[name].secret_access_key_key
        s3_service_name         = local.stage_storage_contracts[name].s3_service_name
        s3_service_port         = local.stage_storage_contracts[name].s3_service_port
        sts_endpoint            = local.stage_storage_contracts[name].sts_endpoint
        identity_ref            = "stage/${name}/runtime_identity"
        bronze = {
          physical_id = local.stage_storage[name].bronze_bucket_name
          bucket_name = local.stage_storage[name].bronze_bucket_name
          uri         = "s3://${local.stage_storage[name].bronze_bucket_name}"
        }
        silver = {
          physical_id = local.stage_storage[name].silver_bucket_name
          bucket_name = local.stage_storage[name].silver_bucket_name
          uri         = "s3://${local.stage_storage[name].silver_bucket_name}"
        }
        gold = {
          physical_id = local.stage_storage[name].gold_bucket_name
          bucket_name = local.stage_storage[name].gold_bucket_name
          uri         = "s3://${local.stage_storage[name].gold_bucket_name}"
        }
      }
      catalog = {
        logical_name                     = "iceberg_catalog"
        implementation                   = local.stage_catalog_contracts[name].implementation
        catalog_type                     = "rest"
        catalog_provider                 = "polaris"
        catalog_name                     = local.stage_catalog_contracts[name].catalog_name
        runtime_profile                  = "polaris-rest"
        physical_id                      = local.stage_catalog_contracts[name].catalog_name
        service_ref                      = "shared/catalog_service"
        warehouse                        = local.stage_catalog_contracts[name].warehouse
        rest_uri                         = local.stage_catalog_contracts[name].rest_uri
        token_uri                        = local.stage_catalog_contracts[name].token_uri
        oauth_scope                      = local.stage_catalog_contracts[name].oauth_scope
        catalog_namespace_model          = local.catalog_namespace_model
        floe_credentials_secret_name     = local.stage_catalog_contracts[name].floe_credentials_secret_name
        floe_client_id_key               = local.stage_catalog_contracts[name].floe_client_id_key
        floe_client_secret_key           = local.stage_catalog_contracts[name].floe_client_secret_key
        deployer_credentials_secret_name = local.stage_catalog_contracts[name].deployer_credentials_secret_name
        deployer_client_id_key           = local.stage_catalog_contracts[name].deployer_client_id_key
        deployer_client_secret_key       = local.stage_catalog_contracts[name].deployer_client_secret_key
      }
    }
  }
}

check "azure_poc_keeps_s3_compatible_storage" {
  assert {
    condition = alltrue([
      local.storage_contract.protocol == "s3",
      local.storage_contract.implementation == "storage.s3_compatible.seaweedfs_on_aks",
      local.artifact_bucket_contract.local_upload_access_mode == "kubectl-port-forward",
    ])
    error_message = "The first Azure POC must keep SeaweedFS S3-compatible storage until Azure Blob/ADLS adapters are implemented."
  }
}

check "azure_poc_uses_acr_artifacts" {
  assert {
    condition = alltrue([
      var.project_code_image_pull_policy == "Always",
    ])
    error_message = "The Azure POC must distribute runtime images through ACR with imagePullPolicy=Always."
  }
}

check "openmetadata_catalog_fqn_uses_lakehouse_database" {
  assert {
    condition     = local.catalog_contract.catalog_database_fqn == "polaris.lakehouse_${local.selected_stage}" && local.catalog_contract.catalog_name != "default"
    error_message = "OpenMetadata catalog assets must resolve under polaris.<catalog_name>, not polaris.default."
  }
}
