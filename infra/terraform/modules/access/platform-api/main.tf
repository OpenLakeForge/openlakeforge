locals {
  port   = 8080
  labels = { "app.kubernetes.io/name" = var.release_name }

  # The API reads this once at startup (packages/platform-api/README.md).
  settings = {
    issuer_url   = var.issuer_url
    jwks_url     = var.internal_issuer_url == null ? null : "${trimsuffix(var.internal_issuer_url, "/")}/keys"
    audiences    = var.audiences
    role_claim   = var.role_claim
    role_mapping = var.role_mapping
    precedence   = var.precedence
    # ADR 0021, decision 8: set only where the deployment has no issuer.
    anonymous_role = var.anonymous_role
    stages         = var.stages
    # The CSRF guard's one allowed Origin, and whether per-person queries are on.
    public_origin = var.public_origin
    person_query  = var.person_query
    # Server-side only: in-cluster Trino URLs, one catalog per stage.
    query_endpoints = var.person_query ? var.query_endpoints : {}
    query_engine    = var.person_query ? var.query_engine : "trino"
    query_gateways  = var.person_query ? { for stage, gateway in var.query_gateways : stage => { url = gateway.url, catalog_url = gateway.catalog_url, catalog = gateway.catalog } } : {}
    ca_file         = var.ca_configmap_name == null ? null : "/ca/ca.crt"
    # Read endpoints (ADR 0021, decision 2); a service left out is answered
    # as not configured rather than refusing the API's start.
    dagster_graphql_urls = var.dagster_graphql_urls
    # The service probes (ADR 0021, decision 7): the namespaces the Roles in
    # probe_rbac.tf are bound to, and each stage's Trino coordinator base URL.
    # A stage not in probe_namespaces is not probed.
    stage_namespaces = var.probe_namespaces
    trino_urls       = var.trino_urls
    # The log collector's spool probes (ADR 0022, decision 2), over F42.
    log_collector_probe_url  = var.log_collector_probe_url
    log_collector_daemon_set = var.log_collector_daemon_set
    # Polaris's readiness check on its management port (ADR 0021, decision 7), over F43.
    polaris_health_url     = var.polaris_health_url
    openmetadata_url       = var.openmetadata_url
    openmetadata_databases = var.openmetadata_databases
    # Read with the key in log_reader_secret_name, which never enters this file.
    log_archives = var.log_archives
    # The shared namespace's archive, read with the same key.
    platform_log_archive = var.platform_log_archive
    s3_endpoint_url      = var.s3_endpoint_url
    # Stated by the monitoring capabilities, never applied here: the object store applies it (ADR 0022, decision 6).
    log_archive_retention_days = var.log_archive_retention_days
    # Read per stage with the key in quality_reader_secret_names.
    quality_manifests = var.quality_manifests
    s3_region         = var.s3_region
    # Each governed stage's reconciler summary, read with the files key (ADR 0007).
    quality_sync_summaries = var.quality_sync_summaries
    # Read with the key in alert_state_reader_secret_name.
    alerts_state_base_uri = var.alerts_state_base_uri
    # The run quality and incident answers' runbook link (ADR 0021), the page the alert evaluator links to.
    runbook_base_url = var.runbook_base_url
    # Written with the key in audit_writer_secret_name; without it, every
    # operation that changes state answers 503.
    audit_base_uri = var.audit_base_uri
    # The files explorer, with the key in files_secret_name: the buckets it may
    # list per stage, the ops bucket (platform-admin only, enforced by the API),
    # and the upload size cap.
    file_buckets           = var.file_buckets
    ops_bucket             = var.ops_bucket
    files_max_upload_bytes = var.files_max_upload_bytes
    # Named in the file capabilities so the portal shows the store in use.
    object_store = var.object_store
    # Each stage's Superset, reached in-cluster over F35 as the service user
    # whose password is mounted below; the username is the same on every stage.
    superset_urls     = var.superset_urls
    superset_username = length(var.superset_service_users) == 0 ? null : local.superset_username
    # Who may call as a service principal, and with which token audience (service_tokens.py).
    service_callers  = var.service_callers
    service_audience = var.service_audience
    # The metrics routes and the health routes' metrics integration (ADR 0024, decision 4).
    metrics_enabled        = var.metrics.enabled
    metrics_url            = var.metrics.query_url
    metrics_retention_days = var.metrics.retention_days
  }
}

resource "kubernetes_config_map_v1" "settings" {
  metadata {
    name      = var.release_name
    namespace = var.namespace
    labels    = local.labels
  }

  data = {
    "settings.json" = jsonencode(local.settings)
  }
}

resource "kubernetes_deployment_v1" "platform_api" {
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
        # Settings are read at startup only, so a change must roll the pod.
        annotations = { "openlakeforge.io/settings-sha256" = sha256(jsonencode(local.settings)) }
      }

      spec {
        # ADR 0021 decisions 6 and 7: no Kubernetes permission beyond its own
        # mounts, unless probe_namespaces names the stage namespaces it may list.
        service_account_name            = kubernetes_service_account_v1.platform_api.metadata[0].name
        automount_service_account_token = length(var.probe_namespaces) > 0 || length(var.service_callers) > 0

        container {
          name              = "platform-api"
          image             = var.image
          image_pull_policy = var.image_pull_policy

          port {
            name           = "http"
            container_port = local.port
          }

          # AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY, which boto3 reads: the
          # read-only key for the log prefixes the SeaweedFS credentials Job mints.
          dynamic "env_from" {
            for_each = var.log_reader_secret_name == null ? [] : [1]
            content {
              secret_ref {
                name = var.log_reader_secret_name
              }
            }
          }

          # Each stage's Superset service-user password, from the Secret the
          # superset_users Job mints in this namespace; the API reads it by
          # stage (openlakeforge_platform_api.settings.superset_password_env).
          dynamic "env" {
            for_each = local.superset_sources
            content {
              name = "OPENLAKEFORGE_SUPERSET_PASSWORD_${upper(replace(env.key, "/[^A-Za-z0-9]/", "_"))}"
              value_from {
                secret_key_ref {
                  name = env.value
                  key  = "password"
                }
              }
            }
          }

          # Each stage's read-only quality key, under per-stage names boto3 does
          # not read on its own (openlakeforge_platform_api.settings.quality_key_envs),
          # so no stage's key can stand in for another's or for the log reader's.
          dynamic "env" {
            for_each = merge([
              for stage, secret in var.quality_reader_secret_names : {
                "OPENLAKEFORGE_QUALITY_ACCESS_KEY_ID_${upper(replace(stage, "/[^A-Za-z0-9]/", "_"))}"     = [secret, "AWS_ACCESS_KEY_ID"]
                "OPENLAKEFORGE_QUALITY_SECRET_ACCESS_KEY_${upper(replace(stage, "/[^A-Za-z0-9]/", "_"))}" = [secret, "AWS_SECRET_ACCESS_KEY"]
              }
            ]...)
            content {
              name = env.key
              value_from {
                secret_key_ref {
                  name = env.value[0]
                  key  = env.value[1]
                }
              }
            }
          }

          # The alert state key, Read and List on the evaluator's state only,
          # under names boto3 does not read on its own, as the audit key below.
          dynamic "env" {
            for_each = var.alert_state_reader_secret_name == null ? {} : {
              OPENLAKEFORGE_ALERTS_ACCESS_KEY_ID     = "AWS_ACCESS_KEY_ID"
              OPENLAKEFORGE_ALERTS_SECRET_ACCESS_KEY = "AWS_SECRET_ACCESS_KEY"
            }
            content {
              name = env.key
              value_from {
                secret_key_ref {
                  name = var.alert_state_reader_secret_name
                  key  = env.value
                }
              }
            }
          }

          # The write-only audit key, under names boto3 does not read on its
          # own, so it can never stand in for the log reader's key.
          dynamic "env" {
            for_each = var.audit_writer_secret_name == null ? {} : {
              OPENLAKEFORGE_AUDIT_ACCESS_KEY_ID     = "AWS_ACCESS_KEY_ID"
              OPENLAKEFORGE_AUDIT_SECRET_ACCESS_KEY = "AWS_SECRET_ACCESS_KEY"
            }
            content {
              name = env.key
              value_from {
                secret_key_ref {
                  name = var.audit_writer_secret_name
                  key  = env.value
                }
              }
            }
          }

          # The files explorer's key, under names boto3 does not read on its own,
          # for the same reason as the audit key above.
          dynamic "env" {
            for_each = var.files_secret_name == null ? {} : {
              OPENLAKEFORGE_FILES_ACCESS_KEY_ID     = "AWS_ACCESS_KEY_ID"
              OPENLAKEFORGE_FILES_SECRET_ACCESS_KEY = "AWS_SECRET_ACCESS_KEY"
            }
            content {
              name = env.key
              value_from {
                secret_key_ref {
                  name = var.files_secret_name
                  key  = env.value
                }
              }
            }
          }

          # Signs query ids and cursors; one Secret, so every replica verifies
          # what another issued. Without it query execution answers 503.
          dynamic "env" {
            for_each = var.person_query ? [1] : []
            content {
              name = "OPENLAKEFORGE_QUERY_SIGNING_KEY"
              value_from {
                secret_key_ref {
                  name = local.query_signing_secret
                  key  = "key"
                }
              }
            }
          }

          # Each duckdb stage's gateway key, from the Secret the stage's gateway module put in this namespace.
          dynamic "env" {
            for_each = var.person_query ? var.query_gateways : {}
            content {
              name = "OPENLAKEFORGE_QUERY_GATEWAY_KEY_${upper(replace(env.key, "/[^A-Za-z0-9]/", "_"))}"
              value_from {
                secret_key_ref {
                  name = env.value.key_secret_name
                  key  = "key"
                }
              }
            }
          }

          volume_mount {
            name       = "settings"
            mount_path = "/config"
            read_only  = true
          }

          dynamic "volume_mount" {
            for_each = var.ca_configmap_name == null ? [] : [1]
            content {
              name       = "ca"
              mount_path = "/ca"
              read_only  = true
            }
          }

          # The root filesystem is read-only, and the governed-context reads parse the activated project in a
          # scratch directory. Nothing is kept there: it is gone with the pod.
          volume_mount {
            name       = "scratch"
            mount_path = "/tmp"
          }

          # /api/healthz never calls the issuer, so an issuer outage does not
          # restart or unready the pod.
          readiness_probe {
            http_get {
              path = "/api/healthz"
              port = "http"
            }
            period_seconds = 10
          }

          liveness_probe {
            http_get {
              path = "/api/healthz"
              port = "http"
            }
            initial_delay_seconds = 10
            period_seconds        = 20
          }

          resources {
            requests = {
              cpu    = "10m"
              memory = "128Mi"
            }
            limits = {
              memory = "192Mi"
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
          name = "settings"
          config_map {
            name = kubernetes_config_map_v1.settings.metadata[0].name
          }
        }

        dynamic "volume" {
          for_each = var.ca_configmap_name == null ? [] : [1]
          content {
            name = "ca"
            config_map {
              name = var.ca_configmap_name
            }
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

  # olf patches this on to roll the pods when the customer S3 key changes.
  lifecycle {
    ignore_changes = [spec[0].template[0].metadata[0].annotations["openlakeforge.io/s3-credentials-digest"]]
  }

  # The pod reads the Superset passwords and the signing key at start; their Secrets exist once the Jobs have run.
  depends_on = [module.superset_users, module.query_signing_key]
}

resource "kubernetes_service_v1" "platform_api" {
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
