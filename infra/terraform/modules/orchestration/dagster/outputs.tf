output "namespace" {
  description = "Namespace this Dagster instance is deployed in."
  value       = var.namespace
}

output "webserver_service_name" {
  description = "Dagster webserver service name."
  value       = "${var.release_name}-dagster-webserver"
}

output "webserver_port" {
  description = "Dagster webserver service port."
  value       = 80
}

output "max_concurrent_runs" {
  description = "The run queue limit this instance was given; null keeps the base values file's."
  value       = var.max_concurrent_runs
}
