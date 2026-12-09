data "terraform_remote_state" "foundation" {
  backend = "s3"

  config = {
    bucket    = var.foundation_state_bucket
    key       = var.foundation_state_key
    region    = var.foundation_state_region
    endpoints = { s3 = format(local.providers[var.cloud_provider].s3_endpoint, var.foundation_state_region) }
    # The same switches olf's backend file sets: these stores have no STS or AWS account API.
    skip_credentials_validation = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_s3_checksum            = true
  }
}

locals {
  foundation_contract = data.terraform_remote_state.foundation.outputs.foundation_contract

  # The one seam to the object store (#1619): every read of a store module goes through here, under the module's own
  # output names (docs/reference/storage-identities.md). The rest of the root never branches on the provider.
  object_store = {
    contract          = one(concat(module.scaleway_object_storage[*].contract, module.ovhcloud_object_storage[*].contract))
    stage_credentials = one(concat(module.scaleway_object_storage[*].stage_credentials, module.ovhcloud_object_storage[*].stage_credentials))
    # Secret names only: each service reads its own key.
    log_reader_secret_name         = one(concat(module.scaleway_object_storage[*].log_reader_secret_name, module.ovhcloud_object_storage[*].log_reader_secret_name))
    quality_reader_secret_names    = one(concat(module.scaleway_object_storage[*].quality_reader_secret_names, module.ovhcloud_object_storage[*].quality_reader_secret_names))
    quality_sync_secret_names      = one(concat(module.scaleway_object_storage[*].quality_sync_secret_names, module.ovhcloud_object_storage[*].quality_sync_secret_names))
    audit_writer_secret_name       = one(concat(module.scaleway_object_storage[*].audit_writer_secret_name, module.ovhcloud_object_storage[*].audit_writer_secret_name))
    log_collector_secret_name      = one(concat(module.scaleway_object_storage[*].log_collector_secret_name, module.ovhcloud_object_storage[*].log_collector_secret_name))
    files_secret_name              = one(concat(module.scaleway_object_storage[*].files_secret_name, module.ovhcloud_object_storage[*].files_secret_name))
    alert_state_reader_secret_name = one(concat(module.scaleway_object_storage[*].alert_state_reader_secret_name, module.ovhcloud_object_storage[*].alert_state_reader_secret_name))
    alerts_secret_name             = one(concat(module.scaleway_object_storage[*].alerts_secret_name, module.ovhcloud_object_storage[*].alerts_secret_name))
  }

  # Where the store lives. Scaleway names its stores by the foundation's region as is. OVHcloud's contract carries the
  # MKS code (GRA11, EU-WEST-PAR) and its Object Storage region is that code lowercased, minus the trailing digits of a
  # single-token code: the rule of `_ovh_state_region` in olf, so both sides agree on one name.
  foundation_region   = local.foundation_contract.region
  object_store_region = var.cloud_provider == "ovhcloud" ? (length(split("-", local.foundation_region)) == 1 ? replace(lower(local.foundation_region), "/[0-9]+$/", "") : lower(local.foundation_region)) : local.foundation_region

  # The generic adapter is the contract an external S3 endpoint is consumed through (#334). The store has no STS, so the
  # contract names none and every engine reads with its stage's own key (ADR 0019 D4).
  storage_implementation = "storage.s3_compatible.generic"

  stage_storage_contracts = {
    for name, binding in local.stage_storage : name => merge(local.object_store.contract, {
      provider                = var.cloud_provider
      implementation          = local.storage_implementation
      adapter                 = local.storage_implementation
      logical_name            = "stage/${name}/storage"
      protocol                = "s3"
      auth_mode               = "static-access-key-secret"
      secret_delivery_mode    = "kubernetes-secret-env"
      workload_identity       = false
      ssl_mode                = "required"
      bronze_bucket_name      = binding.bronze_bucket_name
      silver_bucket_name      = binding.silver_bucket_name
      gold_bucket_name        = binding.gold_bucket_name
      credentials_secret_name = local.object_store.stage_credentials[name].credentials_secret_name
      access_key_id_key       = local.object_store.stage_credentials[name].access_key_id_key
      secret_access_key_key   = local.object_store.stage_credentials[name].secret_access_key_key
    })
  }

  # Shared platform services keep their own administrative S3 binding. Runtime
  # workloads receive only the corresponding stage_storage_contract.
  storage_contract = merge(local.object_store.contract, {
    provider             = var.cloud_provider
    implementation       = local.storage_implementation
    adapter              = local.storage_implementation
    logical_name         = "lakehouse_storage"
    protocol             = "s3"
    auth_mode            = "static-access-key-secret"
    secret_delivery_mode = "kubernetes-secret-env"
    workload_identity    = false
    ssl_mode             = "required"
    bronze_bucket_name   = local.stage_storage[local.selected_stage].bronze_bucket_name
    silver_bucket_name   = local.stage_storage[local.selected_stage].silver_bucket_name
    gold_bucket_name     = local.stage_storage[local.selected_stage].gold_bucket_name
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

    provider             = var.cloud_provider
    implementation       = "metadata_database.postgresql.in_cluster"
    adapter              = "metadata_database.postgresql.in_cluster"
    engine               = "postgresql"
    logical_name         = "platform_metadata"
    auth_mode            = "static-password-secret"
    secret_delivery_mode = "kubernetes-secret-env"
    ssl_mode             = "disabled"
    endpoint             = "${module.postgresql.contract.host}:${module.postgresql.contract.port}"
  })

  catalog_contract = merge(module.polaris.contract, {
    provider                  = var.cloud_provider
    implementation            = "catalog.iceberg_rest.polaris"
    adapter                   = "catalog.iceberg_rest.polaris"
    logical_name              = "iceberg_catalog"
    catalog_namespace_model   = local.catalog_namespace_model
    auth_mode                 = "oauth-client-secret"
    secret_delivery_mode      = "kubernetes-secret-env"
    ssl_mode                  = "disabled"
    endpoint                  = module.polaris.contract.rest_uri
    implemented_catalog_types = ["rest"]
    trino_support             = ["rest"]
    dagster_support           = ["rest"]
    floe_support              = ["rest"]
    dbt_support               = ["rest"]
    openmetadata_support      = ["rest"]
    catalog_database_fqn      = "polaris.${module.polaris.contract.catalog_name}"
    # Per-product namespaces and schema FQNs are deliberately absent: Phase 2
    # reconciles them from the descriptors (ADR 0002), and olf/infra/contracts.py
    # derives both from the same inventory when the contract omits them.
  })

  stage_catalog_contracts = {
    for name, binding in module.polaris.stage_contracts : name => merge(binding, {
      provider                = var.cloud_provider
      implementation          = "catalog.iceberg_rest.polaris"
      adapter                 = "catalog.iceberg_rest.polaris"
      logical_name            = "stage/${name}/catalog"
      catalog_provider        = "polaris"
      catalog_type            = "rest"
      runtime_profile         = "polaris-rest"
      catalog_namespace_model = local.catalog_namespace_model
      auth_mode               = "oauth-client-secret"
      secret_delivery_mode    = "kubernetes-secret-env"
      ssl_mode                = "disabled"
      endpoint                = module.polaris.contract.rest_uri
      catalog_database_fqn    = "polaris.${binding.catalog_name}"
    })
  }

  governance_contract = merge(local.governance_enabled ? module.openmetadata[0].contract : {}, {
    enabled        = local.governance_enabled
    provider       = var.cloud_provider
    implementation = "governance.openmetadata"
    adapter        = "governance.openmetadata"
    logical_name   = "governance_catalog"
    auth_mode      = "local-development"
    endpoint       = local.governance_enabled ? "http://${module.openmetadata[0].contract.service_name}.${module.openmetadata[0].contract.service_namespace}:${module.openmetadata[0].contract.http_port}" : null
  })

  selected_stage_analytics = contains(keys(local.analytics_stages), local.selected_stage)

  # `try`, not a conditional: indexing a for_each module with a key it does
  # not have is an error even on the unselected branch of a ternary.
  reporting_contract = merge(try(module.superset[local.selected_stage].contract, {}), {
    enabled        = local.selected_stage_analytics
    provider       = var.cloud_provider
    implementation = "reporting.superset"
    adapter        = "reporting.superset"
    logical_name   = "bi_reporting"
    auth_mode      = "local-development"
    endpoint = try(
      "http://${module.superset[local.selected_stage].contract.service_name}.${local.selected_stage_namespace}:${module.superset[local.selected_stage].contract.http_port}",
      null,
    )
  })

  query_contract = {
    provider          = var.cloud_provider
    implementation    = "query.trino"
    adapter           = "query.trino"
    logical_name      = "sql_query"
    service_name      = "trino"
    service_namespace = var.shared_namespace
    http_port         = 8080
    # Namespace-qualified: stage-scoped Dagster and Superset resolve this
    # from their own namespace, where a bare service name would not resolve.
    endpoint            = "http://trino.${var.shared_namespace}:8080"
    catalog_name        = local.catalog_contract.trino_catalog_name
    supported_catalogs  = ["rest"]
    active_catalog_type = local.catalog_contract.catalog_type
    storage_ref         = local.storage_contract.logical_name
    catalog_ref         = local.catalog_contract.logical_name
  }

  orchestration_contract = {
    code_locations = [
      {
        name               = "openlakeforge-dagster"
        definitions_module = "lakehouse_code.pipelines.definitions"
      },
    ]
  }

  # ADR 0014: the product-level role model, identical on every provider.
  identity_roles = yamldecode(file("${path.root}/../../../../release/identity-roles.yaml"))

  # No spec.identity, no issuer and no perimeter; a published domain requires one (variables.tf).
  identity_enabled  = var.identity_issuer != null
  identity_dex      = var.identity_issuer == "github"
  identity_deployed = local.identity_dex

  # Every login returns to this one host, which the perimeter proxy answers; the session cookie on .<base_domain> then
  # covers every route.
  perimeter_callback_host = "oauth2.${local.base_domain}"

  # Clears the perimeter cookie, then lands on the portal's signed-out page. Superset's Logout and the portal's Sign out
  # button both use it.
  sign_out_url = local.identity_deployed ? "${local.route_scheme}://${local.perimeter_callback_host}/oauth2/sign_out?rd=${urlencode("${local.route_scheme}://${local.base_domain}/signed-out.html")}" : null

  # Dex returns `groups` only for its scope and a refresh token only for offline_access (ADR 0014).
  identity_scope = local.identity_dex ? "openid email profile groups offline_access" : "openid email profile"

  # Where each consumer's client may send the browser back. Superset's callback is Flask-AppBuilder's
  # /oauth-authorized/<provider>, provider `olf`.
  identity_consumer_redirects = {
    superset = flatten([for name in keys(local.analytics_stages) : [
      "${local.route_scheme}://superset-${name}.${local.base_domain}/oauth-authorized/olf",
      # Superset's database OAuth2 flow (per-user data access, #968) returns here.
      "${local.route_scheme}://superset-${name}.${local.base_domain}/api/v1/database/oauth2/",
    ]])
    openmetadata = local.governance_enabled ? ["${local.route_scheme}://openmetadata.${local.base_domain}/callback"] : []
  }
  identity_client_redirects = {
    for name in ["perimeter", "superset", "openmetadata"] : name => {
      redirect_uris = name == "perimeter" ? ["${local.route_scheme}://${local.perimeter_callback_host}/oauth2/callback"] : local.identity_consumer_redirects[name]
    }
  }

  # Public clients hold no secret: the CLI proves possession with PKCE and a loopback redirect.
  identity_public_clients = ["olf-cli"]

  # Consumer-facing identity.oidc fields (ADR 0014). With an external issuer the operator provisions the client Secrets,
  # named by consumer like the adapter's own. try() because `cond ? contract : {}` cannot unify the two object types.
  identity_oidc_source = local.identity_enabled ? try(module.dex[0].contract, local.identity_oidc_external) : null
  identity_oidc        = try({ for key, value in local.identity_oidc_source : key => value }, {})
  identity_oidc_external = {
    issuer_url   = try(var.identity_external.issuer_url, null)
    internal_url = null
    role_claim   = try(var.identity_external.role_claim, null)
    role_mapping = try(var.identity_external.role_mapping, null)
    clients = merge(
      {
        for name in keys(local.identity_client_redirects) : name => {
          client_id  = try(var.identity_external.client_ids[name], name)
          secret_ref = { name = "oidc-client-${name}", key = "client-secret" }
        }
      },
      { for name in local.identity_public_clients : name => { client_id = try(var.identity_external.client_ids[name], name) } },
    )
  }

  provider_contracts = module.provider_contract.provider_contracts
}

# The contract document, the per-stage metadata database contracts and the
# cross-field checks come from the shared module; this root supplies only what
# is specific to the provider.
module "provider_contract" {
  source = "../../modules/contracts/provider-contract"

  profile_name            = var.profile_name
  provider_name           = var.cloud_provider
  region                  = local.foundation_contract.region
  environment_label       = var.cloud_provider
  shared_namespace        = var.shared_namespace
  stage_namespaces        = local.stage_namespaces
  kube_context            = local.foundation_contract.kube_context
  foundation_kube_context = local.foundation_contract.kube_context

  observability = var.observability
  metrics_query = local.metrics_enabled ? { api = "prometheus-http-v1", url = module.metrics[0].query_url } : { api = null, url = null }
  # The collector archives to the ops bucket and the evaluator runs in the cluster (#1627). No object_retention
  # is passed to the store, so the archive's retention is not applied; no adapter implements search or Grafana yet.
  observability_support = {
    logs_archive           = true
    logs_archive_retention = false
    logs_search            = false
    metrics                = local.metrics_enabled
    metrics_retention      = local.metrics_enabled
    grafana                = false
    alerts                 = true
  }

  # No provider registry: images come from GHCR through the profile's project.image, so the shared
  # artifact_registry binding names no image_repository. No contract shape for "no registry" exists; this
  # implementation name is the smallest honest one.
  implementations = {
    foundation          = local.foundation_contract.implementation
    kubernetes_platform = "kubernetes.managed"
    metadata_database   = local.metadata_database_contract.implementation
    secrets             = "secrets.kubernetes_secret"
    observability       = "observability.object_log_archive"
    artifact_registry   = "artifacts.external_registry"
  }

  query           = local.query_contract
  catalog_service = local.catalog_contract
  catalog         = local.catalog_contract

  # The shared admin identity: olf publishes immutable project revisions
  # outside any stage's activations/<stage> prefix (project/revisions/...), so
  # it cannot use a stage's own narrower storage identity.
  ops_storage = {
    implementation           = "artifacts.s3_compatible_bucket"
    bucket_name              = var.ops_bucket_name
    artifact_base_uri        = local.artifact_base_uri
    access_mode              = "remote"
    local_upload_access_mode = "direct"
    credentials_secret_name  = local.storage_contract.credentials_secret_name
    access_key_id_key        = local.storage_contract.access_key_id_key
    secret_access_key_key    = local.storage_contract.secret_access_key_key
  }

  # Without spec.identity the roots emit no identity.none (ADR 0014), so the Kubernetes ServiceAccount stays.
  identity = {
    implementation = local.identity_enabled ? "identity.oidc" : "identity.kubernetes_service_account"
    roles          = local.identity_roles
    extra          = local.identity_oidc
  }

  # Port-forward, or Traefik behind one forward on *.localhost (#1673), or a published ingress (#1626).
  access = {
    implementation = local.access_enabled ? "access.ingress" : "access.kubectl_port_forward"
    extra          = local.access_extra
  }

  portal_implementation = local.access_enabled ? "portal.static_page" : null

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
        provider                = var.cloud_provider
        implementation          = local.storage_implementation
        protocol                = "s3"
        region                  = local.stage_storage_contracts[name].region
        endpoint                = local.stage_storage_contracts[name].endpoint
        path_style_access       = local.stage_storage_contracts[name].path_style_access
        ssl_mode                = "required"
        credentials_secret_name = local.stage_storage_contracts[name].credentials_secret_name
        access_key_id_key       = local.stage_storage_contracts[name].access_key_id_key
        secret_access_key_key   = local.stage_storage_contracts[name].secret_access_key_key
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
