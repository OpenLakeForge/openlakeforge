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

variable "credentials_secret_name" {
  description = "Secret name of the platform identity (Admin on every bucket) for downstream clients."
  type        = string
  default     = "ovhcloud-s3-creds"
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
