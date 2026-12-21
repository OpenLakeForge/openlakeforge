variable "resource_group_name" {
  description = "Azure resource group for the AKS POC foundation. Override this for an existing sandbox resource group."
  type        = string
  default     = "rg-openlakeforge-azure-poc"
}

variable "create_resource_group" {
  description = "Whether Terraform should create and own the Azure resource group. Set false for company-provided sandbox resource groups."
  type        = bool
  default     = true
}

variable "location" {
  description = "Azure region for the AKS POC foundation. olf passes the deployment profile's spec.provider.region."
  type        = string
}

variable "cluster_name" {
  description = "AKS cluster name."
  type        = string
  default     = "aks-openlakeforge-poc"
}

variable "dns_prefix" {
  description = "Optional AKS DNS prefix. Defaults to cluster_name."
  type        = string
  default     = null
}

variable "kubernetes_version" {
  description = "Optional AKS Kubernetes version. Null uses the Azure default for the region."
  type        = string
  default     = null
}

variable "api_server_authorized_ip_ranges" {
  description = "CIDR ranges allowed to reach the AKS API server: the addresses olf and kubectl run from. Required, so the API is never open to every address by default."
  type        = list(string)

  validation {
    condition     = length(var.api_server_authorized_ip_ranges) > 0 && alltrue([for cidr in var.api_server_authorized_ip_ranges : can(cidrnetmask(cidr))])
    error_message = "api_server_authorized_ip_ranges must list at least one IPv4 CIDR, such as \"203.0.113.10/32\"."
  }
}

variable "node_count" {
  description = "Default AKS node pool size."
  type        = number
  default     = 3
}

variable "node_vm_size" {
  description = "AKS node pool VM size allowed by the target subscription and region."
  type        = string
}

variable "node_os_disk_size_gb" {
  description = "Default AKS node OS disk size in GiB."
  type        = number
  default     = 128
}

variable "acr_name_prefix" {
  description = "ACR name prefix. A random suffix is appended because ACR names are globally unique."
  type        = string
  default     = "openlakeforgepoc"
}

variable "acr_sku" {
  description = "ACR SKU for the POC registry."
  type        = string
  default     = "Basic"
}

variable "kubeconfig_path" {
  description = "Kubeconfig path populated by az aks get-credentials. Defaults to the repository-local .tmp/kubeconfigs/azure.yaml."
  type        = string
  default     = null
}

variable "tags" {
  description = "Tags for the resource group (when created), the container registry and the AKS cluster, from spec.provider.tags."
  type        = map(string)
  default     = {}
}
