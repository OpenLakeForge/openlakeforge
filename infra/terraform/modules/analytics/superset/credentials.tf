# The SECRET_KEY, the admin password and the Redis password are created
# in-cluster, only if missing, so Terraform never holds a value (#400,
# docs/architecture/identity/identity-credentials.md). Redeploy reuses them;
# rotating a password is deleting the Secret and replacing this Job. Rotating
# the key is not supported: Superset encrypts stored database passwords with it.
locals {
  credentials_secret_name = "${var.release_name}-credentials"
  # Earlier releases put the key in the chart's own Secret. Reading it back
  # keeps what Superset has already encrypted readable.
  legacy_env_secret_name = "${var.release_name}-env"

  credentials_script = <<-SH
    rand() { tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1"; }
    if kubectl get secret "${local.credentials_secret_name}" -n "$NAMESPACE" >/dev/null 2>&1; then
      echo "Secret ${local.credentials_secret_name} exists; keeping it"
      # #586 created it with the key alone, and earlier releases without the
      # Redis password.
      for key in admin-password redis-password; do
        if [ -z "$(kubectl get secret "${local.credentials_secret_name}" -n "$NAMESPACE" \
          -o "go-template={{with index .data \"$key\"}}{{.}}{{end}}")" ]; then
          kubectl patch secret "${local.credentials_secret_name}" -n "$NAMESPACE" \
            -p "{\"stringData\":{\"$key\":\"$(rand 32)\"}}"
        fi
      done
    else
      secret_key="$(kubectl get secret "${local.legacy_env_secret_name}" -n "$NAMESPACE" --ignore-not-found \
        -o 'go-template={{with index .data "SUPERSET_SECRET_KEY"}}{{.}}{{end}}' | base64 -d)"
      [ -n "$secret_key" ] || secret_key="$(rand 64)"
      kubectl create secret generic "${local.credentials_secret_name}" -n "$NAMESPACE" \
        --from-literal=secret-key="$secret_key" --from-literal=admin-password="$(rand 32)" \
        --from-literal=redis-password="$(rand 32)"
    fi
  SH
}

# Earlier releases generated the key in Terraform.
removed {
  from = random_password.secret_key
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
  job_label      = "superset-credentials"
  labels         = local.oidc_labels
  # Reads the two Secrets the script looks at, and patches only its own.
  roles = { own = {
    namespace    = var.namespace
    secret_names = [local.credentials_secret_name, local.legacy_env_secret_name]
    extra_rules = [
      { api_groups = [""], resources = ["secrets"], resource_names = [local.credentials_secret_name], verbs = ["patch"] },
    ]
  } }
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
