variable "aws_region" {
  description = "AWS region for the EKS POC foundation."
  type        = string
  default     = "eu-west-1"
}

variable "cluster_name" {
  description = "EKS cluster name. olf always passes it, from AWS_CLUSTER_NAME, the name the existing state records, or eks-openlakeforge."
  type        = string
  default     = "eks-openlakeforge-poc"
}

variable "kubeconfig_path" {
  description = "Kubeconfig path populated by aws eks update-kubeconfig. Defaults to the repository-local .tmp/kubeconfigs/aws.yaml."
  type        = string
  default     = null
}

variable "default_tags" {
  description = "Tags applied to every taggable resource via the provider default_tags block. olf passes the profile's spec.provider.tags. Casing is significant."
  type        = map(string)
  default     = {}
}

variable "kubernetes_version" {
  description = "Optional EKS Kubernetes version. Null uses the AWS default supported by EKS."
  type        = string
  default     = null
}

variable "vpc_cidr" {
  description = "CIDR block for the POC VPC."
  type        = string
  default     = "10.42.0.0/16"
}

variable "public_access_cidrs" {
  description = "CIDR blocks allowed to reach the public EKS API endpoint: the addresses olf and kubectl run from. Required, so the API is never open to every address by default; nodes reach it through the private endpoint."
  type        = list(string)

  # An empty list is not "no access": the provider treats it as unset and EKS
  # then opens the endpoint to 0.0.0.0/0.
  validation {
    condition     = length(var.public_access_cidrs) > 0 && alltrue([for cidr in var.public_access_cidrs : can(cidrnetmask(cidr))])
    error_message = "public_access_cidrs must list at least one IPv4 CIDR, such as \"203.0.113.10/32\"."
  }
}

variable "node_desired_size" {
  description = "Desired EKS managed node group size."
  type        = number
  default     = 3
}

variable "node_min_size" {
  description = "Minimum EKS managed node group size."
  type        = number
  default     = 1
}

variable "node_max_size" {
  description = "Maximum EKS managed node group size."
  type        = number
  default     = 4
}

variable "node_disk_size_gb" {
  description = "Root disk of each node in GiB, or null for the EKS default (20). Changing it replaces the node group; olf sets it from spec.cluster.nodes.disk_gb."
  type        = number
  default     = null
}

variable "node_instance_types" {
  description = "EC2 instance types for the default EKS node group."
  type        = list(string)
  default     = ["m7i.large"]
}

variable "project_code_ecr_repository_name" {
  description = "ECR repository name for the project-code runtime image."
  type        = string
  default     = "openlakeforge/project-code"
}

