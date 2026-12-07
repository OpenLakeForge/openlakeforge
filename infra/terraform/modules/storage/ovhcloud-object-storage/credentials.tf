# The buckets and the keys are made in the cluster, only if missing, so Terraform never holds one (ADR 0014). Redeploy
# reuses the keys; rotation is deleting a Secret and replacing this Job. The Job never deletes a bucket, a user or a key.
#
# It authenticates to the OVHcloud API with the operator's IAM service account, read from a Secret by reference
# (`api_credentials_secret_name`, in `job_namespace`, where the Job runs: a Secret reference cannot cross namespaces). The account needs, on
# the project, `publicCloudProject:apiovh:user/get`, `user/create`, `user/policy/create`,
# `user/s3Credentials/create` and `user/s3Credentials/get` (docs/reference/storage-identities.md).
locals {
  # Every namespace that receives a Secret, with the names it may read.
  credential_secret_names = {
    for namespace in distinct(flatten([for identity in local.identities : identity.namespaces])) : namespace => distinct([
      for identity in local.identities : identity.secret if contains(identity.namespaces, namespace)
    ])
  }

  credentials_script = templatefile("${path.module}/templates/credentials.sh.tftpl", {
    service_name = var.service_name
    api_base     = var.api_base_url
    token_url    = var.api_token_url
    region       = var.region
    endpoint     = local.endpoint
    buckets      = join(" ", var.bucket_names)
    identities   = jsonencode(local.identities)
  })
}

resource "kubernetes_service_account_v1" "credentials" {
  metadata {
    name      = "${var.release_name}-credentials"
    namespace = var.job_namespace
    labels    = local.labels
  }
}

# `create` cannot be limited by resourceNames, so it covers every Secret in the namespace (ADR 0017 exception E1);
# reading is limited to the Secrets this Job owns there.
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
    verbs          = ["get"]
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
    namespace = var.job_namespace
  }
}

resource "kubernetes_job_v1" "credentials" {
  lifecycle {
    # The script holds the identities in single quotes, so an apostrophe in any of them would end the quote.
    precondition {
      condition     = !strcontains(jsonencode(local.identities), "'")
      error_message = "No identity value (prefix, Secret name, deployment name) may contain an apostrophe."
    }
  }

  metadata {
    name      = "${var.release_name}-credentials-${substr(sha256("${local.credentials_script}${var.bootstrap_job_image}"), 0, 10)}"
    namespace = var.job_namespace
    labels    = local.labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        labels = merge(local.labels, {
          "openlakeforge.io/job"       = "ovhcloud-object-storage-credentials"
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
            name = "OVH_CLIENT_ID"
            value_from {
              secret_key_ref {
                name = var.api_credentials_secret_name
                key  = "OVH_CLIENT_ID"
              }
            }
          }
          env {
            name = "OVH_CLIENT_SECRET"
            value_from {
              secret_key_ref {
                name = var.api_credentials_secret_name
                key  = "OVH_CLIENT_SECRET"
              }
            }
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
        }
      }
    }
  }

  wait_for_completion = true

  timeouts {
    create = "10m"
    update = "10m"
  }

  depends_on = [kubernetes_role_binding_v1.credentials]
}
