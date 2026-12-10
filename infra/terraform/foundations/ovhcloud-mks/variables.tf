variable "ovh_endpoint" {
  description = "OVHcloud API endpoint: ovh-eu, ovh-ca or ovh-us. Must match the account that owns the project."
  type        = string
  default     = "ovh-eu"
}

variable "service_name" {
  description = "Public Cloud project ID (32 hexadecimal characters, shown in the Control Panel)."
  type        = string
}

variable "region" {
  description = "Managed Kubernetes region, such as \"GRA11\" or \"SBG5\": the compute region code, not the Object Storage one (gra, sbg)."
  type        = string
  default     = "GRA11"
}

variable "cluster_name" {
  description = "Managed Kubernetes cluster name."
  type        = string
  default     = "openlakeforge-poc"
}

variable "kubernetes_version" {
  description = "Kubernetes minor version, such as \"1.32\". Null uses the newest version OVHcloud offers."
  type        = string
  default     = null
}

variable "flavor_name" {
  description = "Public Cloud instance flavor of every node, such as \"b3-8\"."
  type        = string
}

variable "node_count" {
  description = "Node pool size. The pool does not autoscale, so this is also the bill."
  type        = number
  default     = 3

  validation {
    condition     = var.node_count >= 1
    error_message = "node_count must be at least 1."
  }
}
