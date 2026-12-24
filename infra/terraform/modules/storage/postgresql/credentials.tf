# Credentials are created in-cluster, only if missing, so Terraform never holds
# a value: it names the Secrets below and nothing more (#400,
# docs/architecture/identity/identity-credentials.md). Redeploy reuses them;
# rotation is deleting a Secret and replacing this Job.
locals {
  admin_secret_name = "${var.release_name}-admin-creds"

  # Every namespace that receives a Secret, with the names it may touch. The
  # module's own namespace also holds the admin and Polaris Secrets.
  credential_secret_names = {
    for namespace in distinct(concat([var.namespace], [for secret in values(local.database_secrets) : secret.namespace])) :
    namespace => concat(
      [for secret in values(local.database_secrets) : secret.name if secret.namespace == namespace],
      namespace == var.namespace ? [local.admin_secret_name, var.polaris_credentials_secret_name] : [],
    )
  }

  credentials_script = templatefile("${path.module}/templates/credentials.sh.tftpl", {
    admin_secret     = local.admin_secret_name
    polaris_secret   = var.polaris_credentials_secret_name
    polaris_user     = var.polaris_db_user
    polaris_jdbc_url = "jdbc:postgresql://${local.host}:${local.port}/${var.polaris_db_name}"
    databases = join(" ", [
      for database in var.databases :
      "${database.credentials_secret_name}=${join(",", distinct(concat([var.namespace], database.namespaces)))}"
    ])
  })
}

# Earlier releases generated these in Terraform. The Secrets stay in the
# cluster and the Job keeps them, so the upgrade rotates nothing. Drop the
# blocks once every environment has applied past this change.
removed {
  from = random_password.postgres_admin
  lifecycle {
    destroy = false
  }
}

removed {
  from = random_password.polaris
  lifecycle {
    destroy = false
  }
}

removed {
  from = random_password.database
  lifecycle {
    destroy = false
  }
}

removed {
  from = kubernetes_secret_v1.admin_credentials
  lifecycle {
    destroy = false
  }
}

removed {
  from = kubernetes_secret_v1.database_credentials
  lifecycle {
    destroy = false
  }
}

removed {
  from = kubernetes_secret_v1.polaris_credentials
  lifecycle {
    destroy = false
  }
}

module "credentials" {
  source = "../../security/secret-job"

  name           = "${var.release_name}-credentials"
  namespace      = var.namespace
  image          = var.bootstrap_job_image
  script         = local.credentials_script
  container_name = "credentials"
  job_label      = "postgresql-credentials"
  labels         = local.labels
  roles = {
    for namespace, names in local.credential_secret_names : namespace => { namespace = namespace, secret_names = names }
  }
}

moved {
  from = kubernetes_service_account_v1.credentials
  to   = module.credentials.kubernetes_service_account_v1.this
}

moved {
  from = kubernetes_role_v1.credentials
  to   = module.credentials.kubernetes_role_v1.this
}

moved {
  from = kubernetes_role_binding_v1.credentials
  to   = module.credentials.kubernetes_role_binding_v1.this
}

moved {
  from = kubernetes_job_v1.credentials
  to   = module.credentials.kubernetes_job_v1.this
}
