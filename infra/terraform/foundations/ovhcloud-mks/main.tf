terraform {
  required_version = ">= 1.11.0"

  required_providers {
    ovh = {
      source  = "ovh/ovh"
      version = "~> 2.26"
    }
  }
}

# Credentials come from the environment (OVH_APPLICATION_KEY,
# OVH_APPLICATION_SECRET and OVH_CONSUMER_KEY, or OVH_CLIENT_ID and
# OVH_CLIENT_SECRET); none is a variable or an output of this root.
provider "ovh" {
  endpoint = var.ovh_endpoint
}

# The free plan bills no control plane, and its CNI (Canal today, Calico for
# policy) enforces NetworkPolicies. The standard plan (Cilium, 99.99% SLA)
# costs 0.09 EUR an hour, about 65 EUR a month, and needs a vRack private
# network plus a gateway, so it is not the default for a time-boxed beta.
resource "ovh_cloud_project_kube" "this" {
  service_name = var.service_name
  name         = var.cluster_name
  region       = var.region
  version      = var.kubernetes_version
  plan         = "free"
}

# Once created, only these addresses reach the Kubernetes API, so the list must
# include the address olf deploys from.
resource "ovh_cloud_project_kube_iprestrictions" "this" {
  count        = length(var.api_access_cidrs) > 0 ? 1 : 0
  service_name = ovh_cloud_project_kube.this.service_name
  kube_id      = ovh_cloud_project_kube.this.id
  ips          = var.api_access_cidrs
}

# Hourly billing: a monthly-billed node is charged for the whole month even
# when the cluster is destroyed after one session.
resource "ovh_cloud_project_kube_nodepool" "this" {
  service_name   = ovh_cloud_project_kube.this.service_name
  kube_id        = ovh_cloud_project_kube.this.id
  name           = "default"
  flavor_name    = var.flavor_name
  desired_nodes  = var.node_count
  min_nodes      = var.node_count
  max_nodes      = var.node_count
  monthly_billed = false
}
