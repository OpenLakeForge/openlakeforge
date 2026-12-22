locals {
  # OVHcloud names the context inside the kubeconfig it issues; read it from
  # there rather than repeat a naming rule the API may change. A context name
  # is not a credential, so it leaves the sensitive value.
  kube_context = nonsensitive(yamldecode(ovh_cloud_project_kube.this.kubeconfig)["current-context"])
}

output "cluster_name" {
  description = "Managed Kubernetes cluster name."
  value       = ovh_cloud_project_kube.this.name
}

output "kube_context" {
  description = "Context name inside the kubeconfig output."
  value       = local.kube_context
}

# OVHcloud has no CLI step that writes a kubeconfig, unlike az, aws or scw, so
# olf reads this output once and writes it to its kubeconfig path. The value is
# already in this root's state as an attribute of the cluster resource.
output "kubeconfig" {
  description = "Admin kubeconfig of the cluster."
  value       = ovh_cloud_project_kube.this.kubeconfig
  sensitive   = true
}

output "foundation_contract" {
  description = "Provider-neutral OVHcloud Managed Kubernetes foundation contract. Holds no credential."
  value = {
    provider       = "ovhcloud"
    implementation = "mks"
    adapter        = "foundation.mks"
    cluster_name   = ovh_cloud_project_kube.this.name
    kube_context   = local.kube_context
    region         = ovh_cloud_project_kube.this.region
    project_id     = ovh_cloud_project_kube.this.service_name
    cluster_type   = "mks"
    plan           = ovh_cloud_project_kube.this.plan
  }
}

output "kubernetes_version" {
  description = "Kubernetes minor version the cluster runs, such as \"1.32\". olf reads it to refuse a downgrade."
  value       = try(regex("^[0-9]+\\.[0-9]+", ovh_cloud_project_kube.this.version), ovh_cloud_project_kube.this.version)
}
