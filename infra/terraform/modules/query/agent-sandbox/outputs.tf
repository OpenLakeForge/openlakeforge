output "namespace" {
  description = "Namespace of the agent-sandbox controller. Known once the namespace exists, so a policy that names it is created after it."
  value       = one([for key, manifest in kubernetes_manifest.foundation : manifest.manifest.metadata.name if manifest.manifest.kind == "Namespace"])
}
