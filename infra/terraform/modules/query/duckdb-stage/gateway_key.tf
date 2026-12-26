# The key the Platform API sends the gateway (ADR 0026 D8). Minted in-cluster only if missing, so Terraform never holds
# the value (#400) and a redeploy keeps it. The shared namespace's copy is the source: it is made first, and the
# gateway's own copy is made from it, so a Job that died between the two completes on its rerun. The Job runs in the
# shared namespace because the query namespace is denied every egress, the API server included (ADR 0026 D4).
locals {
  gateway_key_secret = "query-gateway-key"
  # The Platform API mounts this one (#1996); named per stage because every stage has its own gateway.
  gateway_key_shared_secret = "olf-query-gateway-key-${var.stage}"
  gateway_key_name          = "query-gateway-key-${var.stage}"
  gateway_key_labels = {
    "app.kubernetes.io/managed-by" = "terraform"
    "openlakeforge.io/component"   = "query-gateway"
  }
  gateway_key_script = <<-SH
    if kubectl get secret "${local.gateway_key_shared_secret}" -n "${var.shared_namespace}" >/dev/null 2>&1; then
      key="$(kubectl get secret "${local.gateway_key_shared_secret}" -n "${var.shared_namespace}" -o go-template='{{index .data "key" | base64decode}}')"
      echo "Secret ${local.gateway_key_shared_secret} exists; keeping it"
    else
      key="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 64)"
      kubectl create secret generic "${local.gateway_key_shared_secret}" -n "${var.shared_namespace}" --from-literal=key="$key" >/dev/null
      echo "Created Secret ${local.gateway_key_shared_secret}"
    fi
    if kubectl get secret "${local.gateway_key_secret}" -n "${var.namespace}" >/dev/null 2>&1; then
      echo "Secret ${local.gateway_key_secret} exists; keeping it"
    else
      kubectl create secret generic "${local.gateway_key_secret}" -n "${var.namespace}" --from-literal=key="$key" >/dev/null
      echo "Created Secret ${local.gateway_key_secret}"
    fi
  SH
}

module "gateway_key" {
  source = "../../security/secret-job"

  name      = local.gateway_key_name
  namespace = var.shared_namespace
  image     = var.bootstrap_job_image
  script    = local.gateway_key_script
  # When the query namespace is deleted and recreated its Secret is gone but this Job survives in the shared namespace,
  # so the new UID in the name makes a new Job that publishes the key again.
  name_hash_extra = kubernetes_namespace_v1.query.metadata[0].uid
  container_name  = "query-gateway-key"
  job_label       = "query-gateway-key"
  labels          = local.gateway_key_labels
  roles = {
    shared = { namespace = var.shared_namespace, secret_names = [local.gateway_key_shared_secret] }
    query  = { namespace = kubernetes_namespace_v1.query.metadata[0].name, secret_names = [local.gateway_key_secret] }
  }
}

moved {
  from = kubernetes_service_account_v1.gateway_key
  to   = module.gateway_key.kubernetes_service_account_v1.this
}

moved {
  from = kubernetes_role_v1.gateway_key_shared
  to   = module.gateway_key.kubernetes_role_v1.this["shared"]
}

moved {
  from = kubernetes_role_v1.gateway_key_query
  to   = module.gateway_key.kubernetes_role_v1.this["query"]
}

moved {
  from = kubernetes_role_binding_v1.gateway_key
  to   = module.gateway_key.kubernetes_role_binding_v1.this
}

moved {
  from = kubernetes_job_v1.gateway_key
  to   = module.gateway_key.kubernetes_job_v1.this
}
