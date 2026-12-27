# The object-store seam of docs/reference/storage-identities.md: the same output
# names as the SeaweedFS module, so the root wires either store the same way.
# Scaleway has no STS, so the contract names none and the stack runs keyed.
output "contract" {
  description = "S3-compatible storage contract of the Scaleway Object Storage buckets. Names the Secrets, never a key."
  value = {
    endpoint                = "https://s3.${var.region}.scw.cloud"
    region                  = var.region
    bucket_name             = var.bucket_names[0]
    bucket_names            = var.bucket_names
    path_style_access       = true
    credentials_secret_name = var.credentials_secret_name
    access_key_id_key       = "AWS_ACCESS_KEY_ID"
    secret_access_key_key   = "AWS_SECRET_ACCESS_KEY"
  }

  depends_on = [
    scaleway_object_bucket_policy.this,
    scaleway_iam_policy.this,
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
