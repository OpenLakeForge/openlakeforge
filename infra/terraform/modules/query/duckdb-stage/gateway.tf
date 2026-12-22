# ADR 0026 D8: this stage's query gateway, in the namespace whose claims it manages. One gateway per stage, because the
# code serves one namespace and one warehouse; it keeps people's sessions in memory, so there is one replica.
locals {
  gateway_port = 8080
  gateway_name = "query-gateway"
  # F57 and the flow rows select the gateway by this label.
  gateway_labels = { "app.kubernetes.io/name" = local.gateway_name }
  gateway_env = {
    NAMESPACE    = var.namespace
    POOL         = "duckdb-query"
    CATALOG_URL  = var.catalog_url
    CATALOG_NAME = var.catalog_name
    CA_FILE      = "/ca/ca.crt"
    ISSUER_URL   = var.issuer_url
    AUDIENCES    = join(",", var.audiences)
    KEY_FILE     = "/key/key"
  }
}

resource "kubernetes_service_account_v1" "gateway" {
  metadata {
    name      = local.gateway_name
    namespace = kubernetes_namespace_v1.query.metadata[0].name
    labels    = local.gateway_labels
  }
}

resource "kubernetes_deployment_v1" "gateway" {
  metadata {
    name      = local.gateway_name
    namespace = kubernetes_namespace_v1.query.metadata[0].name
    labels    = local.gateway_labels
  }

  spec {
    replicas = 1

    selector {
      match_labels = local.gateway_labels
    }

    template {
      metadata {
        labels = local.gateway_labels
      }

      spec {
        # The Role of the namespace (main.tf) is the only Kubernetes right it holds, so the token is mounted.
        service_account_name            = kubernetes_service_account_v1.gateway.metadata[0].name
        automount_service_account_token = true

        container {
          name              = local.gateway_name
          image             = var.gateway_image
          image_pull_policy = var.image_pull_policy

          port {
            name           = "http"
            container_port = local.gateway_port
          }

          dynamic "env" {
            for_each = merge(
              local.gateway_env,
              var.jwks_url == null ? {} : { JWKS_URL = var.jwks_url },
            )
            content {
              name  = "OPENLAKEFORGE_QUERY_GATEWAY_${env.key}"
              value = env.value
            }
          }

          volume_mount {
            name       = "key"
            mount_path = "/key"
            read_only  = true
          }

          volume_mount {
            name       = "ca"
            mount_path = "/ca"
            read_only  = true
          }

          # DuckDB writes its home and temp files here; the root filesystem is read-only.
          volume_mount {
            name       = "scratch"
            mount_path = "/tmp"
          }

          readiness_probe {
            http_get {
              path = "/healthz"
              port = "http"
            }
            period_seconds = 10
          }

          liveness_probe {
            http_get {
              path = "/healthz"
              port = "http"
            }
            initial_delay_seconds = 10
            period_seconds        = 20
          }

          resources {
            requests = {
              cpu    = "10m"
              memory = "64Mi"
            }
            limits = {
              memory = "256Mi"
            }
          }

          security_context {
            run_as_user                = 65534
            run_as_group               = 65534
            run_as_non_root            = true
            read_only_root_filesystem  = true
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
            seccomp_profile {
              type = "RuntimeDefault"
            }
          }
        }

        volume {
          name = "key"
          secret {
            secret_name = local.gateway_key_secret
          }
        }

        volume {
          name = "ca"
          config_map {
            name = var.ca_configmap_name
          }
        }

        volume {
          name = "scratch"
          empty_dir {
            size_limit = "64Mi"
          }
        }
      }
    }
  }

  # The pod mounts olf-local-ca, which the root publishes only once this module's namespace exists and its apply has
  # moved on: waiting for the rollout here deadlocks a fresh apply. The kubelet retries the mount, and `olf` waits for
  # the rollout after the apply.
  wait_for_rollout = false

  # The pod mounts the key at start, and the Job below creates it.
  depends_on = [kubernetes_job_v1.gateway_key, kubernetes_role_binding_v1.gateway]
}

resource "kubernetes_service_v1" "gateway" {
  metadata {
    name      = local.gateway_name
    namespace = kubernetes_namespace_v1.query.metadata[0].name
    labels    = local.gateway_labels
  }

  spec {
    selector = local.gateway_labels

    port {
      name        = "http"
      port        = local.gateway_port
      target_port = "http"
    }
  }
}
