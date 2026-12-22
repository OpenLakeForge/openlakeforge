locals {
  catalog_type       = coalesce(try(var.catalog_contract.catalog_type, null), "rest")
  catalog_provider   = coalesce(try(var.catalog_contract.catalog_provider, null), "polaris")
  catalog_name       = coalesce(try(var.catalog_contract.catalog_name, null), try(var.catalog_contract.warehouse, null), "lakehouse_dev")
  runtime_profile    = coalesce(try(var.catalog_contract.runtime_profile, null), "polaris-rest")
  governance_enabled = try(var.governance_contract.enabled, true)

  # The tag limit and the monitoring settings live in the base values file; only the size-derived limits are set here.
  daemon_size_values = merge(
    var.max_concurrent_runs == null ? {} : {
      runCoordinator = {
        config = {
          queuedRunCoordinator = {
            maxConcurrentRuns = var.max_concurrent_runs
          }
        }
      }
    },
    var.max_run_seconds == null ? {} : {
      runMonitoring = {
        maxRuntimeSeconds = var.max_run_seconds
      }
    },
  )

  storage_env = concat(
    [
      {
        name  = "AWS_REGION"
        value = var.storage_contract.region
      },
      {
        name  = "AWS_DEFAULT_REGION"
        value = var.storage_contract.region
      },
    ],
    var.storage_contract.endpoint == null ? [] : [
      {
        name  = "AWS_ENDPOINT_URL_S3"
        value = var.storage_contract.endpoint
      },
      # S3-compatible stores such as OVHcloud reject the AWS SDK's default checksum headers (#1721).
      {
        name  = "AWS_REQUEST_CHECKSUM_CALCULATION"
        value = "when_required"
      },
      {
        name  = "AWS_RESPONSE_CHECKSUM_VALIDATION"
        value = "when_required"
      },
    ],
    var.storage_contract.path_style_access == null ? [] : [
      {
        name  = "AWS_S3_FORCE_PATH_STYLE"
        value = tostring(var.storage_contract.path_style_access)
      },
    ],
    try(var.storage_contract.ssl_mode, null) == "disabled" ? [
      {
        name  = "AWS_ALLOW_HTTP"
        value = "true"
      },
    ] : [],
    [
      {
        name  = "OPENLAKEFORGE_STORAGE_BRONZE_BUCKET"
        value = coalesce(var.storage_contract.bronze_bucket_name, var.storage_contract.bucket_name)
      },
      {
        name  = "OPENLAKEFORGE_STORAGE_SILVER_BUCKET"
        value = coalesce(try(var.storage_contract.silver_bucket_name, null), "lakehouse-silver")
      },
      {
        name  = "OPENLAKEFORGE_STORAGE_GOLD_BUCKET"
        value = coalesce(try(var.storage_contract.gold_bucket_name, null), "lakehouse-gold")
      },
      {
        name  = "OPENLAKEFORGE_STORAGE_BUCKET"
        value = coalesce(var.storage_contract.bronze_bucket_name, var.storage_contract.bucket_name)
      },
      {
        name  = "OPENLAKEFORGE_STORAGE_OPS_BUCKET"
        value = coalesce(try(var.storage_contract.ops_bucket_name, null), var.artifact_bucket_name)
      },
    ],
  )

  artifact_env = [
    {
      name  = "OPENLAKEFORGE_OPS_BUCKET_NAME"
      value = var.artifact_bucket_name
    },
    {
      name  = "OPENLAKEFORGE_ARTIFACT_BUCKET_NAME"
      value = var.artifact_bucket_name
    },
    {
      name  = "OPENLAKEFORGE_ARTIFACT_BASE_URI"
      value = var.artifact_base_uri
    },
    {
      name  = "OPENLAKEFORGE_LOG_BASE_URI"
      value = var.log_base_uri
    },
    {
      name  = "OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI"
      value = var.run_artifact_base_uri
    },
    {
      name  = "OPENLAKEFORGE_PROJECT_CODE_REVISION"
      value = var.project_code_image_revision
    },
  ]

  generic_catalog_env = [
    {
      name  = "OPENLAKEFORGE_CATALOG_TYPE"
      value = local.catalog_type
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_PROVIDER"
      value = local.catalog_provider
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_NAME"
      value = local.catalog_name
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_RUNTIME_PROFILE"
      value = local.runtime_profile
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_REST_URI"
      value = (try(var.catalog_contract.rest_uri, null) == null ? "" : try(var.catalog_contract.rest_uri, null))
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_TOKEN_URI"
      value = (try(var.catalog_contract.token_uri, null) == null ? "" : try(var.catalog_contract.token_uri, null))
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_WAREHOUSE"
      value = local.catalog_type == "glue" ? local.catalog_name : coalesce(try(var.catalog_contract.warehouse, null), local.catalog_name)
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_OAUTH_SCOPE"
      value = (try(var.catalog_contract.oauth_scope, null) == null ? "" : try(var.catalog_contract.oauth_scope, null))
    },
  ]

  glue_catalog_env = local.catalog_type == "glue" ? [
    {
      name  = "OPENLAKEFORGE_CATALOG_GLUE_REGION"
      value = coalesce(try(var.catalog_contract.glue_region, null), var.storage_contract.region)
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_GLUE_CATALOG_ID"
      value = (try(var.catalog_contract.glue_catalog_id, null) == null ? "" : try(var.catalog_contract.glue_catalog_id, null))
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_GLUE_REST_URI"
      value = coalesce(try(var.catalog_contract.glue_rest_uri, null), try(var.catalog_contract.rest_uri, null), "")
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_GLUE_REST_WAREHOUSE"
      value = coalesce(try(var.catalog_contract.glue_rest_warehouse, null), try(var.catalog_contract.warehouse, null), "")
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_GLUE_DATABASE"
      value = (try(var.catalog_contract.glue_database, null) == null ? "" : try(var.catalog_contract.glue_database, null))
    },
    {
      name  = "OPENLAKEFORGE_CATALOG_GLUE_WAREHOUSE_PREFIX"
      value = coalesce(try(var.catalog_contract.glue_warehouse_prefix, null), "warehouse/iceberg")
    },
    {
      # This account's shared default Glue catalog has no per-stage catalog
      # (#114 AWS fallback), so physical Gold schema names carry this same
      # stage prefix as Silver's databases. The dbt profile baked into the
      # project-code image (openlakeforge_runtime/dbt/profiles/trino.yml) is stage-neutral
      # and reads this at run time via `env_var(...)` to prefix its bare
      # `<product>_gold` schema name.
      name  = "OPENLAKEFORGE_CATALOG_SCHEMA_PREFIX"
      value = "${local.catalog_name}_"
    },
  ] : []

  polaris_catalog_env = local.catalog_type == "rest" ? [
    {
      name  = "POLARIS_REST_URI"
      value = (try(var.catalog_contract.rest_uri, null) == null ? "" : try(var.catalog_contract.rest_uri, null))
    },
    {
      name  = "POLARIS_TOKEN_URI"
      value = (try(var.catalog_contract.token_uri, null) == null ? "" : try(var.catalog_contract.token_uri, null))
    },
    {
      name  = "POLARIS_WAREHOUSE"
      value = coalesce(try(var.catalog_contract.warehouse, null), local.catalog_name)
    },
    {
      name  = "POLARIS_OAUTH_SCOPE"
      value = (try(var.catalog_contract.oauth_scope, null) == null ? "" : try(var.catalog_contract.oauth_scope, null))
    },
  ] : []

  # dbt and every other Trino client resolve the query service from here.
  # `profiles.yml` falls back to a bare service name, which only resolves
  # inside the query service's own namespace - never from a stage namespace.
  query_host = (
    try(var.query_contract.service_namespace, null) == null
    ? var.query_contract.service_name
    : "${var.query_contract.service_name}.${var.query_contract.service_namespace}"
  )

  query_env = !var.trino_enabled ? [] : [
    {
      name  = "OPENLAKEFORGE_QUERY_TRINO_HOST"
      value = local.query_host
    },
    {
      name  = "OPENLAKEFORGE_QUERY_TRINO_PORT"
      value = tostring(var.query_contract.http_port)
    },
    {
      name  = "OPENLAKEFORGE_QUERY_TRINO_CATALOG"
      value = var.query_contract.catalog_name
    },
  ]

  dbt_env = concat([
    {
      name = "OPENLAKEFORGE_DBT_EXECUTABLE"
      # dbt-ol only wraps dbt to post OpenLineage events, and OPENLINEAGE_URL below exists only with governance;
      # without it the wrapper would parse run artifacts after every build to emit events to nowhere.
      value = local.governance_enabled ? "dbt-ol" : "dbt"
    },
    {
      name  = "OPENLAKEFORGE_POSTGRES_SSL_MODE"
      value = var.postgresql_ssl_mode
    },
    ], var.trino_enabled ? [
    {
      name  = "OPENLAKEFORGE_DBT_TRINO_USER"
      value = coalesce(try(var.query_contract.runtime_identity_principal, null), "openlakeforge-dbt")
    },
    ] : [], local.governance_enabled ? [
    {
      name = "OPENLINEAGE_URL"
      # The contract's endpoint, not a bare service name: governance is a
      # shared service and Dagster no longer runs beside it.
      value = coalesce(
        try(var.governance_contract.endpoint, null),
        "http://${try(var.governance_contract.service_name, "openmetadata")}:${try(var.governance_contract.http_port, 8585)}",
      )
    },
    {
      name  = "OPENLINEAGE_ENDPOINT"
      value = "api/v1/openlineage/lineage"
    },
    {
      name  = "OPENLINEAGE_NAMESPACE"
      value = "dagster"
    },
  ] : [])

  dbt_secret_env = local.governance_enabled ? [
    {
      name = "OPENLINEAGE_API_KEY"
      valueFrom = {
        secretKeyRef = {
          name = var.governance_contract.ingestion_bot_secret_name
          key  = var.governance_contract.ingestion_bot_jwt_key
        }
      }
    },
  ] : []

  # Floe's Kubernetes job runner (floe_dagster.kubernetes_runner) submits
  # its ephemeral Jobs into this namespace, defaulting to "lakehouse" -
  # OpenLakeForge's own pre-#133 single-stage namespace - when unset. That
  # coincidence masked this gap until stage namespaces became "olf-<stage>"
  # (#133/#114): without it, every stage's Floe run fails RBAC-denied
  # trying to create Jobs in a namespace that no longer exists.
  namespace_env = [
    {
      name  = "NAMESPACE"
      value = var.namespace
    },
    {
      name  = "OPENLAKEFORGE_KUBE_NAMESPACE"
      value = var.namespace
    },
    # Names dlt's Bronze pipelines and their state (openlakeforge_runtime/bronze_dlt.py) and
    # gates PROD-only schedules; project activation sets the same value.
    {
      name  = "OPENLAKEFORGE_STAGE"
      value = var.stage
    },
  ]

  # Each domain's Floe Job runs on the project-code image and references the
  # Secrets below by name (openlakeforge_runtime/floe_profile.py); names only, never values.
  # `olf infra deploy`'s image bump keeps OPENLAKEFORGE_PROJECT_CODE_IMAGE in step
  # with the container image (olf/infra/k8s.py).
  floe_job_env = concat(
    [
      {
        name  = "OPENLAKEFORGE_PROJECT_CODE_IMAGE"
        value = "${var.project_code_image_repository}:${var.project_code_image_tag}"
      },
    ],
    [
      for item in [
        ["OPENLAKEFORGE_STORAGE_CREDENTIALS_SECRET_NAME", try(var.storage_contract.credentials_secret_name, null)],
        ["OPENLAKEFORGE_CATALOG_FLOE_CREDENTIALS_SECRET_NAME", try(var.catalog_contract.floe_credentials_secret_name, null)],
        ["OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_SECRET_NAME", local.governance_enabled ? try(var.governance_contract.ingestion_bot_secret_name, null) : null],
        ["OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_JWT_KEY", local.governance_enabled ? try(var.governance_contract.ingestion_bot_jwt_key, null) : null],
        ["OPENLAKEFORGE_FLOE_JOB_CPU_REQUEST", try(var.floe_job_sizing.cpu_request, null)],
        ["OPENLAKEFORGE_FLOE_JOB_MEMORY_REQUEST_MB", try(tostring(var.floe_job_sizing.memory_request_mb), null)],
        ["OPENLAKEFORGE_FLOE_JOB_MEMORY_LIMIT_MB", try(tostring(var.floe_job_sizing.memory_limit_mb), null)],
        ["OPENLAKEFORGE_FLOE_JOB_TIMEOUT_SECONDS", try(tostring(var.floe_job_sizing.timeout_seconds), null)],
      ] : { name = item[0], value = item[1] } if item[1] != null
    ],
  )

  workspace_servers = [
    for location in var.code_locations : {
      host = location.name
      port = 3030
      name = location.name
    }
  ]

  runtime_env = concat(local.storage_env, local.artifact_env, local.generic_catalog_env, local.glue_catalog_env, local.polaris_catalog_env, local.query_env, local.dbt_env, local.dbt_secret_env, local.namespace_env, local.floe_job_env)

  runtime_env_secrets = concat(
    var.storage_contract.credentials_secret_name == null ? [] : [
      {
        name = var.storage_contract.credentials_secret_name
      },
    ],
    try(var.catalog_contract.floe_credentials_secret_name, null) == null ? [] : [
      {
        name = var.catalog_contract.floe_credentials_secret_name
      },
    ],
    !local.governance_enabled || try(var.governance_contract.ingestion_bot_secret_name, null) == null ? [] : [
      {
        name = var.governance_contract.ingestion_bot_secret_name
      },
    ],
  )
}
