# The two pages the portal would serve (signed-out and the base domain root),
# for a deployment that turns the portal off: bare HTML, no styling or script.
locals {
  port   = 8080
  labels = { "app.kubernetes.io/name" = var.release_name }
}

resource "kubernetes_config_map_v1" "pages" {
  metadata {
    name      = var.release_name
    namespace = var.namespace
    labels    = local.labels
  }

  data = {
    "index.html"      = "<html>OpenLakeForge</html>\n"
    "signed-out.html" = "<html>Signed out</html>\n"
  }
}

resource "kubernetes_deployment_v1" "static_pages" {
  metadata {
    name      = var.release_name
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    replicas = 1

    selector {
      match_labels = local.labels
    }

    template {
      metadata {
        labels = local.labels
      }

      spec {
        container {
          name    = "httpd"
          image   = var.image
          command = ["httpd", "-f", "-p", tostring(local.port), "-h", "/www"]

          port {
            name           = "http"
            container_port = local.port
          }

          volume_mount {
            name       = "pages"
            mount_path = "/www"
            read_only  = true
          }

          readiness_probe {
            http_get {
              path = "/index.html"
              port = "http"
            }
            period_seconds = 10
          }

          resources {
            requests = {
              cpu    = "5m"
              memory = "8Mi"
            }
            limits = {
              memory = "32Mi"
            }
          }

          security_context {
            run_as_user                = 65534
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
          name = "pages"
          config_map {
            name = kubernetes_config_map_v1.pages.metadata[0].name
          }
        }
      }
    }
  }
}

resource "kubernetes_service_v1" "static_pages" {
  metadata {
    name      = var.release_name
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    selector = local.labels

    port {
      name        = "http"
      port        = local.port
      target_port = "http"
    }
  }
}
