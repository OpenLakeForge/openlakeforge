locals {
  deps_chart      = var.deps_chart_package_path != null ? var.deps_chart_package_path : "openmetadata-dependencies"
  deps_repository = var.deps_chart_package_path != null ? null : var.chart_repository
  deps_version    = var.deps_chart_package_path != null ? null : var.deps_chart_version
  chart           = var.chart_package_path != null ? var.chart_package_path : "openmetadata"
  repository      = var.chart_package_path != null ? null : var.chart_repository

  # The server image the chart runs, read from the values file that pins it, so
  # the init container cannot drift from the server.
  server_image = "${yamldecode(file(var.base_values_file)).image.repository}:${yamldecode(file(var.base_values_file)).image.tag}"

  # A private CA to add to the JVM's trust store; a public issuer certificate verifies with the default one.
  oidc_ca = try(var.oidc.ca_configmap_name, null)

  # Jetty's 8 KiB default rejects the request (431) once the perimeter's
  # chunked session cookies and per-request CSRF cookies on .<base_domain> add
  # up. Helm replaces lists, so every extraEnvs entry lives here.
  extra_envs = concat([
    { name = "SERVER_MAX_REQUEST_HEADER_SIZE", value = "64KiB" },
    ], local.oidc_ca == null ? [] : [{
      name  = "JAVA_TOOL_OPTIONS"
      value = "-Djavax.net.ssl.trustStore=/etc/olf/java-trust/cacerts -Djavax.net.ssl.trustStorePassword=changeit"
  }])
}

# OpenSearch via the openmetadata-dependencies chart (Airflow + MySQL disabled)
resource "helm_release" "openmetadata_deps" {
  name       = "${var.release_name}-deps"
  repository = local.deps_repository
  chart      = local.deps_chart
  version    = local.deps_version
  namespace  = var.namespace

  wait    = true
  timeout = 1200

  values = [
    file(var.deps_values_file),
  ]
}

# Main OpenMetadata application
resource "helm_release" "openmetadata" {
  name       = var.release_name
  repository = local.repository
  chart      = local.chart
  # Never null with upgrade_install: the provider would plan the installed release's version and fail a chart upgrade.
  version   = var.chart_version
  namespace = var.namespace

  wait            = true
  timeout         = 600
  cleanup_on_fail = true
  upgrade_install = true

  values = concat([
    file(var.base_values_file),
    yamlencode({
      extraEnvs = local.extra_envs
      openmetadata = {
        config = {
          database = {
            host         = var.postgresql_contract.host
            port         = var.postgresql_contract.port
            driverClass  = "org.postgresql.Driver"
            dbScheme     = "postgresql"
            databaseName = var.postgresql_contract.openmetadata_db_name
            auth = {
              username = var.postgresql_contract.openmetadata_db_user
              password = {
                secretRef = var.postgresql_contract.openmetadata_credentials_secret_name
                secretKey = "postgresql-password"
              }
            }
            dbParams = "sslmode=${local.postgresql_ssl_mode}"
          }
          fernetkey = {
            secretRef = local.fernet_secret
            secretKey = "fernet-key"
          }
          pipelineServiceClientConfig = {
            k8s = {
              namespace = var.namespace
            }
          }
        }
      }
    }),
    ], local.oidc_ca == null ? [] : [
    # The JVM does not read the system CA store, so a copy of its cacerts with
    # the local CA added is built before the server (and its migration) start.
    # The one issuer caller that keeps the public URL (ADR 0013, decision 8,
    # #991): its code exchange follows the discovery document, and 1.13.6's
    # oidcClientConfig has no token-URL setting (checked against its schema:
    # discoveryUri, serverUrl, customParams and callbackUrl only). Only the keys
    # use the Service (main.tf).
    # The provider itself is switched by `olf infra openmetadata deploy-metadata`, not here (main.tf).
    yamlencode({
      extraVolumes = [
        { name = "olf-oidc-ca", configMap = { name = local.oidc_ca } },
        { name = "olf-java-trust", emptyDir = {} },
      ]
      extraVolumeMounts = [
        { name = "olf-java-trust", mountPath = "/etc/olf/java-trust", readOnly = true },
        { name = "olf-oidc-ca", mountPath = "/etc/olf/oidc-ca", readOnly = true }, # olf's issuer probe
      ]
      preMigrateInitContainers = [{
        name            = "olf-java-trust"
        image           = local.server_image
        imagePullPolicy = "IfNotPresent"
        # The chart gives its own containers the securityContext value; this one is not rendered by it.
        securityContext = {
          runAsNonRoot             = true
          runAsUser                = 65532 # the server image's own uid, as in the values file
          allowPrivilegeEscalation = false
          capabilities             = { drop = ["ALL"] }
        }
        command = ["/bin/sh", "-ec"]
        args = [<<-EOT
          jhome="$(dirname "$(dirname "$(readlink -f "$(command -v java)")")")"
          cp "$jhome/lib/security/cacerts" /etc/olf/java-trust/cacerts
          chmod u+w /etc/olf/java-trust/cacerts
          keytool -importcert -noprompt -alias olf-local-ca -file /etc/olf/oidc-ca/ca.crt \
            -keystore /etc/olf/java-trust/cacerts -storepass changeit
        EOT
        ]
        volumeMounts = [
          { name = "olf-oidc-ca", mountPath = "/etc/olf/oidc-ca", readOnly = true },
          { name = "olf-java-trust", mountPath = "/etc/olf/java-trust" },
        ]
      }]
    }),
  ])

  depends_on = [
    helm_release.openmetadata_deps,
    kubernetes_job_v1.fernet_key,
  ]
}

# OpenMetadata encrypts the credentials it stores (a stage's Superset service
# connection password) with a Fernet key, and the chart's default is public. The key is created
# in-cluster, only if missing, so Terraform never holds it (#181,
# docs/architecture/identity/identity-credentials.md) and a redeploy does not rotate it:
# rotating would make every stored credential undecryptable. A Fernet key is 32
# random bytes, url-safe base64 encoded.
locals {
  fernet_secret = "${var.release_name}-fernet-key"
  fernet_script = <<-SH
    # `create` is the only Secret verb the bootstrap Role grants without a name
    # (ADR 0017), so an existing Secret is detected by the create failing.
    if out="$(kubectl create secret generic "${local.fernet_secret}" -n "$NAMESPACE" \
      --from-literal=fernet-key="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_')" 2>&1)"; then
      echo "Created Secret ${local.fernet_secret}"
    # kubectl wraps the API error as `failed to create secret secrets "..." already exists`, without the reason.
    elif echo "$out" | grep -q "already exists"; then
      echo "Secret ${local.fernet_secret} exists; keeping it"
    else
      echo "$out" >&2
      exit 1
    fi
  SH
}

resource "kubernetes_job_v1" "fernet_key" {
  metadata {
    name      = "openmetadata-fernet-key-${substr(sha256("${local.fernet_script}${var.bootstrap_job_image}"), 0, 10)}"
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        labels = merge(local.labels, { "openlakeforge.io/job" = "openmetadata-fernet-key" })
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
          name    = "fernet-key"
          image   = var.bootstrap_job_image
          command = ["/bin/sh", "-ec"]
          args    = [local.fernet_script]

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
