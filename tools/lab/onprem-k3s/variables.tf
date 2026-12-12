variable "service_name" {
  description = "Public Cloud project id (the value of OVH_CLOUD_PROJECT_SERVICE)."
  type        = string
}

variable "ovh_endpoint" {
  description = "OVHcloud API endpoint."
  type        = string
  default     = "ovh-eu"
}

variable "region" {
  description = "Public Cloud region for the VMs and the private network."
  type        = string
  default     = "GRA11"
}

variable "storage_region" {
  description = "Object Storage region of the buckets (S3 endpoint https://s3.<lowercase region>.io.cloud.ovh.net)."
  type        = string
  default     = "GRA"
}

variable "name_prefix" {
  description = "Prefix of every resource name, so the leftover check can find them."
  type        = string
  default     = "olf-lab"
}

variable "ssh_public_key" {
  description = "Public key installed on every VM, for example the contents of ~/.ssh/id_ed25519.pub."
  type        = string
}

variable "ssh_allowed_cidr" {
  description = "Source range allowed to reach SSH on the operator VM, for example 203.0.113.7/32. Required: there is no open default."
  type        = string

  validation {
    condition     = can(cidrhost(var.ssh_allowed_cidr, 0)) && !contains(["0.0.0.0/0", "::/0"], var.ssh_allowed_cidr)
    error_message = "ssh_allowed_cidr must be a CIDR range other than 0.0.0.0/0 or ::/0."
  }
}

variable "distribution" {
  description = "Kubernetes distribution installed by cloud-init: k3s or rke2."
  type        = string
  default     = "k3s"

  validation {
    condition     = contains(["k3s", "rke2"], var.distribution)
    error_message = "distribution must be k3s or rke2."
  }
}

variable "k3s_version" {
  description = "K3s release, the version the k3d lab runs."
  type        = string
  default     = "v1.36.7+k3s1"
}

variable "rke2_version" {
  description = "RKE2 release, the same Kubernetes minor as k3s_version."
  type        = string
  default     = "v1.36.7+rke2r1"
}

variable "longhorn_chart_version" {
  description = "Longhorn Helm chart version, installed by the distribution's HelmChart controller."
  type        = string
  default     = "1.13.0"
}

variable "node_flavor" {
  description = "Flavor name of the three cluster nodes."
  type        = string
  default     = "b3-16"
}

variable "operator_flavor" {
  description = "Flavor name of the operator VM."
  type        = string
  default     = "d2-2"
}

variable "image_name" {
  description = "Exact name of the OS image of every VM."
  type        = string
  default     = "Ubuntu 24.04"
}

variable "network_cidr" {
  description = "CIDR of the private subnet. The nodes take .11 to .13 and the operator .5."
  type        = string
  default     = "10.42.0.0/24"
}
