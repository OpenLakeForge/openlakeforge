output "namespace" {
  description = "The query namespace. Known once it exists, so a policy that names it is created after it."
  value       = kubernetes_namespace_v1.query.metadata[0].name
}
