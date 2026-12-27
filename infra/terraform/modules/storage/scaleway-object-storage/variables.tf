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

variable "object_retention" {
  description = "Expiry of objects under key prefixes of one bucket: `days_by_prefix` maps each prefix to the days its objects are kept, as a bucket lifecycle rule, which also reaches objects already stored. Null applies none."
  type = object({
    bucket         = string
    days_by_prefix = map(number)
  })
  default = null

  # An empty prefix would be the whole bucket.
  validation {
    condition     = var.object_retention == null || alltrue([for prefix in keys(try(var.object_retention.days_by_prefix, {})) : endswith(prefix, "/") && !startswith(prefix, "/")])
    error_message = "object_retention.days_by_prefix is keyed by key prefixes ending in '/', so a rule cannot reach a sibling whose name starts the same."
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

variable "credentials_secret_name" {
  description = "Kubernetes Secret name of the platform identity's S3 key."
  type        = string
}

variable "identities" {
  description = "Every output of modules/storage/identities: the identity rows this store mints keys for, and the Secret names its `identities` output passes on."
  type = object({
    rows = list(object({
      name       = string
      workload   = string
      secret     = string
      namespaces = list(string)
      admin      = bool
      grants     = list(object({ bucket = string, prefix = string, verbs = list(string) }))
    }))
    stage_credentials = map(object({
      credentials_secret_name = string
      access_key_id_key       = string
      secret_access_key_key   = string
    }))
    log_reader_secret_name         = string
    quality_reader_secret_names    = map(string)
    quality_sync_secret_names      = map(string)
    audit_writer_secret_name       = string
    log_collector_secret_name      = string
    files_secret_name              = string
    alert_state_reader_secret_name = string
    alerts_secret_name             = string
  })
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
