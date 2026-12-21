output "service_name" {
  description = "Service that fronts the static pages."
  value       = var.release_name
}

output "service_port" {
  description = "Port the static pages Service listens on."
  value       = local.port
}
