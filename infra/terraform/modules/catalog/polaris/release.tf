# Earlier releases generated the root client secret in Terraform. The Secret
# stays in the cluster and the Job below keeps it, so the upgrade rotates
# nothing. Drop the blocks once every environment has applied past this change.
removed {
  from = random_password.root_client_secret
  lifecycle {
    destroy = false
  }
}

removed {
  from = kubernetes_secret_v1.bootstrap_credentials
  lifecycle {
    destroy = false
  }
}

# Polaris signs the OAuth tokens it issues. Without a configured key the chart
# generates an in-memory one on every start, so a restart invalidates every
# token Trino (and other clients) hold and writes fail until Trino restarts.
# The key is created in-cluster, only if missing, so Terraform never holds the
# value (#181, docs/architecture/identity/identity-credentials.md) and a redeploy does
# not rotate it. Rotation is deleting the Secret and re-running the Job.
# The root client secret is created by the same Job for the same reason (#400).
# Replacing it is not just deleting the Secret: the metastore keeps the root
# credential it was bootstrapped with.
locals {
  token_broker_secret = "${var.release_name}-token-broker"
  token_broker_script = <<-SH
    if kubectl get secret "${local.token_broker_secret}" -n "$NAMESPACE" >/dev/null 2>&1; then
      echo "Secret ${local.token_broker_secret} exists; keeping it"
    else
      kubectl create secret generic "${local.token_broker_secret}" -n "$NAMESPACE" \
        --from-literal=symmetric.key="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 64)"
    fi
    if kubectl get secret "${var.bootstrap_secret_name}" -n "$NAMESPACE" >/dev/null 2>&1; then
      echo "Secret ${var.bootstrap_secret_name} exists; keeping it"
    else
      root_secret="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32)"
      kubectl create secret generic "${var.bootstrap_secret_name}" -n "$NAMESPACE" \
        --from-literal=POLARIS_BOOTSTRAP_CREDENTIALS="${local.realm},${local.root_client_id},$root_secret" \
        --from-literal=ROOT_CLIENT_ID="${local.root_client_id}" \
        --from-literal=ROOT_CLIENT_SECRET="$root_secret"
    fi
  SH
}

resource "kubernetes_job_v1" "token_broker_key" {
  metadata {
    name      = "polaris-token-key-${substr(sha256("${local.token_broker_script}${var.bootstrap_job_image}"), 0, 10)}"
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        labels = merge(local.labels, { "openlakeforge.io/job" = "polaris-token-key" })
      }

      spec {
        restart_policy       = "Never"
        service_account_name = kubernetes_service_account_v1.bootstrap.metadata[0].name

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
          name    = "token-key"
          image   = var.bootstrap_job_image
          command = ["/bin/sh", "-ec"]
          args    = [local.token_broker_script]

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

  depends_on = [kubernetes_role_binding_v1.bootstrap]
}

locals {
  chart_package = var.chart_package_path != null ? var.chart_package_path : "polaris"
  chart_repo    = var.chart_package_path != null ? null : var.chart_repository
  chart_ver     = var.chart_package_path != null ? null : var.chart_version
}

resource "helm_release" "polaris" {
  name       = var.release_name
  repository = local.chart_repo
  chart      = local.chart_package
  version    = local.chart_ver
  namespace  = var.namespace

  wait    = true
  timeout = 300

  depends_on = [kubernetes_job_v1.token_broker_key]

  values = concat([
    file(var.base_values_file),
    yamlencode({
      persistence = {
        type = "relational-jdbc"
        relationalJdbc = {
          secret = {
            name     = var.postgresql_contract.polaris_credentials_secret_name
            username = "username"
            password = "password"
            jdbcUrl  = "jdbcUrl"
          }
        }
      }
      # Vended storage credentials (ADR 0019) last 15 minutes rather than
      # Polaris's default hour, the least SeaweedFS's STS issues, so a person
      # removed from a team stops reading loaded tables soon after. A cached
      # credential is handed out with at least 10 minutes left.
      #
      # Trino drops an Iceberg view or table through the REST catalog as a
      # purge, which Polaris refuses by default; dbt's incremental models drop
      # their __dbt_tmp view on every run and failed with "Failed to drop
      # view". Purge removes only the dropped object's own files.
      features = {
        STORAGE_CREDENTIAL_DURATION_SECONDS       = 900
        STORAGE_CREDENTIAL_CACHE_DURATION_SECONDS = 300
        DROP_WITH_PURGE_ENABLED                   = true
      }
      authentication = {
        tokenBroker = {
          type = "symmetric-key"
          # Lifetime of every token Polaris issues, so of the Gold dbt token, which Trino never refreshes mid-query.
          maxTokenGeneration = "PT${var.token_lifetime_seconds}S"
          secret = {
            name = local.token_broker_secret
            symmetricKey = {
              secretKey = "symmetric.key"
            }
          }
        }
      }
      extraEnv = [
        {
          name = "POLARIS_BOOTSTRAP_CREDENTIALS"
          valueFrom = {
            secretKeyRef = {
              name = var.bootstrap_secret_name
              key  = "POLARIS_BOOTSTRAP_CREDENTIALS"
            }
          }
        },
        {
          name  = "AWS_REGION"
          value = var.storage_contract.region
        },
        {
          name  = "AWS_ENDPOINT_URL_S3"
          value = var.storage_contract.endpoint
        },
        {
          name  = "AWS_S3_FORCE_PATH_STYLE"
          value = tostring(var.storage_contract.path_style_access)
        },
        {
          name = "AWS_ACCESS_KEY_ID"
          valueFrom = {
            secretKeyRef = {
              name = var.storage_contract.credentials_secret_name
              key  = var.storage_contract.access_key_id_key
            }
          }
        },
        {
          name = "AWS_SECRET_ACCESS_KEY"
          valueFrom = {
            secretKeyRef = {
              name = var.storage_contract.credentials_secret_name
              key  = var.storage_contract.secret_access_key_key
            }
          }
        },
      ]
    }),
  ], local.person_values)
}

resource "terraform_data" "polaris_release_revision" {
  triggers_replace = [
    helm_release.polaris.metadata.revision,
  ]
}
