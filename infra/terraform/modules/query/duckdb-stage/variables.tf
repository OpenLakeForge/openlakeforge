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
