variable "namespace" {
  description = "Kubernetes namespace where OpenMetadata is deployed."
  type        = string
}

variable "release_name" {
  description = "Helm release name."
  type        = string
  default     = "openmetadata"
}

variable "chart_repository" {
  description = "OpenMetadata Helm chart repository."
  type        = string
  default     = "https://helm.open-metadata.org"
}

variable "chart_version" {
  description = "OpenMetadata Helm chart version; with chart_package_path, the version of that archive."
  type        = string
  nullable    = false
  default     = "2.1.2"
}

variable "chart_package_path" {
  description = "Optional local OpenMetadata Helm chart package path. When set, Terraform installs this package instead of downloading from chart_repository."
  type        = string
  default     = null
}

variable "base_values_file" {
  description = "Path to the non-secret base Helm values file for the openmetadata chart."
  type        = string
}

variable "deps_values_file" {
  description = "Path to the Helm values file for the openmetadata-dependencies chart (OpenSearch only; MySQL and Airflow disabled)."
  type        = string
}

variable "deps_chart_version" {
  description = "openmetadata-dependencies Helm chart version. Should match chart_version."
  type        = string
  default     = "2.1.2"
}

variable "deps_chart_package_path" {
  description = "Optional local openmetadata-dependencies Helm chart package path. When set, Terraform installs this package instead of downloading from chart_repository."
  type        = string
  default     = null
}

variable "postgresql_contract" {
  description = "Metadata PostgreSQL contract consumed by OpenMetadata."
  type = object({
    host                                 = string
    port                                 = number
    openmetadata_db_name                 = string
    openmetadata_db_user                 = string
    openmetadata_credentials_secret_name = string
    provider                             = optional(string)
    implementation                       = optional(string)
    auth_mode                            = optional(string)
    ssl_mode                             = optional(string)
    endpoint                             = optional(string)
  })
}

variable "postgresql_ssl_mode" {
  description = "PostgreSQL sslmode used by OpenMetadata metadata connections."
  type        = string
  default     = "disable"
}

variable "bootstrap_job_image" {
  description = "Image used by the OpenMetadata fernet-key Kubernetes Job."
  type        = string
  default     = "alpine/k8s:1.31.13@sha256:7a319b15cfc99c9aaa27ec9891d6b4ca24632b795908591c7b0ba89b03549e0a"
}

variable "om_http_port" {
  description = "OpenMetadata HTTP service port."
  type        = number
  default     = 8585
}

variable "ingestion_bot_secret_name" {
  description = "Kubernetes Secret containing the ingestion-bot JWT, written by `olf infra openmetadata bootstrap` after the apply."
  type        = string
  default     = "openmetadata-ingestion-bot"
}

variable "ingestion_bot_jwt_key" {
  description = "Key within the ingestion-bot secret that holds the JWT token."
  type        = string
  default     = "OPENMETADATA_INGESTION_BOT_JWT"
}

variable "storage_contract" {
  description = "S3-compatible storage contract consumed by OpenMetadata."
  type = object({
    virtual_host_endpoint   = optional(string)
    region                  = string
    bucket_name             = string
    credentials_secret_name = optional(string)
    access_key_id_key       = optional(string)
    secret_access_key_key   = optional(string)
    endpoint                = optional(string)
    path_style_access       = optional(bool)
    provider                = optional(string)
    implementation          = optional(string)
    auth_mode               = optional(string)
    ssl_mode                = optional(string)
    ingress_mode            = optional(string)
  })
}

variable "service_account_annotations" {
  description = "Optional annotations for OpenMetadata-related service accounts, used by AWS workload identity integrations."
  type        = map(string)
  default     = {}
}

variable "oidc" {
  description = "identity.oidc fields for OpenMetadata (ADR 0014): the issuer, the scope to request, the openmetadata client id, the client Secret reference (in this module's namespace, created in cluster, never in state, #181), OpenMetadata's public base URL, the ConfigMap with the CA that signs the issuer certificate (for the login's code exchange, which follows the discovery document's public URLs) and internal_url, the issuer's in-cluster base URL for its signing keys. Null keeps OpenMetadata's basic login."
  type = object({
    issuer_url        = string
    scope             = string
    client_id         = string
    secret_ref        = object({ name = string, key = string })
    base_url          = string
    ca_configmap_name = optional(string) # null when the issuer's certificate chains to a public root (Let's Encrypt)
    internal_url      = optional(string)
    # The client the bearer tokens of the perimeter's API routes are issued to (olf-cli): OpenMetadata 2.x refuses
    # a provider token whose audience names none of its configured clients. Null accepts only its own.
    api_audience = optional(string)
  })
  default = null
}
