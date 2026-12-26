# Client secrets are created in-cluster, only if missing, so Terraform never
# holds a value: it only knows the Secret names below (#181). Redeploy reuses
# them; rotation is deleting a Secret, replacing this Job and restarting Dex.
locals {
  client_secret_name = { for name in keys(var.clients) : name => "${var.release_name}-client-${name}" }
  credentials_script = templatefile("${path.module}/templates/credentials.sh.tftpl", {
    release_name = var.release_name
    clients      = join(" ", sort(keys(var.clients)))
  })
}

module "credentials" {
  source = "../../security/secret-job"

  name           = "${var.release_name}-credentials"
  namespace      = var.namespace
  image          = var.bootstrap_job_image
  script         = local.credentials_script
  container_name = "credentials"
  job_label      = "dex-credentials"
  labels         = local.labels
  roles          = { own = { namespace = var.namespace, secret_names = values(local.client_secret_name) } }
}

moved {
  from = kubernetes_service_account_v1.credentials
  to   = module.credentials.kubernetes_service_account_v1.this
}

moved {
  from = kubernetes_role_v1.credentials
  to   = module.credentials.kubernetes_role_v1.this["own"]
}

moved {
  from = kubernetes_role_binding_v1.credentials
  to   = module.credentials.kubernetes_role_binding_v1.this["own"]
}

moved {
  from = kubernetes_job_v1.credentials
  to   = module.credentials.kubernetes_job_v1.this
}
