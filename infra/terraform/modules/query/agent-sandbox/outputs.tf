output "namespace" {
  description = "Namespace of the agent-sandbox controller. Known once the namespace exists, so a policy that names it is created after it."
  value       = one([for key, manifest in kubernetes_manifest.foundation : manifest.manifest.metadata.name if manifest.manifest.kind == "Namespace"])
}

output "controller" {
  description = "The controller's ServiceAccount, and the manifest's ClusterRoles that each watched namespace must bind to it."
  value = {
    service_account = local.service_account
    cluster_roles   = [for binding in local.cluster_bindings : binding.roleRef.name]
  }
}
