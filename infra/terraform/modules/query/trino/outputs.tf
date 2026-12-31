output "service_name" {
  description = "Trino coordinator service name, available once the release is ready."
  # From the release rather than the variable, so a consumer waits for Trino.
  value = helm_release.trino.name
}

output "catalog_names" {
  description = "The catalogs this coordinator serves."
  value       = sort(keys(local.iceberg_catalog_properties))
}

output "keyless" {
  description = "Whether each Polaris request carries the caller's own token; false only where authentication is off."
  value       = var.keyless
}

output "secret_names" {
  description = "The Secrets the coordinator's pods read their catalog and storage credentials from."
  value       = sort(distinct([for env in concat(local.storage_secret_env, local.catalog_secret_env) : env.valueFrom.secretKeyRef.name]))
}

output "http_port" {
  description = "Trino HTTP service port."
  value       = 8080
}
