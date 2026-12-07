# The API keys are minted in-cluster, only if missing, so Terraform never holds one
# (ADR 0014: secrets an adapter generates never enter state, outputs or the contract).
# Scaleway returns a key's secret once, at creation, so the Job writes it straight
# into the Kubernetes Secrets. Redeploy reuses them; rotation is deleting a Secret
# and replacing this Job.
#
# The operator's own key reaches the Job as a Secret reference, never as a value.
locals {
  job_namespace = coalesce(var.operator_secret_namespace, var.namespace)

  # Every namespace that receives a Secret, with the names the Job may read there.
  credential_secret_names = {
    for namespace in distinct(flatten([for identity in module.identities.rows : identity.namespaces])) : namespace => [
      for identity in module.identities.rows : identity.secret if contains(identity.namespaces, namespace)
    ]
  }

  credentials_script = templatefile("${path.module}/templates/keys.sh.tftpl", {
    project_id      = var.project_id
    organization_id = var.organization_id
    identities = jsonencode([
      for identity in module.identities.rows : {
        name           = identity.name
        application_id = scaleway_iam_application.this[identity.name].id
        secret         = identity.secret
        namespaces     = identity.namespaces
      }
    ])
  })
}

resource "kubernetes_service_account_v1" "credentials" {
  metadata {
    name      = "${var.release_name}-credentials"
    namespace = local.job_namespace
    labels    = local.labels
  }
}

# `create` cannot be limited by resourceNames, so it covers every Secret in the
# namespace (ADR 0017 exception E1); reading and deleting, which replaces a Secret
# minted for an application since replaced, are limited to the Secrets this Job
# owns there.
resource "kubernetes_role_v1" "credentials" {
  for_each = local.credential_secret_names

  metadata {
    name      = "${var.release_name}-credentials"
    namespace = each.key
    labels    = local.labels
  }
  rule {
    api_groups = [""]
    resources  = ["secrets"]
    verbs      = ["create"]
  }
  rule {
    api_groups     = [""]
    resources      = ["secrets"]
    resource_names = each.value
    verbs          = ["get", "delete"]
  }
}

resource "kubernetes_role_binding_v1" "credentials" {
  for_each = kubernetes_role_v1.credentials

  metadata {
    name      = each.value.metadata[0].name
    namespace = each.key
    labels    = local.labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = each.value.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.credentials.metadata[0].name
    namespace = local.job_namespace
  }
}

resource "kubernetes_job_v1" "credentials" {
  metadata {
    name      = "${var.release_name}-credentials-${substr(sha256("${local.credentials_script}${var.bootstrap_job_image}"), 0, 10)}"
    namespace = local.job_namespace
    labels    = local.labels
  }

  spec {
    backoff_limit = 3
    # shortcut: a pod evicted mid-mint can overlap its replacement (provider 2.38 has no pod_replacement_policy), upgrade the provider to close it.

    template {
      metadata {
        labels = merge(local.labels, {
          "openlakeforge.io/job"       = "scaleway-object-storage-credentials"
          "openlakeforge.io/readiness" = "required"
        })
      }

      spec {
        restart_policy       = "Never"
        service_account_name = kubernetes_service_account_v1.credentials.metadata[0].name

        container {
          name    = "credentials"
          image   = var.bootstrap_job_image
          command = ["/bin/sh", "-ec"]
          args    = [local.credentials_script]

          env {
            name = "SCW_SECRET_KEY"
            value_from {
              secret_key_ref {
                name = var.operator_secret_name
                key  = var.operator_secret_key_key
              }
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

  depends_on = [kubernetes_role_binding_v1.credentials]
}
