output "storage_contract" {
  description = "Non-secret S3 storage contract consumed by platform modules."
  value       = local.storage_contract
}

output "project_code_ecr_repository_url" {
  description = "AWS ECR repository URL used for project-code images."
  value       = try(local.foundation_contract.ecr_project_code_repository_url, null)
}

output "provider_contracts" {
  description = "Provider-neutral contract map for the AWS POC implementation."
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
  description = "Runtime identity per enabled stage: the Dagster Helm release's own service account, bound to that stage's IAM role via EKS Pod Identity."
  value       = local.stage_service_accounts
}
