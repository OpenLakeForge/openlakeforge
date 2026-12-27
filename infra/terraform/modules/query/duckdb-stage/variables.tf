variable "stage" {
  description = "Name of the stage whose DuckDB pods run in the namespace."
  type        = string
}

variable "namespace" {
  description = "Name of the stage's query namespace, olf-<stage>-query."
  type        = string
}

variable "profile_name" {
  description = "Deployment Profile name, recorded on the namespace like every other OLF namespace."
  type        = string
}

variable "pod_security_labels" {
  description = "Pod Security Admission labels of the namespace; the stage's level, empty where the cluster default applies."
  type        = map(string)
  default     = {}
}

variable "shared_namespace" {
  description = "Namespace of the Platform API: it holds the copy of the gateway key the API mounts, and runs the Job that mints it."
  type        = string
}

variable "bootstrap_job_image" {
  description = "Image with kubectl, for the Job that mints the gateway key."
  type        = string
}

variable "gateway_image" {
  description = "The query gateway image (images/query-gateway), by digest where it is published."
  type        = string
}

variable "image_pull_policy" {
  description = "Pull policy of the gateway; Never where kind loads it."
  type        = string
  default     = "IfNotPresent"
}

variable "catalog_url" {
  description = "The stage's Polaris catalog URL, which the gateway has each DuckDB pod attach."
  type        = string
}

variable "catalog_name" {
  description = "The stage's Polaris warehouse, lakehouse_<stage>."
  type        = string
}

variable "ca_configmap_name" {
  description = "ConfigMap whose ca.crt the gateway trusts for the pods' certificate, Polaris and the issuer: olf-local-ca, which olf publishes into this namespace."
  type        = string
}

variable "issuer_url" {
  description = "The issuer whose tokens the gateway accepts: the public URL the token's iss carries."
  type        = string

  validation {
    condition     = var.issuer_url != null
    error_message = "the gateway runs a person's SQL with their own token, so it needs spec.identity: query.engine duckdb needs it."
  }
}

variable "jwks_url" {
  description = "In-cluster URL of the issuer's key set, for where the public issuer URL is not reachable from a pod; null reads the issuer's discovery document."
  type        = string
  default     = null
}

variable "audiences" {
  description = "Token audiences the gateway accepts: the olf-cli client id."
  type        = list(string)
}

variable "image" {
  description = "The DuckDB query image (images/duckdb-query), by digest where it is published."
  type        = string
}

variable "cluster_issuer_name" {
  description = "ClusterIssuer that signs the pods' wildcard certificate: the local CA, whose root olf publishes as the ConfigMap olf-local-ca for the gateway to trust. An ACME issuer cannot sign cluster-internal names."
  type        = string

  validation {
    condition     = var.cluster_issuer_name != null
    error_message = "the pods' certificate needs cert-manager, which is deployed with spec.access: query.engine duckdb needs it."
  }
}

variable "allowed_directories" {
  description = "The only locations DuckDB may read or write in the pod (ALLOWED_DIRECTORIES): the stage's buckets and its Polaris catalog URL."
  type        = list(string)

  validation {
    condition     = length(var.allowed_directories) > 0
    error_message = "allowed_directories names the stage's buckets and catalog: the server refuses to start without one."
  }
}

variable "cpu_request" {
  description = "CPU request of the DuckDB container."
  type        = string
  default     = "250m"
}

variable "memory_request" {
  description = "Memory request of the DuckDB container; spec.query.size small."
  type        = string
  default     = "256Mi"
}

variable "memory_limit" {
  description = "Memory limit of the DuckDB container; the server sets DuckDB's memory_limit to 60% of it. spec.query.size small."
  type        = string
  default     = "2Gi"
}

variable "tmp_size" {
  description = "Size limit of the emptyDir at /tmp, where DuckDB spills, in Mi or Gi; the server caps the spill at 80% of it."
  type        = string
  default     = "1Gi"
}

variable "agent_sandbox" {
  description = "The agent-sandbox controller's ServiceAccount and the ClusterRoles it needs in this namespace (module agent-sandbox, output controller)."
  type = object({
    service_account = object({ name = string, namespace = string })
    cluster_roles   = list(string)
  })
}
