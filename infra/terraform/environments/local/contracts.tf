data "terraform_remote_state" "local_foundation" {
  count   = var.foundation_enabled ? 1 : 0
  backend = "local"

  config = {
    path = local.foundation_state_path
  }
}

locals {
  local_provider_name   = var.provider_name
  foundation_state_path = var.foundation_state_path != null ? abspath(pathexpand(var.foundation_state_path)) : abspath("${path.root}/../../foundations/local-kind/terraform.tfstate")

  # The platform images reach kind nodes by prefetch or `kind load`; an onprem cluster has neither and pulls them.
  platform_image_pull_policy = var.foundation_enabled ? "Never" : "IfNotPresent"

  # No foundation (provider onprem): the cluster is the operator's, named by the context variable alone. `try` because
  # the two shapes are different objects, which a conditional cannot unify.
  foundation_outputs = try(data.terraform_remote_state.local_foundation[0].outputs.foundation_contract, {
    cluster_name    = var.kube_context
    kube_context    = var.kube_context
    kubeconfig_path = local.kubeconfig_path
  })

  foundation_contract = merge(local.foundation_outputs, {
    provider              = local.local_provider_name
    implementation        = var.foundation_enabled ? "foundation.kind" : "foundation.existing"
    adapter               = var.foundation_enabled ? "foundation.kind" : "foundation.existing"
    cluster_type          = var.foundation_enabled ? "kind" : "existing"
    network_model         = "docker-bridge"
    platform_state_model  = "separate-terraform-root"
    platform_apply_order  = var.foundation_enabled ? "foundation-before-platform" : "no-foundation"
    supported_environment = "local-dev"
  })

  kubernetes_platform_contract = {
    provider       = local.local_provider_name
    implementation = "kubernetes.kind"
    adapter        = "platform.kubernetes.kind"
    # The stage a runtime consumer resolves. Shared services live in
    # `shared_namespace`; #114 replaces this single-stage view with the
    # provider-contract v3 stage index.
    namespace            = local.selected_stage_namespace
    shared_namespace     = var.shared_namespace
    stage                = local.selected_stage
    stage_namespaces     = local.stage_namespaces
    kube_context         = coalesce(try(local.foundation_contract.kube_context, null), var.kube_context)
    kubeconfig_path      = coalesce(try(local.foundation_contract.kubeconfig_path, null), local.kubeconfig_path)
    cluster_name         = try(local.foundation_contract.cluster_name, "openlakeforge-local")
    platform_apply_model = "foundation-state-kube-context"
    workload_identity    = "kubernetes-service-account"
  }

  # The generic adapter is the contract an external S3 endpoint is consumed through (#334). Local selects it only
  # to conform that contract against SeaweedFS's own S3 port: the same endpoint and Secrets, relabelled.
  storage_implementation = var.storage_adapter == "s3_compatible" ? "storage.s3_compatible.generic" : "storage.s3_compatible.seaweedfs"

  # Keyed mode (ADR 0019 D4, #1611): with `storage_sts = false` the contract names no STS, as an external store without
  # one (Scaleway, OVHcloud) does, so Polaris vends nothing and each engine reads with its stage's own key. The mode is
  # the contract's: nothing downstream reads this variable.
  # The one seam to the object store (#1619): every read of the store module's outputs goes through here, under the
  # module's own output names. A cloud store module produces the same object (docs/reference/storage-identities.md).
  object_store = one(concat(
    [for store in module.seaweedfs : {
      contract                       = store.contract
      stage_credentials              = store.stage_credentials
      log_reader_secret_name         = store.log_reader_secret_name
      quality_reader_secret_names    = store.quality_reader_secret_names
      quality_sync_secret_names      = store.quality_sync_secret_names
      audit_writer_secret_name       = store.audit_writer_secret_name
      log_collector_secret_name      = store.log_collector_secret_name
      files_secret_name              = store.files_secret_name
      alert_state_reader_secret_name = store.alert_state_reader_secret_name
      alerts_secret_name             = store.alerts_secret_name
    }],
    [for store in [local.external_object_store] : store if local.external_store],
  ))

  # The customer's own store (#1697), in the shape of the module's outputs. One key serves every consumer, so every
  # consumer reads one Secret, which olf writes with kubectl into the shared and each stage namespace: the key is in
  # no variable and no state. Each name is non-null exactly where the module's would be. Per-consumer least-privilege
  # keys are a limitation of this slice, not a property of the contract.
  external_store     = var.storage_endpoint != null
  external_s3_secret = "external-s3-creds" # SECRET_NAME in olf infra/deployment/local/external_store.py
  storage_ssl_mode   = try(startswith(var.storage_endpoint, "https://"), false) ? "required" : "disabled"
  external_object_store = {
    contract = {
      endpoint                = var.storage_endpoint
      virtual_host_endpoint   = var.storage_endpoint
      region                  = var.s3_region
      bucket_name             = local.stage_storage[local.selected_stage].bronze_bucket_name
      bucket_names            = concat(flatten([for binding in values(local.stage_storage) : [binding.bronze_bucket_name, binding.silver_bucket_name, binding.gold_bucket_name]]), [var.ops_bucket_name])
      path_style_access       = true
      credentials_secret_name = local.external_s3_secret
      access_key_id_key       = "AWS_ACCESS_KEY_ID"
      secret_access_key_key   = "AWS_SECRET_ACCESS_KEY"
    }
    stage_credentials = {
      for name in keys(local.stage_storage) : name => {
        credentials_secret_name = local.external_s3_secret
        access_key_id_key       = "AWS_ACCESS_KEY_ID"
        secret_access_key_key   = "AWS_SECRET_ACCESS_KEY"
      }
    }
    log_reader_secret_name         = local.platform_api_enabled ? local.external_s3_secret : null
    quality_reader_secret_names    = { for name in keys(local.enabled_stages) : name => local.external_s3_secret if local.platform_api_enabled }
    quality_sync_secret_names      = { for name in keys(local.quality_reconciler_secrets) : name => local.external_s3_secret }
    audit_writer_secret_name       = local.platform_api_enabled ? local.external_s3_secret : null
    log_collector_secret_name      = local.external_s3_secret
    files_secret_name              = local.platform_api_enabled ? local.external_s3_secret : null
    alert_state_reader_secret_name = (local.platform_api_enabled && local.alerts_enabled) ? local.external_s3_secret : null
    alerts_secret_name             = local.alerts_enabled ? local.external_s3_secret : null
  }

  seaweedfs_contract = { for key, value in local.object_store.contract : key => value if var.storage_sts || !startswith(key, "sts_") }

  stage_storage_contracts = {
    for name, binding in local.stage_storage : name => merge(local.seaweedfs_contract, {
      provider                = local.local_provider_name
      implementation          = local.storage_implementation
      adapter                 = local.storage_implementation
      logical_name            = "stage/${name}/storage"
      protocol                = "s3"
      auth_mode               = "static-access-key-secret"
      secret_delivery_mode    = "kubernetes-secret-env"
      workload_identity       = false
      ssl_mode                = local.storage_ssl_mode
      ingress_mode            = "cluster-internal"
      local_only              = true
      future_adapter_shapes   = ["storage.aws_s3"]
      bronze_bucket_name      = binding.bronze_bucket_name
      silver_bucket_name      = binding.silver_bucket_name
      gold_bucket_name        = binding.gold_bucket_name
      credentials_secret_name = local.object_store.stage_credentials[name].credentials_secret_name
      access_key_id_key       = local.object_store.stage_credentials[name].access_key_id_key
      secret_access_key_key   = local.object_store.stage_credentials[name].secret_access_key_key
    })
  }

  # Shared platform services keep their own administrative S3 binding. Runtime
  # workloads below receive only the corresponding stage_storage_contract.
  storage_contract = merge(local.seaweedfs_contract, {
    provider              = local.local_provider_name
    implementation        = local.storage_implementation
    adapter               = local.storage_implementation
    logical_name          = "lakehouse_storage"
    protocol              = "s3"
    auth_mode             = "static-access-key-secret"
    secret_delivery_mode  = "kubernetes-secret-env"
    workload_identity     = false
    ssl_mode              = local.storage_ssl_mode
    ingress_mode          = "cluster-internal"
    local_only            = true
    future_adapter_shapes = ["storage.aws_s3"]
    bronze_bucket_name    = local.stage_storage[local.selected_stage].bronze_bucket_name
    silver_bucket_name    = local.stage_storage[local.selected_stage].silver_bucket_name
    gold_bucket_name      = local.stage_storage[local.selected_stage].gold_bucket_name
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

    provider              = local.local_provider_name
    implementation        = "metadata_database.postgresql.in_cluster"
    adapter               = "metadata_database.postgresql.in_cluster"
    engine                = "postgresql"
    logical_name          = "platform_metadata"
    auth_mode             = "static-password-secret"
    secret_delivery_mode  = "kubernetes-secret-env"
    ssl_mode              = "disabled"
    endpoint              = "${module.postgresql.contract.host}:${module.postgresql.contract.port}"
    local_only            = true
    future_adapter_shapes = ["metadata_database.aws_rds_postgresql"]
  })

  catalog_contract = merge(module.polaris.contract, {
    provider                   = local.local_provider_name
    implementation             = "catalog.iceberg_rest.polaris"
    adapter                    = "catalog.iceberg_rest.polaris"
    logical_name               = "iceberg_catalog"
    catalog_provider           = "polaris"
    catalog_type               = "rest"
    catalog_name               = "lakehouse_${local.selected_stage}"
    runtime_profile            = "polaris-rest"
    trino_catalog_name         = "iceberg"
    default_warehouse_location = "s3://${local.stage_storage[local.selected_stage].silver_bucket_name}"
    catalog_namespace_model    = local.catalog_namespace_model
    auth_mode                  = "oauth-client-secret"
    secret_delivery_mode       = "kubernetes-secret-env"
    ssl_mode                   = "disabled"
    endpoint                   = module.polaris.contract.rest_uri
    ingress_mode               = "cluster-internal"
    local_only                 = true
    implemented_catalog_types  = ["rest"]
    future_catalog_types       = ["glue"]
    future_adapter_shapes      = ["catalog.aws_glue"]
    trino_support              = ["rest", "glue"]
    dagster_support            = ["rest"]
    floe_support               = ["rest"]
    dbt_support                = ["rest"]
    openmetadata_support       = ["rest"]
    catalog_database_fqn       = "polaris.lakehouse_${local.selected_stage}"
    # Per-product namespaces and schema FQNs are deliberately absent: Phase 2
    # reconciles them from the descriptors (ADR 0002), and olf/infra/contracts.py
    # derives both from the same inventory when the contract omits them.
  })

  stage_catalog_contracts = {
    for name, binding in module.polaris.stage_contracts : name => merge(binding, {
      provider                  = local.local_provider_name
      implementation            = "catalog.iceberg_rest.polaris"
      adapter                   = "catalog.iceberg_rest.polaris"
      logical_name              = "stage/${name}/catalog"
      catalog_provider          = "polaris"
      catalog_type              = "rest"
      runtime_profile           = "polaris-rest"
      catalog_namespace_model   = local.catalog_namespace_model
      auth_mode                 = "oauth-client-secret"
      secret_delivery_mode      = "kubernetes-secret-env"
      ssl_mode                  = "disabled"
      endpoint                  = module.polaris.contract.rest_uri
      ingress_mode              = "cluster-internal"
      local_only                = true
      implemented_catalog_types = ["rest"]
      future_catalog_types      = ["glue"]
      future_adapter_shapes     = ["catalog.aws_glue"]
      trino_support             = ["rest", "glue"]
      dagster_support           = ["rest"]
      floe_support              = ["rest"]
      dbt_support               = ["rest"]
      openmetadata_support      = ["rest"]
      catalog_database_fqn      = "polaris.${binding.catalog_name}"
    })
  }

  governance_contract = merge(local.governance_enabled ? module.openmetadata[0].contract : {}, {
    enabled        = local.governance_enabled
    provider       = local.local_provider_name
    implementation = "governance.openmetadata"
    adapter        = "governance.openmetadata"
    logical_name   = "governance_catalog"
    auth_mode      = "local-development"
    endpoint       = local.governance_enabled ? "http://${module.openmetadata[0].contract.service_name}.${module.openmetadata[0].contract.service_namespace}:${module.openmetadata[0].contract.http_port}" : null
    ingress_mode   = "cluster-internal"
    local_only     = true
  })

  selected_stage_analytics = contains(keys(local.analytics_stages), local.selected_stage)

  # `try`, not a conditional: indexing a for_each module with a key it does
  # not have is an error even on the unselected branch of a ternary.
  reporting_contract = merge(try(module.superset[local.selected_stage].contract, {}), {
    enabled        = local.selected_stage_analytics
    provider       = local.local_provider_name
    implementation = "reporting.superset"
    adapter        = "reporting.superset"
    logical_name   = "bi_reporting"
    auth_mode      = "local-development"
    endpoint = try(
      "http://${module.superset[local.selected_stage].contract.service_name}.${local.selected_stage_namespace}:${module.superset[local.selected_stage].contract.http_port}",
      null,
    )
    ingress_mode = "cluster-internal"
    local_only   = true
  })

  # Each stage runs its own coordinator in its own namespace (ADR 0019
  # D8). Namespace-qualified: stage-scoped Dagster and Superset resolve
  # this from their own namespace, where a bare service name would not resolve.
  stage_query_endpoints = { for name, namespace in local.stage_namespaces : name => "http://trino.${namespace}:8080" }

  # The contract's shared.query binding is required by the parser until AWS
  # and Azure stop sharing one Trino; here it names the selected stage's.
  query_contract = {
    provider            = local.local_provider_name
    implementation      = "query.trino"
    adapter             = "query.trino"
    logical_name        = "sql_query"
    service_name        = "trino"
    service_namespace   = local.selected_stage_namespace
    http_port           = 8080
    endpoint            = local.stage_query_endpoints[local.selected_stage]
    catalog_name        = local.catalog_contract.trino_catalog_name
    supported_catalogs  = ["rest", "glue"]
    active_catalog_type = local.catalog_contract.catalog_type
    storage_ref         = local.storage_contract.logical_name
    catalog_ref         = local.catalog_contract.logical_name
    ingress_mode        = "cluster-internal"
    future_adapter_shapes = [
      "query.trino",
    ]
  }

  orchestration_contract = {
    provider          = local.local_provider_name
    implementation    = "orchestration.dagster"
    adapter           = "orchestration.dagster"
    logical_name      = "orchestration"
    service_name      = "dagster-dagster-webserver"
    service_namespace = local.selected_stage_namespace
    http_port         = 80
    endpoint          = "http://dagster-dagster-webserver.${local.selected_stage_namespace}:80"
    code_locations = [
      {
        name               = "openlakeforge-dagster"
        definitions_module = "lakehouse_code.pipelines.definitions"
      },
    ]
    runner                    = "kubernetes-run-launcher"
    project_code_image        = "${var.project_code_image_repository}:${var.project_code_image_tag}"
    project_code_image_policy = var.project_code_image_pull_policy
    log_base_uri              = local.log_base_uri
    run_artifact_base_uri     = local.run_artifact_base_uri
    supported_catalogs        = ["rest"]
    active_catalog_type       = local.catalog_contract.catalog_type
    storage_ref               = local.storage_contract.logical_name
    catalog_ref               = local.catalog_contract.logical_name
    artifact_bucket_ref       = "ops_artifacts"
    local_only                = true
    future_adapter_shapes     = ["orchestration.dagster"]
  }

  artifact_registry_contract = {
    provider                  = local.local_provider_name
    implementation            = var.foundation_enabled ? "artifacts.local_kind_image_load" : "artifacts.registry_pull"
    adapter                   = var.foundation_enabled ? "artifacts.local_kind_image_load" : "artifacts.registry_pull"
    logical_name              = "runtime_images"
    project_code_image        = "${var.project_code_image_repository}:${var.project_code_image_tag}"
    project_code_image_policy = var.project_code_image_pull_policy
    distribution_mode         = var.foundation_enabled ? "kind-load" : "registry-pull"
    target_cluster            = local.kubernetes_platform_contract.cluster_name
    local_only                = true
    future_adapter_shapes     = ["artifacts.ecr"]
  }

  artifact_bucket_contract = {
    provider                 = local.local_provider_name
    implementation           = "artifacts.s3_compatible_bucket"
    adapter                  = "artifacts.local_s3_compatible_bucket"
    logical_name             = "ops_artifacts"
    bucket_name              = var.ops_bucket_name
    artifact_base_uri        = local.artifact_base_uri
    access_mode              = "remote"
    log_base_uri             = local.log_base_uri
    run_artifact_base_uri    = local.run_artifact_base_uri
    distribution_mode        = "s3-compatible-upload"
    storage_ref              = local.storage_contract.logical_name
    credentials_secret_name  = local.storage_contract.credentials_secret_name
    access_key_id_key        = local.storage_contract.access_key_id_key
    secret_access_key_key    = local.storage_contract.secret_access_key_key
    local_upload_access_mode = "kubectl-port-forward"
    local_only               = true
    future_adapter_shapes    = ["artifacts.aws_s3"]
  }

  artifact_contract = merge(local.artifact_registry_contract, {
    implementation        = var.foundation_enabled ? "artifacts.local_kind_and_s3" : "artifacts.registry_pull_and_s3"
    adapter               = var.foundation_enabled ? "artifacts.local_kind_and_s3" : "artifacts.registry_pull_and_s3"
    ops_bucket_name       = local.artifact_bucket_contract.bucket_name
    artifact_base_uri     = local.artifact_bucket_contract.artifact_base_uri
    log_base_uri          = local.artifact_bucket_contract.log_base_uri
    run_artifact_base_uri = local.artifact_bucket_contract.run_artifact_base_uri
  })

  secrets_contract = {
    provider              = local.local_provider_name
    implementation        = "secrets.kubernetes_secret"
    adapter               = "secrets.kubernetes_secret"
    backend               = "kubernetes"
    delivery_mode         = "env-from-secret"
    rotation_mode         = "manual-development"
    references_only       = true
    local_only            = true
    future_adapter_shapes = ["secrets.aws_secrets_manager_or_external_secrets"]
  }

  # ADR 0014: the product-level role model, identical on every provider.
  identity_roles = yamldecode(file("${path.root}/../../../../release/identity-roles.yaml"))

  # Block presence in the profile is the switch (ADR 0013/0014): no spec.access,
  # no ingress; no spec.identity, no issuer and no perimeter.
  access_enabled       = var.access_base_domain != null
  portal_enabled       = local.access_enabled && var.access_portal_enabled
  static_pages_enabled = local.access_enabled && !local.portal_enabled
  identity_enabled     = var.identity_issuer != null
  # `tls: none` is plain HTTP on *.localhost; `local-ca` terminates HTTPS at
  # Traefik with a route certificate; `external` has the customer's edge
  # terminate it, so Traefik serves HTTP but every URL, callback and cookie is
  # https. cert-manager and the local CA stay deployed with spec.access.
  route_tls    = local.access_enabled && var.access_tls == "local-ca"
  public_https = local.access_enabled && var.access_tls != "none"
  route_scheme = local.public_https ? "https" : "http"
  tls_mode     = local.route_tls ? "ingress-terminated" : (local.public_https ? "edge-terminated" : "none")
  # coalesce() skips "" too, so it fails on a null quickstart domain.
  base_domain = var.access_base_domain == null ? "" : var.access_base_domain

  identity_dex      = var.identity_issuer == "github"
  identity_deployed = local.identity_dex

  # Every login returns to this one host, which the perimeter proxy answers;
  # the session cookie on .<base_domain> then covers every route.
  perimeter_callback_host = "oauth2.${local.base_domain}"

  # Clears the perimeter cookie, then lands on the portal's signed-out page.
  # Superset's Logout and the portal's Sign out button both use it.
  sign_out_url = local.identity_deployed ? "${local.route_scheme}://${local.perimeter_callback_host}/oauth2/sign_out?rd=${urlencode("${local.route_scheme}://${local.base_domain}/signed-out.html")}" : null

  # Dex returns `groups` only for its scope and a refresh token only for
  # offline_access (ADR 0014).
  identity_scope = local.identity_dex ? "openid email profile groups offline_access" : "openid email profile"

  # Where each consumer's client may send the browser back. Superset's callback
  # is Flask-AppBuilder's /oauth-authorized/<provider>, provider `olf`.
  identity_consumer_redirects = {
    superset = flatten([for name in keys(local.analytics_stages) : [
      "${local.route_scheme}://superset-${name}.${local.base_domain}/oauth-authorized/olf",
      # Superset's database OAuth2 flow (per-user data access, #968) returns here.
      "${local.route_scheme}://superset-${name}.${local.base_domain}/api/v1/database/oauth2/",
    ]])
    openmetadata = local.governance_enabled ? ["${local.route_scheme}://openmetadata.${local.base_domain}/callback"] : [] # OpenMetadata's code-flow callback
  }
  identity_client_redirects = {
    for name in ["perimeter", "superset", "openmetadata"] : name => {
      redirect_uris = name == "perimeter" ? ["${local.route_scheme}://${local.perimeter_callback_host}/oauth2/callback"] : local.identity_consumer_redirects[name]
    }
  }

  # Public clients hold no secret: the CLI proves possession with PKCE and a
  # loopback redirect, which the issuer accepts on any port.
  identity_public_clients = ["olf-cli"]

  # Consumer-facing identity.oidc fields (ADR 0014). With an external issuer
  # the operator provisions the client Secrets, named by consumer like the
  # adapter's own; client ids default to the consumer names unless the issuer
  # assigned its own (client_ids).
  # `cond ? contract : {}` cannot unify the issuer contract with an empty
  # object; try() returns whichever branch succeeds without that constraint.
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

  identity_contract = {
    provider              = local.local_provider_name
    implementation        = local.identity_enabled ? "identity.oidc" : "identity.none"
    adapter               = !local.identity_enabled ? "identity.none" : local.identity_dex ? "identity.dex" : "identity.external_oidc"
    auth_mode             = "oidc"
    oidc_enabled          = true
    workload_identity     = "kubernetes-service-account"
    local_only            = true
    future_adapter_shapes = ["identity.aws_iam_pod_identity"]
  }

  # ADR 0013: user-facing services only, keyed by contract ref. A stage route
  # carries its stage label, a shared one none. Disabled capabilities are
  # absent because their module instances are; storage admin, databases and
  # code servers are never listed.
  service_routes = !local.access_enabled ? {} : merge(
    {
      for name in keys(local.enabled_stages) : "stage/${name}/orchestration" => {
        host         = "dagster-${name}.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = module.dagster[name].namespace
        service_name = module.dagster[name].webserver_service_name
        service_port = module.dagster[name].webserver_port
      }
    },
    {
      for name in keys(local.analytics_stages) : "stage/${name}/reporting" => {
        host         = "superset-${name}.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = module.superset[name].namespace
        service_name = module.superset[name].service_name
        service_port = module.superset[name].http_port
      }
    },
    {
      for name in keys(local.trino_stages) : "stage/${name}/query" => {
        host         = "trino-${name}.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = local.stage_namespaces[name]
        service_name = module.trino[name].service_name
        service_port = module.trino[name].http_port
      }
    },
    local.identity_deployed ? {
      # The login surface: never granted a role and never behind the perimeter.
      "shared/identity" = {
        host         = "auth.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.dex[0].service_name
        service_port = module.dex[0].http_port
      }
    } : {},
    local.governance_enabled ? {
      "shared/governance_service" = {
        host         = "openmetadata.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.openmetadata[0].contract.service_name
        service_port = module.openmetadata[0].contract.http_port
      }
    } : {},
  )

  # The landing page lists the routes above, minus the identity login surface
  # (Dex has no account page) and never itself: shared/portal is added only in
  # access_routes, with a certificate naming the apex explicitly.
  portal_links = {
    for ref, route in local.service_routes : ref => {
      stage = startswith(ref, "stage/") ? split("/", ref)[1] : "shared"
      name  = element(split("/", ref), length(split("/", ref)) - 1)
      url   = "${local.route_scheme}://${route.host}"
    } if ref != "shared/identity"
  }

  access_routes = !local.access_enabled ? {} : merge(local.service_routes, !local.portal_enabled ? {} : {
    "shared/portal" = {
      host         = local.base_domain
      tls_host     = local.base_domain
      namespace    = kubernetes_namespace_v1.shared.metadata[0].name
      service_name = module.portal[0].service_name
      service_port = module.portal[0].service_port
    }
  })

  # Without the portal the base domain root answers a bare page. Not a contract route: nothing
  # links to it, so it stays out of access_routes and the access contract.
  static_root_routes = !local.static_pages_enabled ? {} : {
    "shared/root" = {
      host         = local.base_domain
      tls_host     = local.base_domain
      namespace    = kubernetes_namespace_v1.shared.metadata[0].name
      service_name = module.static_pages[0].service_name
      service_port = module.static_pages[0].service_port
    }
  }

  # ADR 0014 D3: everything user-facing except the login surface sits
  # behind the perimeter, so a new route is protected without being listed.
  perimeter_protected_refs = [for ref in keys(local.access_routes) : ref if ref != "shared/identity"]

  # Trino's /v1 for a person's own queries (ADR 0019): each stage's query host
  # with its own floor, every role, where the Web UI keeps the data-engineer one.
  # Only when people sign in with GitHub: the perimeter checks their token,
  # and Polaris decides what it reads.
  query_api_enabled = local.identity_dex

  # What Traefik routes: the contract's routes, each tagged with the access
  # group that gates it, plus the perimeter's own login callback.
  ingress_routes = merge(
    { for ref, route in merge(local.access_routes, local.static_root_routes) : ref => merge(route, { group = local.identity_enabled ? lookup(module.perimeter[0].route_group, ref, "") : "" }) },
    !local.identity_enabled ? {} : {
      # The page Logout lands on: an unprotected route to the portal service
      # (or the static pages without one), so it loads with no perimeter session.
      "portal/signed-out" = {
        host         = local.base_domain
        tls_host     = local.base_domain
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = local.portal_enabled ? module.portal[0].service_name : module.static_pages[0].service_name
        service_port = local.portal_enabled ? module.portal[0].service_port : module.static_pages[0].service_port
        path         = "/signed-out.html"
        group        = ""
      }
      "perimeter/callback" = {
        host         = local.perimeter_callback_host
        tls_host     = "*.${local.base_domain}"
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.perimeter[0].callback_service_name
        service_port = module.perimeter[0].port
        path         = "/oauth2"
        group        = ""
      }
    },
    !local.query_api_enabled ? {} : {
      # Longer than the host-only rule of stage/<s>/query, so Traefik ranks it first.
      for name in keys(local.trino_stages) : "stage/${name}/query_api" => merge(local.access_routes["stage/${name}/query"], {
        path  = "/v1"
        group = module.perimeter[0].route_group["stage/${name}/query_api"]
      })
    },
    length(module.platform_api) == 0 ? {} : {
      # Not a contract route: the API is a path on the portal's host. It sits
      # behind the lowest floor, which every canonical role clears, and its own
      # permission matrix decides above that (ADR 0021, decision 3). Its group
      # is the one whose middleware also passes the session's ID token on.
      "platform-api" = {
        host         = local.base_domain
        tls_host     = local.base_domain
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.platform_api[0].service_name
        service_port = module.platform_api[0].service_port
        path         = module.platform_api[0].path
        group        = local.identity_enabled ? module.perimeter[0].api_group : ""
      }
    },
  )

  access_contract = {
    provider             = local.local_provider_name
    implementation       = local.access_enabled ? "access.ingress" : "access.port_forward"
    adapter              = local.access_enabled ? "access.traefik_cert_manager" : "access.kubectl_port_forward"
    ingress_class_name   = try(module.traefik[0].ingress_class_name, null)
    cluster_issuer_name  = try(module.cert_manager[0].cluster_issuer_name, null)
    base_domain          = var.access_base_domain
    tls                  = var.access_tls
    tls_mode             = local.tls_mode
    internal_access_mode = "cluster-dns"
    routes = {
      for ref, route in local.access_routes : ref => { url = "${local.route_scheme}://${route.host}", enabled = true, exposure = "user-facing" }
    }
    perimeter  = try(module.perimeter[0].contract, null)
    local_only = true
  }

  observability_contract = {
    provider              = local.local_provider_name
    implementation        = "observability.object_log_archive"
    adapter               = "observability.object_log_archive"
    metrics_enabled       = local.metrics_enabled
    tracing_enabled       = false
    logs_mode             = "s3-compatible-object-archive"
    log_base_uri          = local.log_base_uri
    compute_log_uri       = "${local.log_base_uri}/dagster/compute"
    kubernetes_log_uri    = "${local.log_base_uri}/k8s"
    artifact_bucket_ref   = local.artifact_bucket_contract.logical_name
    local_only            = true
    future_adapter_shapes = ["observability.loki_grafana", "observability.managed_prometheus", "observability.cloudwatch"]
  }

  provider_contracts = module.provider_contract.provider_contracts
}

# The contract document, the per-stage metadata database contracts and the
# cross-field checks come from the shared module; this root supplies only what
# is specific to the local provider.
module "provider_contract" {
  source = "../../modules/contracts/provider-contract"

  profile_name            = var.profile_name
  provider_name           = local.local_provider_name
  environment_label       = "local"
  shared_namespace        = var.shared_namespace
  stage_namespaces        = local.stage_namespaces
  kube_context            = local.kubernetes_platform_contract.kube_context
  foundation_kube_context = local.foundation_contract.kube_context

  observability = var.observability
  # The Prometheus Service when metrics are enabled (ADR 0024, D10); a
  # profile that turns them off has no endpoint to publish.
  metrics_query = local.metrics_enabled ? { api = "prometheus-http-v1", url = module.metrics[0].query_url } : { api = null, url = null }
  # Archive, metrics (ADR 0024) and webhook alerting (ADR 0023): no adapter implements search or Grafana yet.
  # #22 slice b flips those as each one lands, so a profile that asks for one
  # reads as requested-but-unsupported rather than as working.
  observability_support = {
    logs_archive = true
    # Applied as a SeaweedFS filer path TTL on each v2 prefix (module seaweedfs, object_retention; ADR 0022, decision 6).
    # A customer store keeps its own lifecycle policy, which olf does not write (#1697).
    logs_archive_retention = !local.external_store
    logs_search            = false
    metrics                = true
    # Prometheus deletes blocks past retention_days itself.
    metrics_retention = true
    grafana           = false
    alerts            = true
  }

  implementations = {
    foundation          = local.foundation_contract.implementation
    kubernetes_platform = local.kubernetes_platform_contract.implementation
    metadata_database   = local.metadata_database_contract.implementation
    secrets             = local.secrets_contract.implementation
    observability       = local.observability_contract.implementation
    artifact_registry   = local.artifact_registry_contract.implementation
  }

  query           = local.query_contract
  catalog_service = local.catalog_contract
  catalog         = local.catalog_contract

  # The shared admin identity: olf publishes immutable project revisions
  # outside any stage's activations/<stage> prefix (project/revisions/...), so
  # it cannot use a stage's own narrower storage identity.
  ops_storage = local.artifact_bucket_contract

  identity = {
    implementation = local.identity_contract.implementation
    roles          = local.identity_roles
    extra          = local.identity_oidc
  }

  access = {
    implementation = local.access_contract.implementation
    # A port-forward contract carries none of the ingress fields (ADR 0013).
    # Filtered for expressions, not `cond ? {...} : {}`: Terraform cannot
    # unify an empty object with one holding nested objects (routes).
    extra = merge(
      {
        for key, value in {
          base_domain = local.access_contract.base_domain
          tls         = local.access_contract.tls
          tls_mode    = local.access_contract.tls_mode
          routes      = local.access_contract.routes
          local_only  = local.access_contract.local_only
        } : key => value if local.access_enabled
      },
      { for key, value in { perimeter = local.access_contract.perimeter } : key => value if local.identity_enabled },
    )
  }

  portal_implementation = local.portal_enabled ? "portal.static_page" : null

  # OpenMetadata is one shared instance across every governed stage, so its
  # binding is shared rather than duplicated per stage - a stage merely
  # references it. With no OM instance deployed there is nothing to reference.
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
      query_service_ref    = "stage/${name}/query"
      query_endpoint       = local.stage_query_endpoints[name]
      # The parser requires the endpoint; this says nothing listens there.
      query_extra = { for key, value in { coordinator = "none" } : key => value if !var.trino_enabled }
      # Deterministic OpenMetadata pipeline- and dashboard-service roots (#131).
      # Present for every enabled stage, not just governed ones: the name itself
      # is a stage property, independent of whether anything registers it.
      # Sourced from stage_databases rather than a literal "dagster_${name}" so
      # the two never drift.
      pipeline_service_name  = local.stage_databases["dagster_${name}"].db_name
      dashboard_service_name = stage.analytics ? local.stage_databases["superset_${name}"].db_name : null
      storage = merge({
        provider                = local.local_provider_name
        implementation          = local.stage_storage_contracts[name].implementation
        protocol                = "s3"
        region                  = var.s3_region
        endpoint                = local.stage_storage_contracts[name].endpoint
        virtual_host_endpoint   = local.stage_storage_contracts[name].virtual_host_endpoint
        path_style_access       = true
        ssl_mode                = local.storage_ssl_mode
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
        }, {
        for key, value in {
          sts_endpoint = try(local.stage_storage_contracts[name].sts_endpoint, null)
          sts_role_arn = try(local.stage_storage_contracts[name].sts_role_arn, null)
        } : key => value if var.storage_sts
        }, {
        # The in-cluster Service olf forwards to; a customer store has none.
        for key, value in {
          s3_service_name = try(local.stage_storage_contracts[name].s3_service_name, null)
          s3_service_port = try(local.stage_storage_contracts[name].s3_service_port, null)
        } : key => value if !local.external_store
      })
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

check "local_contract_adapters_are_explicit" {
  assert {
    condition = alltrue([
      local.foundation_contract.provider == local.local_provider_name && local.foundation_contract.implementation != "" && local.foundation_contract.adapter != "",
      local.kubernetes_platform_contract.provider == local.local_provider_name && local.kubernetes_platform_contract.implementation != "" && local.kubernetes_platform_contract.adapter != "",
      local.storage_contract.provider == local.local_provider_name && local.storage_contract.implementation != "" && local.storage_contract.adapter != "",
      local.metadata_database_contract.provider == local.local_provider_name && local.metadata_database_contract.implementation != "" && local.metadata_database_contract.adapter != "",
      local.catalog_contract.provider == local.local_provider_name && local.catalog_contract.implementation != "" && local.catalog_contract.adapter != "",
      local.query_contract.provider == local.local_provider_name && local.query_contract.implementation != "" && local.query_contract.adapter != "",
      local.orchestration_contract.provider == local.local_provider_name && local.orchestration_contract.implementation != "" && local.orchestration_contract.adapter != "",
      local.governance_contract.provider == local.local_provider_name && local.governance_contract.implementation != "" && local.governance_contract.adapter != "",
      local.reporting_contract.provider == local.local_provider_name && local.reporting_contract.implementation != "" && local.reporting_contract.adapter != "",
      local.artifact_registry_contract.provider == local.local_provider_name && local.artifact_registry_contract.implementation != "" && local.artifact_registry_contract.adapter != "",
      local.artifact_bucket_contract.provider == local.local_provider_name && local.artifact_bucket_contract.implementation != "" && local.artifact_bucket_contract.adapter != "",
      local.secrets_contract.provider == local.local_provider_name && local.secrets_contract.implementation != "" && local.secrets_contract.adapter != "",
      local.identity_contract.provider == local.local_provider_name && local.identity_contract.implementation != "" && local.identity_contract.adapter != "",
      local.access_contract.provider == local.local_provider_name && local.access_contract.implementation != "" && local.access_contract.adapter != "",
      local.observability_contract.provider == local.local_provider_name && local.observability_contract.implementation != "" && local.observability_contract.adapter != "",
    ])
    error_message = "Every local provider contract must declare provider, implementation, and adapter."
  }
}

check "openmetadata_catalog_fqn_uses_lakehouse_database" {
  assert {
    condition     = local.catalog_contract.catalog_database_fqn == "polaris.lakehouse_${local.selected_stage}" && local.catalog_contract.catalog_name != "default"
    error_message = "OpenMetadata catalog assets must resolve under polaris.<catalog_name>, not polaris.default."
  }
}
