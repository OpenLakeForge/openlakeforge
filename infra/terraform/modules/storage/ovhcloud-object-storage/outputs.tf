output "contract" {
  description = "S3-compatible storage contract implemented by OVHcloud Object Storage. It carries no `sts_*` key: the store has no STS, so the stack runs in keyed mode (ADR 0019 D4)."
  value = {
    endpoint                = local.endpoint
    virtual_host_endpoint   = local.endpoint
    region                  = var.region
    bucket_name             = var.bucket_names[0]
    bucket_names            = var.bucket_names
    path_style_access       = true
    credentials_secret_name = var.credentials_secret_name
    access_key_id_key       = "AWS_ACCESS_KEY_ID"
    secret_access_key_key   = "AWS_SECRET_ACCESS_KEY"
  }

  # The buckets exist once the Job has run.
  depends_on = [
    module.key_job,
  ]
}

# A root reads the Secret names here, not from the identities module: then its consumers are created after the Job that
# mints the keys, so no pod starts before its Secret exists.
output "identities" {
  description = "The `identities` input, readable once the keys exist."
  value       = var.identities
  depends_on  = [module.key_job]
}
