output "storage_contract" {
  description = "Non-secret S3-compatible storage contract consumed by platform modules."
  value       = local.storage_contract
}

output "provider_contracts" {
  description = "Provider-neutral contract map for the local implementation."
  value       = local.provider_contracts
}

output "shared_namespace" {
  description = "Namespace owning the shared platform services."
  value       = kubernetes_namespace_v1.shared.metadata[0].name
}

output "stage_names" {
  description = "Stages this root has provisioned. `olf infra deploy` compares it against the resolved topology to refuse an apply that would silently remove one."
  value       = sort(keys(local.enabled_stages))
}

output "stage_namespaces" {
  description = "Namespace owning each enabled stage's services."
  value       = local.stage_namespaces
}

output "stage_service_accounts" {
  description = "Runtime identity per enabled stage, a principal for storage and catalog permissions."
  value       = { for name, account in kubernetes_service_account_v1.stage_runtime : name => account.metadata[0].name }
}

output "route_groups" {
  description = "Contract ref to the perimeter group that gates its ingress route (empty: ungated)."
  value       = { for ref, route in local.ingress_routes : ref => route.group }
}
