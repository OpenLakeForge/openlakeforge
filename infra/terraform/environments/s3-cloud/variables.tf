variable "cloud_provider" {
  description = "Provider whose managed Kubernetes and S3-compatible object store this root deploys onto. It picks the store module and the S3 endpoint of the foundation's state."
  type        = string

  validation {
    condition     = contains(["scaleway", "ovhcloud"], var.cloud_provider)
    error_message = "cloud_provider is scaleway or ovhcloud."
  }
}

variable "foundation_state_bucket" {
  description = "Object Storage bucket holding the foundation root's remote state."
  type        = string
}

variable "foundation_state_key" {
  description = "Object key of the foundation root's state in foundation_state_bucket."
  type        = string
}

variable "foundation_state_region" {
  description = "Object Storage region of foundation_state_bucket. The keys come from the process environment (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY), never from a variable."
  type        = string
}

variable "organization_id" {
  description = "Scaleway organization UUID that owns the IAM applications the store module creates; also the Scaleway provider's default organization."
  type        = string
  default     = null

  validation {
    condition     = var.cloud_provider != "scaleway" || var.organization_id != null
    error_message = "organization_id is required when cloud_provider is scaleway."
  }
}

variable "admin_principal" {
  description = "The principal the operator's own key acts as, `user_id:<uuid>` or `application_id:<uuid>`; passed to the store module, which grants it every bucket."
  type        = string
  default     = null

  validation {
    condition     = var.cloud_provider != "scaleway" || var.admin_principal != null
    error_message = "admin_principal is required when cloud_provider is scaleway."
  }
}

variable "operator_secret_name" {
  description = "Kubernetes Secret, in operator_secret_namespace, holding the operator's own Scaleway secret key under SCW_SECRET_KEY, which the store module's Job mints the S3 keys with. olf creates it before the apply; this root only names it."
  type        = string
  default     = null

  validation {
    condition     = var.cloud_provider != "scaleway" || var.operator_secret_name != null
    error_message = "operator_secret_name is required when cloud_provider is scaleway."
  }
}

variable "operator_secret_namespace" {
  description = "Namespace of operator_secret_name, where the store module's Job runs. olf creates it with the Secret before the apply, so it is not a namespace this root creates."
  type        = string
  default     = null

  validation {
    condition     = var.cloud_provider != "scaleway" || var.operator_secret_namespace != null
    error_message = "operator_secret_namespace is required when cloud_provider is scaleway."
  }
}

variable "ovhcloud_api_credentials_secret_name" {
  description = "ovhcloud only: Kubernetes Secret in the shared namespace holding OVH_CLIENT_ID and OVH_CLIENT_SECRET of the IAM service account the store module's Job calls the OVHcloud API with. olf creates it before the apply; this root only names it."
  type        = string
  default     = "ovhcloud-api-credentials"
}

variable "profile_name" {
  description = "Deployment Profile name resolved by `olf profile resolve`. Identifies this deployment across its stages."
  type        = string
  default     = "openlakeforge"
}

variable "shared_namespace" {
  description = "Kubernetes namespace owning the shared platform services: PostgreSQL, Polaris, Trino, and OpenMetadata."
  type        = string
  default     = "olf-system"
}

variable "bucket_names" {
  description = "Object-store bucket names per enabled stage and layer, derived once by the resolver as <metadata.name>-<stage>-<layer> (ADR 0004). Roots take them as given and never rebuild a name."
  type        = map(object({ bronze = string, silver = string, gold = string }))
  default     = {}
}

variable "ops_bucket_name" {
  description = "Object-store bucket used for operational artifacts: manifests, logs, reports, and run artifacts. `olf` passes <metadata.name>-ops."
  type        = string
  default     = "openlakeforge-ops"
}

variable "observability" {
  description = "Deployment Profile spec.observability as resolved by olf (#332). The root only reports it in the provider contract; no adapter consumes it yet. The default is what a Slim profile resolves to."
  type = object({
    archive_retention_days = optional(number, 30)
    search_enabled         = optional(bool, false)
    metrics_enabled        = optional(bool, false)
    metrics_retention_days = optional(number, 7)
    grafana_enabled        = optional(bool, false)
    alert_receivers = optional(list(object({
      name   = string
      type   = string
      stages = optional(list(string), [])
    })), [])
  })
  default = {}
}

variable "stages" {
  description = "Resolved deployment topology: one entry per stage the resolver knows about, with its enabled flag and capabilities. Disabled stages stay in the map so the root can report what an apply would remove."
  type = map(object({
    enabled    = bool
    analytics  = bool
    governance = bool
  }))
  default = {
    dev = {
      enabled    = true
      analytics  = true
      governance = true
    }
  }
}

variable "kubeconfig_path" {
  description = "Optional kubeconfig path. Null uses ~/.kube/config, where `scw k8s kubeconfig install` writes the foundation's context."
  type        = string
  default     = null
}

variable "helm_repository_cache_path" {
  description = "Optional Helm provider repository cache directory. An installed distribution's payload is read-only, so olf passes a writable path under OLF_HOME."
  type        = string
  default     = null
}

variable "helm_repository_config_path" {
  description = "Optional Helm provider repository config file. An installed distribution's payload is read-only, so olf passes a writable path under OLF_HOME."
  type        = string
  default     = null
}

variable "project_code_image_repository" {
  description = "Project-code image repository used by the Dagster code server and run pods."
  type        = string
  default     = "ghcr.io/openlakeforge/openlakeforge/project-code"
}

variable "project_code_image_tag" {
  description = "Project-code image tag used by the Dagster code server and run pods."
  type        = string
}

variable "project_code_image_pull_policy" {
  description = "Project-code image pull policy used by the Dagster code server and run pods."
  type        = string
  default     = "Always"
}

variable "project_code_image_revision" {
  description = "Project-code image revision used to force Dagster pod rollouts when the tag is reused."
  type        = string
  default     = "manual"
}

variable "trino_chart_package_path" {
  description = "Optional local trino Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "dagster_chart_package_path" {
  description = "Optional local dagster Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "polaris_chart_package_path" {
  description = "Optional local polaris Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "openmetadata_chart_package_path" {
  description = "Optional local openmetadata Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "superset_chart_package_path" {
  description = "Optional local superset Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}

variable "openmetadata_deps_chart_package_path" {
  description = "Optional local openmetadata-dependencies Helm chart package olf verifies and caches before the apply; null installs the upstream chart."
  type        = string
  default     = null
}
