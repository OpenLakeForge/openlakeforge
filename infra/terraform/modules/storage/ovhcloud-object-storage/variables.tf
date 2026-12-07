variable "namespace" {
  description = "Kubernetes namespace of the platform: it holds the platform identity's Secret."
  type        = string
}

variable "job_namespace" {
  description = "Namespace the credentials Job, its ServiceAccount and the API-credentials Secret live in. The caller creates it with the Secret and does not manage it in Terraform, so Terraform never has to create a namespace kubectl already made."
  type        = string
}

variable "release_name" {
  description = "Name prefix of the objects this module creates."
  type        = string
  default     = "ovhcloud-object-storage"
}

variable "service_name" {
  description = "OVHcloud Public Cloud project ID (the `serviceName` of /cloud/project/{serviceName}): the project whose users hold the keys."
  type        = string
}

variable "region" {
  description = "OVHcloud Object Storage region, lowercase (gra, sbg, rbx, de, uk, waw, eu-west-par). It names the S3 endpoint and is the region clients sign with."
  type        = string
}

variable "deployment_name" {
  description = "Name of this deployment. Each Public Cloud user is found again by its exact description `openlakeforge:<deployment_name>:<identity>`, so a re-run never creates a second user and two deployments in one project never share one."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]*$", var.deployment_name))
    error_message = "The deployment name is a plain lowercase name: it is part of the exact description a user is looked up by."
  }
}

variable "api_credentials_secret_name" {
  description = "Secret in var.job_namespace holding `OVH_CLIENT_ID` and `OVH_CLIENT_SECRET` of an OVHcloud IAM service account (OAuth2 client credentials). The credentials Job reads it by reference, which Kubernetes allows only within the Job's own namespace; this module never holds its value and does not create the Secret."
  type        = string
}

variable "api_base_url" {
  description = "OVHcloud API root. The EU endpoint is the default; the CA and US endpoints differ."
  type        = string
  default     = "https://eu.api.ovh.com/1.0"

  validation {
    condition     = startswith(var.api_base_url, "https://")
    error_message = "api_base_url must be https: the Job sends a bearer token to it."
  }
}

variable "api_token_url" {
  description = "OAuth2 token endpoint of the service account."
  type        = string
  default     = "https://www.ovh.com/auth/oauth2/token"

  validation {
    condition     = startswith(var.api_token_url, "https://")
    error_message = "api_token_url must be https: the Job sends the service account's client secret to it."
  }
}

variable "bootstrap_job_image" {
  description = "Image of the Job that makes the buckets and the keys, pinned by digest (release/component-catalog.yaml, `k8s_bootstrap`). It needs `curl`, `jq`, `kubectl` and the AWS CLI."
  type        = string
  default     = "alpine/k8s:1.31.13@sha256:7a319b15cfc99c9aaa27ec9891d6b4ca24632b795908591c7b0ba89b03549e0a"
}

variable "bucket_names" {
  description = "Buckets the credentials Job creates when missing and never deletes. The first is the lakehouse bucket the contract names."
  type        = list(string)

  validation {
    condition     = length(var.bucket_names) > 0
    error_message = "At least one bucket: the contract names the first."
  }
}

variable "workload_namespaces" {
  description = "Extra namespaces the platform identity's Secret is materialized in, for workloads that run outside var.namespace."
  type        = list(string)
  default     = []
}

variable "credentials_secret_name" {
  description = "Secret name of the platform identity (Admin on every bucket) for downstream clients."
  type        = string
  default     = "ovhcloud-s3-creds"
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
  description = "A read-only identity for the platform API's archived-logs route: Read and List on each prefix of the ops bucket. Null when the platform API is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefixes                = list(string)
  })
  default = null

  validation {
    condition     = var.log_reader_credentials == null || alltrue([for prefix in try(var.log_reader_credentials.prefixes, []) : endswith(prefix, "/") && !startswith(prefix, "/")])
    error_message = "Each log reader prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same."
  }
}

variable "quality_reader_credentials" {
  description = "One read-only identity per stage for the platform API's quality summaries: Read and List on that stage's `activations/<stage>/run-artifacts/quality/` in the ops bucket."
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
  description = "One identity per governed stage for its quality reconciler: Read and List on that stage's quality manifests, Read, Write and List on its `activations/<stage>/quality-sync/`."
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
  description = "A write-only identity for the platform API's audit records: Write on one prefix of the ops bucket. Null when the platform API is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefix                  = string
  })
  default = null

  validation {
    condition     = var.audit_writer_credentials == null || (endswith(try(var.audit_writer_credentials.prefix, ""), "/") && !startswith(try(var.audit_writer_credentials.prefix, "/"), "/"))
    error_message = "The audit prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same."
  }
}

variable "log_collector_credentials" {
  description = "A write-only identity for the log collector: Write on each v2 archive prefix of the ops bucket. Null when the collector is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefixes                = list(string)
  })
  default = null

  validation {
    condition     = var.log_collector_credentials == null || alltrue([for prefix in try(var.log_collector_credentials.prefixes, []) : endswith(prefix, "/") && !startswith(prefix, "/")])
    error_message = "Each collector prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same."
  }
}

variable "alerts_credentials" {
  description = "The alert evaluator's identity: Read, Write and List on one prefix of the ops bucket, Read and List on each quality prefix, and Read on each policy stage's ACTIVE.json and activation records and on the frozen project revisions. Null when no alert receiver is declared."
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
      endswith(prefix, "/") && !startswith(prefix, "/")
    ])
    error_message = "Each alerts prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same."
  }
}

variable "alert_state_reader_credentials" {
  description = "A read-only identity for the platform API's alert incidents route: Read and List on the alert evaluator's state prefix of the ops bucket. Null when the platform API or the evaluator is not deployed."
  type = object({
    namespace               = string
    credentials_secret_name = string
    ops_bucket_name         = string
    prefix                  = string
  })
  default = null

  validation {
    condition     = var.alert_state_reader_credentials == null || (endswith(try(var.alert_state_reader_credentials.prefix, ""), "/") && !startswith(try(var.alert_state_reader_credentials.prefix, "/"), "/"))
    error_message = "The alert state prefix is a key prefix ending in '/', so the grant cannot reach a sibling whose name starts the same."
  }
}

variable "files_credentials" {
  description = "An identity for the platform API's files explorer: Read, Write and List on each named bucket. Null when the platform API is not deployed."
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
