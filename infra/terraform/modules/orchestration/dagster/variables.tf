variable "namespace" {
  description = "Kubernetes namespace where Dagster is deployed."
  type        = string
}

variable "stage" {
  description = "Stage this Dagster serves (dev, prod), exported to its pods as OPENLAKEFORGE_STAGE."
  type        = string
}

variable "release_name" {
  description = "Helm release name."
  type        = string
  default     = "dagster"
}

variable "chart_repository" {
  description = "Dagster Helm chart repository."
  type        = string
  default     = "https://dagster-io.github.io/helm"
}

variable "chart_version" {
  description = "Dagster Helm chart version. Keep this aligned with the project-code Dagster Python package."
  type        = string
  default     = "1.13.31"
}

variable "chart_package_path" {
  description = "Optional local Dagster Helm chart package path."
  type        = string
  default     = null
}

variable "base_values_file" {
  description = "Path to the non-secret base Helm values file."
  type        = string
}

variable "project_code_image_repository" {
  description = "Project-code image repository used by the Dagster code server and run pods."
  type        = string
  default     = "ghcr.io/openlakeforge/openlakeforge/project-code"
}

variable "project_code_image_tag" {
  description = "Project-code image tag used by the Dagster code server and run pods."
  type        = string
  default     = "local"
}

variable "project_code_image_pull_policy" {
  description = "Project-code image pull policy used by the Dagster code server and run pods."
  type        = string
  default     = "IfNotPresent"
}

variable "project_code_image_revision" {
  description = "Project-code image revision used to force Dagster pod rollouts when the tag is reused."
  type        = string
  default     = "manual"
}

variable "run_pod_resources" {
  description = "Requests and limits for every Dagster run pod, which also runs the dlt Bronze extract and dbt. No CPU limit, so a run is never throttled; the memory limit turns a runaway extract into an OOMKilled run pod rather than node pressure on its neighbours."
  type = object({
    requests = map(string)
    limits   = map(string)
  })
  nullable = false
  default = {
    requests = { cpu = "250m", memory = "512Mi" }
    limits   = { memory = "2Gi" }
  }
}

variable "max_concurrent_runs" {
  description = "How many runs the stage's run queue lets execute at once, from release/query-sizes.yaml. Null leaves the queue at the chart's default of no limit."
  type        = number
  default     = null
}

variable "code_locations" {
  description = "Dagster user-code deployments and Python modules exposing Definitions. A merged location saves pods but a load failure affects every domain; split locations isolate load and restart failures at one pod per domain."
  type = list(object({
    name               = string
    definitions_module = string
  }))
  default = [
    {
      name               = "openlakeforge-dagster"
      definitions_module = "lakehouse_code.pipelines.definitions"
    },
  ]
}

variable "artifact_bucket_name" {
  description = "S3-compatible operational artifact bucket used for logs, reports, and run artifacts."
  type        = string
}

variable "artifact_base_uri" {
  description = "S3 base URI of the operational artifact bucket."
  type        = string
}

variable "log_base_uri" {
  description = "S3 base URI where platform logs are archived."
  type        = string
}

variable "run_artifact_base_uri" {
  description = "S3 base URI where tool run artifacts are archived."
  type        = string
}

variable "storage_contract" {
  description = "S3-compatible storage contract consumed by Dagster and run pods."
  type = object({
    endpoint                = optional(string)
    region                  = string
    bucket_name             = string
    bronze_bucket_name      = optional(string)
    silver_bucket_name      = optional(string)
    gold_bucket_name        = optional(string)
    ops_bucket_name         = optional(string)
    path_style_access       = optional(bool)
    credentials_secret_name = optional(string)
    access_key_id_key       = optional(string)
    secret_access_key_key   = optional(string)
    provider                = optional(string)
    implementation          = optional(string)
    auth_mode               = optional(string)
    ssl_mode                = optional(string)
    ingress_mode            = optional(string)
  })
}

variable "catalog_contract" {
  description = "Iceberg catalog contract consumed by Dagster and run pods. Current local uses REST/Polaris; future provider profiles may use Glue."
  type = object({
    rest_uri                     = optional(string)
    token_uri                    = optional(string)
    warehouse                    = optional(string)
    oauth_scope                  = optional(string)
    floe_credentials_secret_name = optional(string)
    floe_client_id_key           = optional(string)
    floe_client_secret_key       = optional(string)
    catalog_type                 = optional(string)
    catalog_provider             = optional(string)
    catalog_name                 = optional(string)
    runtime_profile              = optional(string)
    trino_catalog_name           = optional(string)
    default_warehouse_location   = optional(string)
    glue_catalog_id              = optional(string)
    glue_region                  = optional(string)
    glue_rest_uri                = optional(string)
    glue_rest_warehouse          = optional(string)
    glue_database                = optional(string)
    glue_warehouse_prefix        = optional(string)
    provider                     = optional(string)
    implementation               = optional(string)
    auth_mode                    = optional(string)
    ssl_mode                     = optional(string)
    endpoint                     = optional(string)
    ingress_mode                 = optional(string)
  })
}

variable "trino_enabled" {
  description = "Whether the stage has a Trino. False leaves the Trino host, port, catalog and dbt user out of the run pods' environment."
  type        = bool
  default     = true
}

variable "query_contract" {
  description = "Query-engine contract consumed by dbt and the runtime. `service_namespace` is where the shared query service runs, which is not this instance's namespace on a stage-aware cluster."
  type = object({
    service_name               = string
    http_port                  = number
    catalog_name               = string
    service_namespace          = optional(string)
    endpoint                   = optional(string)
    runtime_identity_principal = optional(string)
  })
}

variable "postgresql_contract" {
  description = "Metadata PostgreSQL contract consumed by Dagster."
  type = object({
    host                            = string
    port                            = number
    dagster_db_name                 = string
    dagster_db_user                 = string
    dagster_credentials_secret_name = string
    provider                        = optional(string)
    implementation                  = optional(string)
    auth_mode                       = optional(string)
    ssl_mode                        = optional(string)
    endpoint                        = optional(string)
  })
}

variable "postgresql_ssl_mode" {
  description = "PostgreSQL sslmode advertised by the active metadata database contract."
  type        = string
  default     = "disable"
}

variable "governance_contract" {
  description = "Optional OpenMetadata governance contract passed from the environment contract."
  type = object({
    enabled                   = optional(bool, true)
    service_name              = optional(string)
    http_port                 = optional(number)
    ingestion_bot_secret_name = optional(string)
    ingestion_bot_jwt_key     = optional(string)
    provider                  = optional(string)
    implementation            = optional(string)
    auth_mode                 = optional(string)
    endpoint                  = optional(string)
    ingress_mode              = optional(string)
  })
}

variable "service_account_annotations" {
  description = "Optional annotations for Dagster service accounts, used by AWS workload identity integrations."
  type        = map(string)
  default     = {}
}

variable "max_run_seconds" {
  description = "Dagster run monitoring's maxRuntimeSeconds: how long a run may run before the daemon terminates it. Null keeps the base values file's 4 hours."
  type        = number
  default     = null
}

variable "floe_job_sizing" {
  description = "Resources and timeout of each domain's Floe Job, passed to the run pods as OPENLAKEFORGE_FLOE_JOB_* variables that openlakeforge_runtime/floe_profile.py reads. Null keeps its defaults: 500m and 1024 MB requested, 6144 MB limit, 3600 s."
  type = object({
    cpu_request       = string
    memory_request_mb = number
    memory_limit_mb   = number
    timeout_seconds   = number
  })
  default = null
}
