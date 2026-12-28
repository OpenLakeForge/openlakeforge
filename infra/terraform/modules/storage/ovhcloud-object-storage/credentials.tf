# The buckets and the keys are made in the cluster, only if missing, so Terraform never holds one (ADR 0014). Redeploy
# reuses the keys; rotation is deleting a Secret and replacing this Job, which mints a new key and revokes the user's
# earlier ones. The Job never deletes a bucket or a user. The Job, its RBAC and the Secret handling live in
# ../key-job; this file adds OVHcloud's Public Cloud calls.
#
# It authenticates to the OVHcloud API with the operator's IAM service account, read from a Secret by reference
# (`api_credentials_secret_name`, in `job_namespace`, where the Job runs: a Secret reference cannot cross namespaces). The account needs, on
# the project, `publicCloudProject:apiovh:user/get`, `user/create`, `user/policy/create`,
# `user/s3Credentials/create`, `user/s3Credentials/get` and `user/s3Credentials/delete` (docs/reference/storage-identities.md).
module "key_job" {
  source = "../key-job"

  release_name  = var.release_name
  job_namespace = var.job_namespace
  image         = var.bootstrap_job_image
  job_label     = "ovhcloud-object-storage-credentials"
  labels        = local.labels
  timeout       = "10m"

  env = [
    for name in ["OVH_CLIENT_ID", "OVH_CLIENT_SECRET"] : {
      name        = name
      secret_name = var.api_credentials_secret_name
      secret_key  = name
    }
  ]

  resources = {
    requests = { cpu = "10m", memory = "64Mi" }
    limits   = { memory = "256Mi" }
  }

  # The owner is the user's description here; the Job swaps in the user's id once it has the user.
  identities = [
    for identity in local.identities : {
      name       = identity.name
      owner      = identity.description
      secret     = identity.secret
      namespaces = identity.namespaces
    }
  ]

  provider_script = templatefile("${path.module}/templates/ovhcloud.sh.tftpl", {
    service_name = var.service_name
    api_base     = var.api_base_url
    token_url    = var.api_token_url
    region       = var.region
    endpoint     = local.endpoint
    buckets      = join(" ", var.bucket_names)
    lifecycles   = jsonencode(local.lifecycle_configurations)
    policies     = jsonencode({ for identity in local.identities : identity.name => identity.policy })
  })
}

# The Job's resources used to live in this module; these keep an existing deployment from destroying them (and a Job
# re-run is fine, a re-mint is not).
moved {
  from = kubernetes_service_account_v1.credentials
  to   = module.key_job.kubernetes_service_account_v1.credentials
}

moved {
  from = kubernetes_role_v1.credentials
  to   = module.key_job.kubernetes_role_v1.credentials
}

moved {
  from = kubernetes_role_binding_v1.credentials
  to   = module.key_job.kubernetes_role_binding_v1.credentials
}

moved {
  from = kubernetes_job_v1.credentials
  to   = module.key_job.kubernetes_job_v1.credentials
}
