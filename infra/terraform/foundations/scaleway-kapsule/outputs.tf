output "cluster_name" {
  description = "Kapsule cluster name."
  value       = scaleway_k8s_cluster.this.name
}

output "kube_context" {
  description = "Expected kubeconfig context after scw k8s kubeconfig install."
  value       = "admin@${scaleway_k8s_cluster.this.name}"
}

output "foundation_contract" {
  description = "Provider-neutral Scaleway Kapsule foundation contract. Holds no credential."
  value = {
    provider           = "scaleway"
    implementation     = "kapsule"
    adapter            = "foundation.kapsule"
    cluster_name       = scaleway_k8s_cluster.this.name
    kube_context       = "admin@${scaleway_k8s_cluster.this.name}"
    region             = scaleway_k8s_cluster.this.region
    project_id         = scaleway_k8s_cluster.this.project_id
    cluster_type       = "kapsule"
    private_network_id = scaleway_vpc_private_network.this.id
  }
}
