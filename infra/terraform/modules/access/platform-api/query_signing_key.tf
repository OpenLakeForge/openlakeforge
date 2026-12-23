# The key that signs the API's query ids and cursors (ADR 0021, #800). Minted
# in-cluster only if missing, so Terraform never holds the value (#400) and a
# redeploy keeps it: rotating it is deleting the Secret and replacing the Job,
# which invalidates the ids and cursors in flight. One Secret, so every replica
# shares it. The Job's pods carry no platform-api name label, so the workload
# policy of the API does not select them and they reach the API server.
locals {
  query_signing_secret = "${var.release_name}-query-signing-key"
  query_signing_labels = {
    "app.kubernetes.io/managed-by" = "terraform"
    "openlakeforge.io/component"   = "platform-api"
  }
  query_signing_script = <<-SH
    if kubectl get secret "${local.query_signing_secret}" -n "${var.namespace}" >/dev/null 2>&1; then
      echo "Secret ${local.query_signing_secret} exists; keeping it"
    else
      kubectl create secret generic "${local.query_signing_secret}" -n "${var.namespace}" \
        --from-literal=key="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 64)" >/dev/null
      echo "Created Secret ${local.query_signing_secret}"
    fi
  SH
}

module "query_signing_key" {
  source = "../../security/secret-job"
  count  = var.person_query ? 1 : 0

  name           = local.query_signing_secret
  namespace      = var.namespace
  image          = var.bootstrap_job_image
  script         = local.query_signing_script
  container_name = "query-signing-key"
  job_label      = "platform-api-query-signing-key"
  labels         = local.query_signing_labels
  roles          = { own = { namespace = var.namespace, secret_names = [local.query_signing_secret] } }
}

moved {
  from = kubernetes_service_account_v1.query_signing_key[0]
  to   = module.query_signing_key[0].kubernetes_service_account_v1.this
}

moved {
  from = kubernetes_role_v1.query_signing_key[0]
  to   = module.query_signing_key[0].kubernetes_role_v1.this["own"]
}

moved {
  from = kubernetes_role_binding_v1.query_signing_key[0]
  to   = module.query_signing_key[0].kubernetes_role_binding_v1.this["own"]
}

moved {
  from = kubernetes_job_v1.query_signing_key[0]
  to   = module.query_signing_key[0].kubernetes_job_v1.this
}
