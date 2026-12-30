variable "namespace" {
  description = "Kubernetes namespace where SeaweedFS is deployed."
  type        = string
}

variable "release_name" {
  description = "Helm release name."
  type        = string
  default     = "seaweedfs"
}

variable "chart_repository" {
  description = "SeaweedFS Helm chart repository."
  type        = string
  default     = "https://seaweedfs.github.io/seaweedfs/helm"
}

variable "chart_version" {
  description = "SeaweedFS Helm chart version."
  type        = string
  default     = "4.59.0"
}

variable "chart_package_path" {
  description = "Optional local SeaweedFS Helm chart package path. When set, Terraform installs this package instead of downloading from chart_repository."
  type        = string
  default     = null
}

variable "base_values_file" {
  description = "Path to the non-secret base Helm values file."
  type        = string
}

variable "storage_size" {
  description = "Row of storage_sizes_file that sizes the master, filer and volume server PVCs (spec.storage.size)."
  type        = string
  default     = "small"
}

variable "pod_security_restricted" {
  description = "Run master, volume, filer and the S3 gateway as uid 1000 for Pod Security restricted (on-prem). Off keeps the image's root user, which data written before 0.8 needs: kind's local-path volumes ignore fsGroup."
  type        = bool
  default     = false
}

variable "storage_class_name" {
  description = "StorageClass of the master, filer and volume server PVCs; null uses the cluster default."
  type        = string
  default     = null
}

variable "storage_sizes_file" {
  description = "Path to release/storage-sizes.yaml."
  type        = string
}

variable "image_tag" {
  description = "SeaweedFS image tag used by the chart and bucket jobs."
  type        = string
  default     = "4.59@sha256:99e4fa17c0e5e449e75faa67957a6216b4c342f9c5ab868474c25d5f028c3aef"
}

variable "bucket_names" {
  description = "S3 buckets to create in SeaweedFS."
  type        = list(string)
}

variable "region" {
  description = "S3 region advertised to clients."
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

variable "object_retention" {
  description = "Expiry of objects under key prefixes of one bucket: `days_by_prefix` maps each prefix to the days its objects are kept. Applied as a SeaweedFS filer path TTL (`fs.configure -ttl`), because an S3 lifecycle rule by default creates no TTL and SeaweedFS's admin and worker, which are not deployed, are what apply it (ADR 0022, decision 6). It acts on objects written after it is set, so it never shortens the life of what already exists. Above 255 days the TTL is whole weeks, months (30 days) or years (365 days), rounded up when the days do not divide. Null applies none."
  type = object({
    bucket         = string
    days_by_prefix = map(number)
  })
  default = null

  validation {
    condition     = var.object_retention == null || alltrue([for days in values(try(var.object_retention.days_by_prefix, {})) : days >= 1 && floor(days) == days])
    error_message = "Each of object_retention.days_by_prefix is a whole number of days, at least 1."
  }

  validation {
    condition     = var.object_retention == null || alltrue([for days in values(try(var.object_retention.days_by_prefix, {})) : days <= 3650])
    error_message = "Each of object_retention.days_by_prefix is at most 3650, the deployment profile's limit for retention_days."
  }

  validation {
    condition     = var.object_retention == null || (length(try(var.object_retention.days_by_prefix, {})) > 0 && alltrue([for prefix in keys(try(var.object_retention.days_by_prefix, {})) : endswith(prefix, "/") && !startswith(prefix, "/")]))
    error_message = "object_retention.days_by_prefix is keyed by a non-empty set of key prefixes ending in '/', so a rule cannot reach a sibling whose name starts the same."
  }
}

variable "s3_port" {
  description = "SeaweedFS S3 service port."
  type        = number
  default     = 8333
}

variable "bootstrap_job_image" {
  description = "Image of the Job that creates the S3 key Secrets when missing, pinned by digest (release/component-catalog.yaml)."
  type        = string
  default     = "alpine/k8s:1.31.13@sha256:7a319b15cfc99c9aaa27ec9891d6b4ca24632b795908591c7b0ba89b03549e0a"
}
