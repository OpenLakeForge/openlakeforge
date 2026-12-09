# The S3 keys are created in-cluster, only if missing, so Terraform never
# generates one (#400, docs/architecture/identity/identity-credentials.md).
# Redeploy reuses them; rotation is deleting a Secret and replacing this Job.
#
# The same Job builds the gateway's auth config from those Secrets, so Terraform
# passes only identity data: names, Secret references and bucket grants. SeaweedFS
# reads the config at startup, so keeping every identity in one config, rather
# than minting credentials only in Kubernetes, makes a stage Secret incapable of
# authenticating as a different stage.
#
# Who exists and what each may do is the shared identities module's rows, the
# same ones the cloud stores read; this file translates a row into SeaweedFS's
# action strings.
locals {
  auth_secret_name = "${var.release_name}-s3-auth"

  platform_row     = one([for row in module.identities.rows : row if row.admin])
  admin_namespaces = local.platform_row.namespaces

  # A prefix grant ends in `*`. SeaweedFS 4.54 matches an action with
  # wildcard.MatchesWildcard, where `*` also matches `/`, so the rows' prefixes
  # end in `/` and `activations/dev/` never reaches a stage named `dev2`. A
  # whole-bucket grant names the bucket alone.
  auth_identities = [
    for row in module.identities.rows : {
      name       = row.name
      secret     = row.secret
      namespaces = row.namespaces
      actions = row.admin ? ["Admin"] : flatten([
        for grant in row.grants : [
          for verb in grant.verbs : grant.prefix == "" ? "${verb}:${grant.bucket}" : "${verb}:${grant.bucket}/${grant.prefix}*"
        ]
      ])
    }
  ]

  # Every namespace that receives a Secret, with the names it may read.
  credential_secret_names = {
    for namespace in distinct(flatten([for row in module.identities.rows : row.namespaces])) : namespace => concat(
      [for row in module.identities.rows : row.secret if contains(row.namespaces, namespace)],
      namespace == var.namespace ? [local.auth_secret_name] : [],
    )
  }

  # Polaris vends table-scoped credentials by assuming this role through the
  # gateway's STS, with a session policy naming the table (ADR 0019). Every
  # identity lives in SeaweedFS's one default account, so the trust policy names
  # the platform identity Polaris signs its storage calls with.
  sts_role_arn = "arn:aws:iam::000000000000:role/polaris-vending"
  vending_buckets = length(var.stage_credentials) > 0 ? distinct(flatten([
    for stage in values(var.stage_credentials) : [stage.bronze_bucket_name, stage.silver_bucket_name, stage.gold_bucket_name]
  ])) : var.bucket_names

  # The gateway's advanced IAM file, less the STS signing key the Job adds. A
  # request signed with a session token is allowed only where the role's policy
  # and the session policy both allow it; a request with a static key keeps the
  # identity's actions above.
  iam_config = {
    sts = {
      tokenDuration    = "15m"
      maxSessionLength = "1h"
      issuer           = "seaweedfs-sts"
    }
    policy = {
      defaultEffect = "Deny"
      storeType     = "memory"
    }
    policies = [{
      name = "polaris-vending"
      document = {
        Version = "2012-10-17"
        Statement = [{
          Effect   = "Allow"
          Action   = ["s3:*"]
          Resource = flatten([for bucket in local.vending_buckets : ["arn:aws:s3:::${bucket}", "arn:aws:s3:::${bucket}/*"]])
        }]
      }
    }]
    roles = [{
      roleName         = "polaris-vending"
      roleArn          = local.sts_role_arn
      attachedPolicies = ["polaris-vending"]
      trustPolicy = {
        Version = "2012-10-17"
        Statement = [{
          Effect    = "Allow"
          Principal = { AWS = "arn:aws:iam::000000000000:user/${local.platform_row.name}" }
          Action    = ["sts:AssumeRole"]
        }]
      }
    }]
  }

  credentials_script = templatefile("${path.module}/templates/credentials.sh.tftpl", {
    admin_secret     = local.platform_row.secret
    admin_namespaces = join(" ", local.admin_namespaces)
    namespace        = var.namespace
    auth_secret      = local.auth_secret_name
    s3_deployment    = local.s3_service_name
    identities       = jsonencode(local.auth_identities)
    scoped_pairs     = join(" ", [for row in module.identities.rows : "${row.secret}=${join(",", row.namespaces)}" if !row.admin])
    iam_config       = jsonencode(local.iam_config)
  })
}

module "identities" {
  source = "../identities"

  namespace                      = var.namespace
  workload_namespaces            = var.workload_namespaces
  credentials_secret_name        = var.credentials_secret_name
  bucket_names                   = var.bucket_names
  stage_credentials              = var.stage_credentials
  log_reader_credentials         = var.log_reader_credentials
  quality_reader_credentials     = var.quality_reader_credentials
  quality_sync_credentials       = var.quality_sync_credentials
  audit_writer_credentials       = var.audit_writer_credentials
  log_collector_credentials      = var.log_collector_credentials
  alerts_credentials             = var.alerts_credentials
  alert_state_reader_credentials = var.alert_state_reader_credentials
  files_credentials              = var.files_credentials
}

# Earlier releases generated the keys in Terraform. The Secrets stay in the
# cluster and the Job keeps them, so the upgrade rotates nothing. Drop the
# blocks once every environment has applied past this change.
removed {
  from = random_id.s3_access_key
  lifecycle {
    destroy = false
  }
}

removed {
  from = random_password.s3_secret_key
  lifecycle {
    destroy = false
  }
}

removed {
  from = random_id.stage_s3_access_key
  lifecycle {
    destroy = false
  }
}

removed {
  from = random_password.stage_s3_secret_key
  lifecycle {
    destroy = false
  }
}

removed {
  from = kubernetes_secret_v1.s3_credentials
  lifecycle {
    destroy = false
  }
}

removed {
  from = kubernetes_secret_v1.stage_s3_credentials
  lifecycle {
    destroy = false
  }
}

removed {
  from = kubernetes_secret_v1.s3_auth_config
  lifecycle {
    destroy = false
  }
}

resource "kubernetes_service_account_v1" "credentials" {
  metadata {
    name      = "${var.release_name}-credentials"
    namespace = var.namespace
    labels    = local.labels
  }
}

# `create` cannot be limited by resourceNames, so it covers every Secret in the
# namespace (ADR 0017 exception E1); reading is limited to the Secrets this Job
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
    verbs          = ["get"]
  }
  # The auth config and the gateway's config-hash annotation live in the
  # module's own namespace.
  dynamic "rule" {
    for_each = each.key == var.namespace ? [1] : []
    content {
      api_groups     = [""]
      resources      = ["secrets"]
      resource_names = [local.auth_secret_name]
      verbs          = ["patch"]
    }
  }
  dynamic "rule" {
    for_each = each.key == var.namespace ? [1] : []
    content {
      api_groups     = ["apps"]
      resources      = ["deployments"]
      resource_names = [local.s3_service_name]
      verbs          = ["get", "patch"]
    }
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
    namespace = var.namespace
  }
}

resource "kubernetes_job_v1" "credentials" {
  metadata {
    name      = "${var.release_name}-credentials-${substr(sha256("${local.credentials_script}${var.bootstrap_job_image}"), 0, 10)}"
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        labels = merge(local.labels, {
          "openlakeforge.io/job"       = "seaweedfs-credentials"
          "openlakeforge.io/readiness" = "required"
        })
      }

      spec {
        restart_policy       = "Never"
        service_account_name = kubernetes_service_account_v1.credentials.metadata[0].name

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
          name    = "credentials"
          image   = var.bootstrap_job_image
          command = ["/bin/sh", "-ec"]
          args    = [local.credentials_script]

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

  depends_on = [kubernetes_role_binding_v1.credentials]
}
