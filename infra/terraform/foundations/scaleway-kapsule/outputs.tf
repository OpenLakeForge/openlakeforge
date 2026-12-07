locals {
  # scw k8s kubeconfig install names the context <cluster name>-<bare cluster UUID>;
  # the resource id is regional (<region>/<uuid>).
  kube_context = "${scaleway_k8s_cluster.this.name}-${regex("[^/]+$", scaleway_k8s_cluster.this.id)}"
}

output "cluster_name" {
  description = "Kapsule cluster name."
  value       = scaleway_k8s_cluster.this.name
}

output "kube_context" {
  description = "Kubeconfig context that scw k8s kubeconfig install writes: <cluster name>-<cluster UUID>."
  value       = local.kube_context
}

output "foundation_contract" {
  description = "Provider-neutral Scaleway Kapsule foundation contract. Holds no credential."
  value = {
    provider           = "scaleway"
    implementation     = "kapsule"
    adapter            = "foundation.kapsule"
    cluster_name       = scaleway_k8s_cluster.this.name
    kube_context       = local.kube_context
    region             = scaleway_k8s_cluster.this.region
    project_id         = scaleway_k8s_cluster.this.project_id
    cluster_type       = "kapsule"
    private_network_id = scaleway_vpc_private_network.this.id
  }
}
