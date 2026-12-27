output "storage_contract" {
  description = "Non-secret S3-compatible storage contract consumed by platform modules."
  value       = local.storage_contract
}

output "acr_login_server" {
  description = "Azure Container Registry login server used for runtime images."
  value       = try(local.foundation_contract.acr_login_server, null)
}

output "provider_contracts" {
  description = "Provider-neutral contract map for the Azure POC implementation."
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
  description = "Runtime identity per enabled stage, for the storage and catalog permissions bound to it."
  value       = { for name, account in kubernetes_service_account_v1.stage_runtime : name => account.metadata[0].name }
}
