output "contract" {
  description = "S3-compatible storage contract implemented by OVHcloud Object Storage. It carries no `sts_*` key: the store has no STS, so the stack runs in keyed mode (ADR 0019 D4)."
  value = {
    endpoint                = local.endpoint
    virtual_host_endpoint   = local.endpoint
    region                  = var.region
    bucket_name             = var.bucket_names[0]
    bucket_names            = var.bucket_names
    path_style_access       = false
    credentials_secret_name = var.credentials_secret_name
    access_key_id_key       = "AWS_ACCESS_KEY_ID"
    secret_access_key_key   = "AWS_SECRET_ACCESS_KEY"
  }

  # The buckets exist once the Job has run.
  depends_on = [
    kubernetes_job_v1.credentials,
  ]
}

output "stage_credentials" {
  description = "Stage-scoped S3 credential bindings for provider-contract construction."
  value = {
    for stage, binding in var.stage_credentials : stage => {
      credentials_secret_name = binding.credentials_secret_name
      access_key_id_key       = "AWS_ACCESS_KEY_ID"
      secret_access_key_key   = "AWS_SECRET_ACCESS_KEY"
    }
  }
  depends_on = [kubernetes_job_v1.credentials]
}

# Read through these outputs, a consumer is created after the Job that mints the key, so its pod never starts before
# the Secret exists.
output "log_reader_secret_name" {
  description = "Secret holding the platform API's read-only key for the log prefixes, or null when log_reader_credentials is."
  value       = var.log_reader_credentials == null ? null : var.log_reader_credentials.credentials_secret_name
  depends_on  = [kubernetes_job_v1.credentials]
}

output "quality_reader_secret_names" {
  description = "Each stage's read-only quality key Secret, keyed by stage; empty when quality_reader_credentials is."
  value       = { for stage, reader in var.quality_reader_credentials : stage => reader.credentials_secret_name }
  depends_on  = [kubernetes_job_v1.credentials]
}

output "quality_sync_secret_names" {
  description = "Each governed stage's quality reconciler key Secret, keyed by stage; empty when quality_sync_credentials is."
  value       = { for stage, writer in var.quality_sync_credentials : stage => writer.credentials_secret_name }
  depends_on  = [kubernetes_job_v1.credentials]
}

output "audit_writer_secret_name" {
  description = "Secret holding the platform API's write-only key for its audit prefix, or null when audit_writer_credentials is."
  value       = var.audit_writer_credentials == null ? null : var.audit_writer_credentials.credentials_secret_name
  depends_on  = [kubernetes_job_v1.credentials]
}

output "log_collector_secret_name" {
  description = "Secret holding the log collector's write-only key for the v2 archive prefixes, or null when log_collector_credentials is."
  value       = var.log_collector_credentials == null ? null : var.log_collector_credentials.credentials_secret_name
  depends_on  = [kubernetes_job_v1.credentials]
}

output "files_secret_name" {
  description = "Secret holding the platform API's files explorer key, or null when files_credentials is."
  value       = var.files_credentials == null ? null : var.files_credentials.credentials_secret_name
  depends_on  = [kubernetes_job_v1.credentials]
}

output "alert_state_reader_secret_name" {
  description = "Secret holding the platform API's read-only key for the alert evaluator's state, or null when alert_state_reader_credentials is."
  value       = var.alert_state_reader_credentials == null ? null : var.alert_state_reader_credentials.credentials_secret_name
  depends_on  = [kubernetes_job_v1.credentials]
}

output "alerts_secret_name" {
  description = "Secret holding the alert evaluator's key for its state prefix and the quality manifests, or null when alerts_credentials is."
  value       = var.alerts_credentials == null ? null : var.alerts_credentials.credentials_secret_name
  depends_on  = [kubernetes_job_v1.credentials]
}

# Not read by the object-store seam. It lets an operator review, before the credentials Job runs, which users the Job
# will look for, which policy each gets and which Secret receives its key. Names and policies only, never a key.
output "identities" {
  description = "Each identity the credentials Job provisions: the Public Cloud user description it is found by, the S3 policy imported for it, and the Secret and namespaces that receive its key."
  value       = local.identities
}
