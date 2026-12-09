# The API keys are minted in-cluster, only if missing, so Terraform never holds one
# (ADR 0014: secrets an adapter generates never enter state, outputs or the contract).
# Scaleway returns a key's secret once, at creation, so the Job writes it straight
# into the Kubernetes Secrets. Redeploy reuses them; rotation is deleting a Secret
# and replacing this Job. The Job, its RBAC and the Secret handling live in
# ../key-job; this file adds Scaleway's IAM calls.
#
# The operator's own key reaches the Job as a Secret reference, never as a value.
locals {
  job_namespace = coalesce(var.operator_secret_namespace, var.namespace)
}

module "key_job" {
  source = "../key-job"

  release_name  = var.release_name
  job_namespace = local.job_namespace
  image         = var.bootstrap_job_image
  job_label     = "scaleway-object-storage-credentials"
  labels        = local.labels
  timeout       = "5m"

  env = [{
    name        = "SCW_SECRET_KEY"
    secret_name = var.operator_secret_name
    secret_key  = var.operator_secret_key_key
  }]

  resources = {
    requests = { cpu = "10m", memory = "32Mi" }
    limits   = { memory = "128Mi" }
  }

  identities = [
    for identity in module.identities.rows : {
      name       = identity.name
      owner      = scaleway_iam_application.this[identity.name].id
      secret     = identity.secret
      namespaces = identity.namespaces
    }
  ]

  provider_script = templatefile("${path.module}/templates/scaleway.sh.tftpl", {
    project_id      = var.project_id
    organization_id = var.organization_id
  })
}

# The Job's resources used to live in this module; these keep an existing deployment from
# destroying them (and a Job re-run is fine, a re-mint is not).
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
