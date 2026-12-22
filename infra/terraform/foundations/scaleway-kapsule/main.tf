terraform {
  required_version = ">= 1.11.0"

  required_providers {
    scaleway = {
      source  = "scaleway/scaleway"
      version = "~> 2.94"
    }
  }
}

# Credentials come from the SCW_ACCESS_KEY and SCW_SECRET_KEY environment
# variables; none is a variable or an output of this root.
provider "scaleway" {
  region     = var.region
  project_id = var.project_id
}

# Only "latest" is resolved here: the data source takes "latest" or a full x.y.z,
# and a minor goes to the cluster, which resolves it itself.
data "scaleway_k8s_version" "this" {
  count = var.kubernetes_version == "latest" ? 1 : 0
  name  = var.kubernetes_version
}

resource "scaleway_vpc_private_network" "this" {
  name = var.private_network_name
  tags = var.tags
}

# Cilium is the CNI Scaleway documents for new clusters, and it enforces
# NetworkPolicies. The private network is fixed at creation, so it is set here.
resource "scaleway_k8s_cluster" "this" {
  name                        = var.cluster_name
  version                     = var.kubernetes_version == "latest" ? data.scaleway_k8s_version.this[0].name : var.kubernetes_version
  cni                         = "cilium"
  private_network_id          = scaleway_vpc_private_network.this.id
  delete_additional_resources = true
  tags                        = var.tags

  # Kapsule takes a minor version only with auto upgrade, which then applies its patch releases.
  dynamic "auto_upgrade" {
    for_each = var.kubernetes_version == "latest" ? [] : [1]
    content {
      enable                        = true
      maintenance_window_day        = "any"
      maintenance_window_start_hour = 3
    }
  }
}

# Creating the ACL replaces the cluster's default rule that allows every
# address, so the list must include the address olf deploys from. Deleting the
# ACL restores the default rule.
resource "scaleway_k8s_acl" "this" {
  count      = length(var.api_access_cidrs) > 0 ? 1 : 0
  cluster_id = scaleway_k8s_cluster.this.id

  dynamic "acl_rules" {
    for_each = var.api_access_cidrs
    content {
      ip = acl_rules.value
    }
  }
}

resource "scaleway_k8s_pool" "this" {
  cluster_id = scaleway_k8s_cluster.this.id
  name       = "default"
  zone       = coalesce(var.zone, "${var.region}-1")
  node_type  = var.node_type
  size       = var.node_count
  tags       = var.tags

  # null keeps Kapsule's default. Changing it replaces the pool (ForceNew).
  root_volume_size_in_gb = var.root_volume_size_gb
}
