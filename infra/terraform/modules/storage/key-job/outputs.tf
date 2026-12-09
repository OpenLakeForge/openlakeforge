# The resources, whole, so a store module's tests can assert on them; none holds a key value.
output "job" {
  description = "The key Job; a store's seam outputs depend on it."
  value       = kubernetes_job_v1.credentials
}

output "service_account" {
  description = "The Job's ServiceAccount."
  value       = kubernetes_service_account_v1.credentials
}

output "roles" {
  description = "One Role per namespace that receives a Secret, keyed by namespace."
  value       = kubernetes_role_v1.credentials
}

output "role_bindings" {
  description = "One RoleBinding per Role, keyed by namespace."
  value       = kubernetes_role_binding_v1.credentials
}
