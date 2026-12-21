variable "deployment_name" {
  description = "Prefix of every IAM application's name. IAM applications live in the Scaleway organization, so two deployments in one organization need different names."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,30}$", var.deployment_name))
    error_message = "deployment_name is a lowercase name of up to 31 characters: letters, digits and hyphens."
  }
}

variable "project_id" {
  description = "Scaleway project that holds the buckets and that each minted API key defaults to. Use one that holds only this deployment: every application's Object Storage IAM grant covers every bucket of the project that has no bucket policy."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", var.project_id))
    error_message = "project_id is a Scaleway project UUID."
  }
}

variable "organization_id" {
  description = "Scaleway organization of the IAM applications. The IAM API lists an application's keys only when given it."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", var.organization_id))
    error_message = "organization_id is a Scaleway organization UUID."
  }
}

variable "region" {
  description = "Scaleway region of the buckets, such as fr-par. Also names the S3 endpoint."
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}-[a-z]{3}$", var.region))
    error_message = "region is a Scaleway region such as fr-par."
  }
}

variable "bucket_names" {
  description = "Every bucket to create: each stage's layer buckets and the ops bucket."
  type        = list(string)

  validation {
    condition     = length(var.bucket_names) > 0
    error_message = "bucket_names names at least one bucket."
  }
}

variable "force_destroy" {
  description = "Delete a bucket's objects when Terraform destroys the bucket. False keeps teardown from deleting data: destroying a non-empty bucket fails instead."
  type        = bool
  default     = false
}

variable "admin_principal" {
  description = "The principal the operator's own key acts as, `user_id:<uuid>` or `application_id:<uuid>`. Every bucket policy grants it full access, because a Scaleway bucket policy denies every principal it does not list, the key Terraform runs with included."
  type        = string

  validation {
    condition     = can(regex("^(user_id|application_id):[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", var.admin_principal))
    error_message = "admin_principal is `user_id:<uuid>` or `application_id:<uuid>`."
  }
}

variable "operator_secret_name" {
  description = "Secret holding the operator's Scaleway secret key, which the Job calls the IAM API with. It needs rights to create and delete API keys. A reference only: the key never becomes a Terraform value."
  type        = string
}

variable "operator_secret_key_key" {
  description = "Key of operator_secret_name that holds the secret key."
  type        = string
  default     = "SCW_SECRET_KEY"
}

variable "operator_secret_namespace" {
  description = "Namespace of operator_secret_name, where the Job runs because a pod reads only Secrets of its own namespace. Defaults to namespace."
  type        = string
  default     = null
}

variable "namespace" {
  description = "Namespace that receives the platform identity's Secret."
  type        = string
}

variable "release_name" {
  description = "Prefix of the Job, ServiceAccount and Roles."
  type        = string
  default     = "scaleway-object-storage"
}

variable "workload_namespaces" {
  description = "Extra namespaces the platform identity's Secret is materialized in, for workloads that run outside namespace."
  type        = list(string)
  default     = []
}

variable "credentials_secret_name" {
  description = "Kubernetes Secret name of the platform identity's S3 key."
  type        = string
}

variable "stage_credentials" {
  description = "Stage-owned S3 identities. Each identity is granted access only to its medallion buckets and its own prefix of the shared ops bucket."
  type = map(object({
    namespace = string
    # Namespaces that also receive the stage's Secret, for a shared engine that reads with each stage's own key.
    extra_namespaces        = optional(list(string), [])
    credentials_secret_name = string
    bronze_bucket_name      = string
    silver_bucket_name      = string
    gold_bucket_name        = string
    ops_bucket_name         = string
  }))
  default = {}

  validation {
    condition     = alltrue([for stage in keys(var.stage_credentials) : can(regex("^[a-z0-9][a-z0-9-]*$", stage))])
    error_message = "A stage name is a plain lowercase name, so the grant's prefix cannot widen past its own stage."
  }
}

variable "log_reader_credentials" {
  description = "A read-only identity for the platform API's archived-logs route (ADR 0021): Read and List on each prefix of the ops bucket. Null when the platform API is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefixes                = list(string)
  })
  default = null

  validation {
    condition     = var.log_reader_credentials == null || alltrue([for prefix in try(var.log_reader_credentials.prefixes, []) : endswith(prefix, "/") && !startswith(prefix, "/") && !can(regex("[*?]", prefix))])
    error_message = "Each log reader prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same, and holds no `*` or `?`."
  }
}

variable "quality_reader_credentials" {
  description = "One read-only identity per stage for the platform API's quality summaries: Read and List on that stage's `activations/<stage>/run-artifacts/quality/` in the ops bucket. Empty when the platform API is not deployed."
  type = map(object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
  }))
  default = {}

  validation {
    condition     = alltrue([for stage in keys(var.quality_reader_credentials) : can(regex("^[a-z0-9][a-z0-9-]*$", stage))])
    error_message = "A stage name is a plain lowercase name, so the grant's prefix cannot widen past its own stage."
  }
}

variable "quality_sync_credentials" {
  description = "One identity per governed stage for its quality reconciler (ADR 0007): Read and List on that stage's `activations/<stage>/run-artifacts/quality/`, Read, Write and List on its `activations/<stage>/quality-sync/`. Empty when no stage has governance."
  type = map(object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
  }))
  default = {}

  validation {
    condition     = alltrue([for stage in keys(var.quality_sync_credentials) : can(regex("^[a-z0-9][a-z0-9-]*$", stage))])
    error_message = "A stage name is a plain lowercase name, so the grant's prefix cannot widen past its own stage."
  }
}

variable "audit_writer_credentials" {
  description = "A write-only identity for the platform API's audit records (ADR 0021, decision 3): Write on one prefix of the ops bucket. Null when the platform API is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefix                  = string
  })
  default = null

  validation {
    condition     = var.audit_writer_credentials == null || (endswith(try(var.audit_writer_credentials.prefix, ""), "/") && !startswith(try(var.audit_writer_credentials.prefix, "/"), "/") && !can(regex("[*?]", try(var.audit_writer_credentials.prefix, ""))))
    error_message = "The audit prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same, and holds no `*` or `?`."
  }
}

variable "log_collector_credentials" {
  description = "A write-only identity for the log collector (ADR 0022, decision 3): Write on each v2 archive prefix of the ops bucket, no Read, no List. Null when the collector is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefixes                = list(string)
  })
  default = null

  validation {
    condition     = var.log_collector_credentials == null || alltrue([for prefix in try(var.log_collector_credentials.prefixes, []) : endswith(prefix, "/") && !startswith(prefix, "/") && !can(regex("[*?]", prefix))])
    error_message = "Each collector prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same, and holds no `*` or `?`."
  }
}

variable "alerts_credentials" {
  description = "The alert evaluator's identity (ADR 0023, decision 3): Read, Write and List on one prefix of the ops bucket, Read and List on each quality prefix, and Read on each policy stage's ACTIVE.json and activation records and on the frozen project revisions. Null when no alert receiver is declared."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefix                  = string
    quality_prefixes        = list(string)
    policy_stages           = list(string)
  })
  default = null

  validation {
    condition = var.alerts_credentials == null || alltrue([
      for prefix in concat([try(var.alerts_credentials.prefix, "")], try(var.alerts_credentials.quality_prefixes, [])) :
      endswith(prefix, "/") && !startswith(prefix, "/") && !can(regex("[*?]", prefix))
    ])
    error_message = "Each alerts prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same, and holds no `*` or `?`."
  }

  validation {
    condition     = var.alerts_credentials == null || alltrue([for stage in try(var.alerts_credentials.policy_stages, []) : can(regex("^[a-z0-9][a-z0-9-]*$", stage))])
    error_message = "A stage name is a plain lowercase name, so the grant's prefix cannot widen past its own stage."
  }
}

variable "alert_state_reader_credentials" {
  description = "A read-only identity for the platform API's alert incidents route (#1258): Read and List on the alert evaluator's state prefix of the ops bucket. Null when the platform API or the evaluator is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefix                  = string
  })
  default = null

  validation {
    condition     = var.alert_state_reader_credentials == null || (endswith(try(var.alert_state_reader_credentials.prefix, ""), "/") && !startswith(try(var.alert_state_reader_credentials.prefix, "/"), "/") && !can(regex("[*?]", try(var.alert_state_reader_credentials.prefix, ""))))
    error_message = "The alert state prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same, and holds no `*` or `?`."
  }
}

variable "files_credentials" {
  description = "An identity for the platform API's files explorer (ADR 0021): Read, Write and List on each named bucket. Null when the platform API is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    bucket_names            = list(string)
  })
  default = null

  validation {
    condition     = var.files_credentials == null || length(try(var.files_credentials.bucket_names, [])) > 0
    error_message = "The files identity names at least one bucket; an identity with no grant would authenticate and be allowed nothing."
  }
}

variable "bootstrap_job_image" {
  description = "Image of the Job that mints the API keys, pinned by digest (release/component-catalog.yaml, k8s_bootstrap). It needs curl, jq and kubectl."
  type        = string
  default     = "alpine/k8s:1.31.13@sha256:7a319b15cfc99c9aaa27ec9891d6b4ca24632b795908591c7b0ba89b03549e0a"
}

variable "tags" {
  description = "Tags for the buckets (a map) and the IAM applications (written key=value). Empty leaves both untagged."
  type        = map(string)
  default     = {}
}
