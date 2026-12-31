variable "region" {
  description = "Scaleway region for the Kapsule foundation."
  type        = string
  default     = "fr-par"
}

variable "zone" {
  description = "Zone of the node pool. Null uses the region's first zone (for example nl-ams-1), not the provider's fr-par-1 default."
  type        = string
  default     = null
}

variable "project_id" {
  description = "Scaleway project ID. Null uses the provider's default project (SCW_DEFAULT_PROJECT_ID or the active profile)."
  type        = string
  default     = null
}

variable "cluster_name" {
  description = "Kapsule cluster name."
  type        = string
  default     = "k8s-openlakeforge-poc"
}

variable "private_network_name" {
  description = "Name of the VPC private network the cluster is attached to."
  type        = string
  default     = "pn-openlakeforge-poc"
}

variable "kubernetes_version" {
  description = "Kapsule Kubernetes version. \"latest\" resolves to the newest version Scaleway offers; a minor such as \"1.32\" enables auto upgrade, so Kapsule applies its patch releases."
  type        = string
  default     = "latest"
}

variable "node_type" {
  description = "Kapsule node type allowed in the target project and zone, such as \"PRO2-S\"."
  type        = string
}

variable "node_count" {
  description = "Node pool size; olf sets it from spec.cluster.nodes.count or release/node-sizes.yaml."
  type        = number
}

variable "root_volume_size_gb" {
  description = "Root disk of each node in GB (at least 20), or null for Kapsule's default. Changing it replaces the node pool; olf sets it from spec.cluster.nodes.disk_gb."
  type        = number
  default     = null

  validation {
    condition     = var.root_volume_size_gb == null || var.root_volume_size_gb >= 20
    error_message = "root_volume_size_gb must be at least 20."
  }
}

variable "tags" {
  description = "Tags for the private network, the cluster and the pool, each written key=value, from spec.provider.tags."
  type        = list(string)
  default     = []
}

variable "api_access_cidrs" {
  description = "IPv4 CIDR blocks allowed to reach the Kubernetes API, such as the address olf deploys from. Empty creates no ACL, so Kapsule keeps its default rule that allows every address."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.api_access_cidrs : can(cidrnetmask(cidr)) && cidr != "0.0.0.0/0"])
    error_message = "api_access_cidrs must list IPv4 CIDRs other than 0.0.0.0/0, such as \"203.0.113.10/32\"."
  }
}
