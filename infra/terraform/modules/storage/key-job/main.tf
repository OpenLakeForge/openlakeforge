# The Kubernetes side of an S3 store whose keys are minted by a provider API: one Job
# that mints a key only when no Secret holds one for the identity and writes it straight
# into the Secrets, so Terraform never holds a key (ADR 0014). The provider's own calls
# arrive as a shell fragment (`provider_script`); this module is generic over it.
terraform {
  required_providers {
    kubernetes = {
      source = "hashicorp/kubernetes"
    }
  }
}

locals {
  # Every namespace that receives a Secret, with the names the Job may read there.
  credential_secret_names = {
    for namespace in distinct(flatten([for identity in var.identities : identity.namespaces])) : namespace => [
      for identity in var.identities : identity.secret if contains(identity.namespaces, namespace)
    ]
  }

  credentials_script = templatefile("${path.module}/templates/keys.sh.tftpl", {
    provider_script = var.provider_script
    identities      = jsonencode(var.identities)
  })
}

resource "kubernetes_service_account_v1" "credentials" {
  metadata {
    name      = "${var.release_name}-credentials"
    namespace = var.job_namespace
    labels    = var.labels
  }
}

# `create` cannot be limited by resourceNames, so it covers every Secret in the
# namespace (ADR 0017 exception E1); reading and deleting, which replaces a Secret
# minted for an owner since replaced, are limited to the Secrets this Job owns there.
resource "kubernetes_role_v1" "credentials" {
  for_each = local.credential_secret_names

  metadata {
    name      = "${var.release_name}-credentials"
    namespace = each.key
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
    resource_names = each.value
    verbs          = ["get", "delete"]
  }
}

resource "kubernetes_role_binding_v1" "credentials" {
  for_each = kubernetes_role_v1.credentials

  metadata {
    name      = each.value.metadata[0].name
    namespace = each.key
    labels    = var.labels
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = each.value.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.credentials.metadata[0].name
    namespace = var.job_namespace
  }
}

resource "kubernetes_job_v1" "credentials" {
  lifecycle {
    # The script holds the identities in single quotes, so an apostrophe in any of them would end the quote.
    precondition {
      condition     = !strcontains(jsonencode([for identity in var.identities : [identity.name, identity.owner, identity.secret, identity.namespaces]]), "'")
      error_message = "No identity value (name, owner, Secret name, namespace) may contain an apostrophe."
    }
  }

  metadata {
    name      = "${var.release_name}-credentials-${substr(sha256("${local.credentials_script}${var.image}"), 0, 10)}"
    namespace = var.job_namespace
    labels    = var.labels
  }

  spec {
    backoff_limit = 3
    # shortcut: a pod evicted mid-mint can overlap its replacement (provider 2.38 has no pod_replacement_policy), upgrade the provider to close it.

    template {
      metadata {
        labels = merge(var.labels, {
          "openlakeforge.io/job"       = var.job_label
          "openlakeforge.io/readiness" = "required"
        })
      }

      spec {
        restart_policy       = "Never"
        service_account_name = kubernetes_service_account_v1.credentials.metadata[0].name

        container {
          name    = "credentials"
          image   = var.image
          command = ["/bin/sh", "-ec"]
          args    = [local.credentials_script]

          dynamic "env" {
            for_each = var.env
            content {
              name = env.value.name
              value_from {
                secret_key_ref {
                  name = env.value.secret_name
                  key  = env.value.secret_key
                }
              }
            }
          }

          resources {
            requests = var.resources.requests

            limits = var.resources.limits
          }
        }
      }
    }
  }

  wait_for_completion = true

  timeouts {
    create = var.timeout
    update = var.timeout
  }

  depends_on = [kubernetes_role_binding_v1.credentials]
}
