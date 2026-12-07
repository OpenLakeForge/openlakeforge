variable "namespace" {
  description = "Namespace that receives the platform identity's Secret."
  type        = string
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

variable "bucket_names" {
  description = "Every bucket the store manages; the platform identity is granted each of them."
  type        = list(string)

  validation {
    condition     = length(var.bucket_names) > 0
    error_message = "bucket_names names at least one bucket."
  }
}

variable "stage_credentials" {
  description = "Stage-owned S3 identities. Each identity is granted access only to its medallion buckets and its own prefix of the shared ops bucket."
  type = map(object({
    namespace               = string
    credentials_secret_name = string
    bronze_bucket_name      = string
    silver_bucket_name      = string
    gold_bucket_name        = string
    ops_bucket_name         = string
    extra_namespaces        = optional(list(string), [])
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
