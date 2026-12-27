# The whole resource, so a tftest of a calling module can assert on it.
output "job" {
  description = "The Job; it holds no Secret value."
  value       = kubernetes_job_v1.this
}

output "roles" {
  description = "The Roles, keyed as var.roles."
  value       = kubernetes_role_v1.this
}
