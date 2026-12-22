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

variable "gateway_service_account" {
  description = "Name of the query gateway's ServiceAccount, the one subject allowed to manage SandboxClaims in the namespace."
  type        = string
}

variable "gateway_namespace" {
  description = "Namespace of the query gateway's ServiceAccount."
  type        = string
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
  description = "Size limit of the emptyDir at /tmp, where DuckDB spills."
  type        = string
  default     = "1Gi"
}
