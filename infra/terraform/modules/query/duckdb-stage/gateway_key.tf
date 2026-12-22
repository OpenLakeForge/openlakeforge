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

resource "kubernetes_service_account_v1" "gateway_key" {
  metadata {
    name      = local.gateway_key_name
    namespace = var.shared_namespace
    labels    = local.gateway_key_labels
  }
}

# `create` cannot be limited by resourceNames (Exception E1, ADR 0017); the read is.
resource "kubernetes_role_v1" "gateway_key_shared" {
  metadata {
    name      = local.gateway_key_name
    namespace = var.shared_namespace
    labels    = local.gateway_key_labels
  }
  rule {
    api_groups = [""]
    resources  = ["secrets"]
    verbs      = ["create"]
  }
  rule {
    api_groups     = [""]
    resources      = ["secrets"]
    resource_names = [local.gateway_key_shared_secret]
    verbs          = ["get"]
  }
}

resource "kubernetes_role_v1" "gateway_key_query" {
  metadata {
    name      = local.gateway_key_name
    namespace = kubernetes_namespace_v1.query.metadata[0].name
    labels    = local.gateway_key_labels
  }
  rule {
    api_groups = [""]
    resources  = ["secrets"]
    verbs      = ["create"]
  }
  rule {
    api_groups     = [""]
    resources      = ["secrets"]
    resource_names = [local.gateway_key_secret]
    verbs          = ["get"]
  }
}

resource "kubernetes_role_binding_v1" "gateway_key" {
  for_each = {
    shared = kubernetes_role_v1.gateway_key_shared
    query  = kubernetes_role_v1.gateway_key_query
  }

  metadata {
    name      = each.value.metadata[0].name
    namespace = each.value.metadata[0].namespace
    labels    = local.gateway_key_labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = each.value.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.gateway_key.metadata[0].name
    namespace = kubernetes_service_account_v1.gateway_key.metadata[0].namespace
  }
}

# The namespace UID is in the name: when the query namespace is deleted and recreated its Secret is gone but this Job
# survives in the shared namespace, so a new UID makes a new Job that publishes the key again.
resource "kubernetes_job_v1" "gateway_key" {
  metadata {
    name      = "${local.gateway_key_name}-${substr(sha256("${local.gateway_key_script}${var.bootstrap_job_image}${kubernetes_namespace_v1.query.metadata[0].uid}"), 0, 10)}"
    namespace = var.shared_namespace
    labels    = local.gateway_key_labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        labels = merge(local.gateway_key_labels, {
          "openlakeforge.io/job"       = "query-gateway-key"
          "openlakeforge.io/readiness" = "required"
        })
      }

      spec {
        restart_policy       = "Never"
        service_account_name = kubernetes_service_account_v1.gateway_key.metadata[0].name

        # Pod Security restricted (#1727): the image runs as root, so use `nobody`. kubectl caches discovery under $HOME,
        # which is `/` for that user, so HOME points at /tmp.
        security_context {
          run_as_non_root = true
          run_as_user     = 65534
          run_as_group    = 65534
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }

        container {
          name    = "query-gateway-key"
          image   = var.bootstrap_job_image
          command = ["/bin/sh", "-ec"]
          args    = [local.gateway_key_script]

          env {
            name  = "HOME"
            value = "/tmp"
          }

          security_context {
            run_as_non_root            = true
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
          }

          resources {
            requests = {
              cpu    = "10m"
              memory = "32Mi"
            }
            limits = {
              memory = "128Mi"
            }
          }
        }
      }
    }
  }

  wait_for_completion = true

  timeouts {
    create = "5m"
    update = "5m"
  }

  depends_on = [kubernetes_role_binding_v1.gateway_key]
}
