# A Job that creates the Secrets a component needs only when they are missing, and
# the ServiceAccount and RBAC it runs with. The values are made in the cluster, so
# Terraform never holds them; the caller's script keeps an existing Secret.
terraform {
  required_providers {
    kubernetes = {
      source = "hashicorp/kubernetes"
    }
  }
}

resource "kubernetes_service_account_v1" "this" {
  metadata {
    name      = var.name
    namespace = var.namespace
    labels    = var.labels
  }
}

# `create` cannot be limited by resourceNames, so it covers every Secret in the
# namespace (Exception E1 of ADR 0017, inventoried in
# docs/architecture/identity/identity-credentials.md); reading is limited to `secret_names`.
resource "kubernetes_role_v1" "this" {
  for_each = var.roles

  metadata {
    name      = var.name
    namespace = each.value.namespace
    labels    = var.labels
  }
  rule {
    api_groups = [""]
    resources  = ["secrets"]
    verbs      = ["create"]
  }
  rule {
    api_groups     = [""]
    resources      = ["secrets"]
    resource_names = each.value.secret_names
    verbs          = ["get"]
  }
  dynamic "rule" {
    for_each = each.value.extra_rules
    content {
      api_groups     = rule.value.api_groups
      resources      = rule.value.resources
      resource_names = rule.value.resource_names
      verbs          = rule.value.verbs
    }
  }
}

resource "kubernetes_role_binding_v1" "this" {
  for_each = var.roles

  metadata {
    name      = kubernetes_role_v1.this[each.key].metadata[0].name
    namespace = each.value.namespace
    labels    = var.labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.this[each.key].metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.this.metadata[0].name
    namespace = var.namespace
  }
}

resource "kubernetes_job_v1" "this" {
  metadata {
    name      = "${var.name}-${substr(sha256("${var.script}${var.image}${var.name_hash_extra}"), 0, 10)}"
    namespace = var.namespace
    labels    = var.labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        labels = merge(var.labels, {
          "openlakeforge.io/job"       = var.job_label
          "openlakeforge.io/readiness" = "required"
        })
      }

      spec {
        restart_policy       = "Never"
        service_account_name = kubernetes_service_account_v1.this.metadata[0].name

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
          name    = var.container_name
          image   = var.image
          command = ["/bin/sh", "-ec"]
          args    = [var.script]

          dynamic "env" {
            for_each = var.env
            content {
              name  = env.key
              value = env.value
            }
          }

          env {
            name = "NAMESPACE"
            value_from {
              field_ref {
                field_path = "metadata.namespace"
              }
            }
          }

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

  depends_on = [kubernetes_role_binding_v1.this]
}
