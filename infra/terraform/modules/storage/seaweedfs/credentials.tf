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
# Who exists and what each may do is the rows of modules/storage/identities, the
# same ones the cloud stores read; this file translates a row into SeaweedFS's
# action strings.
locals {
  auth_secret_name = "${var.release_name}-s3-auth"

  platform_row     = one([for row in var.identities.rows : row if row.admin])
  admin_namespaces = local.platform_row.namespaces

  # A prefix grant ends in `*`. SeaweedFS 4.54 matches an action with
  # wildcard.MatchesWildcard, where `*` also matches `/`, so the rows' prefixes
  # end in `/` and `activations/dev/` never reaches a stage named `dev2`. A
  # whole-bucket grant names the bucket alone.
  auth_identities = [
    for row in var.identities.rows : {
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
    for namespace in distinct(flatten([for row in var.identities.rows : row.namespaces])) : namespace => concat(
      [for row in var.identities.rows : row.secret if contains(row.namespaces, namespace)],
      namespace == var.namespace ? [local.auth_secret_name] : [],
    )
  }

  # Polaris vends table-scoped credentials by assuming this role through the
  # gateway's STS, with a session policy naming the table (ADR 0019). Every
  # identity lives in SeaweedFS's one default account, so the trust policy names
  # the platform identity Polaris signs its storage calls with.
  sts_role_arn = "arn:aws:iam::000000000000:role/polaris-vending"
  # A stage row's whole-bucket grants are its layer buckets.
  stage_row_names = [for stage in keys(var.identities.stage_credentials) : "openlakeforge-${stage}"]
  vending_buckets = length(local.stage_row_names) > 0 ? distinct(flatten([
    for row in var.identities.rows : [for grant in row.grants : grant.bucket if grant.prefix == ""]
    if contains(local.stage_row_names, row.name)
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
    scoped_pairs     = join(" ", [for row in var.identities.rows : "${row.secret}=${join(",", row.namespaces)}" if !row.admin])
    iam_config       = jsonencode(local.iam_config)
  })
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

module "credentials" {
  source = "../../security/secret-job"

  name           = "${var.release_name}-credentials"
  namespace      = var.namespace
  image          = var.bootstrap_job_image
  script         = local.credentials_script
  container_name = "credentials"
  job_label      = "seaweedfs-credentials"
  labels         = local.labels
  # The auth config and the gateway's config-hash annotation live in the module's own namespace.
  roles = {
    for namespace, names in local.credential_secret_names : namespace => {
      namespace    = namespace
      secret_names = names
      extra_rules = [for rule in [
        { api_groups = [""], resources = ["secrets"], resource_names = [local.auth_secret_name], verbs = ["patch"] },
        { api_groups = ["apps"], resources = ["deployments"], resource_names = [local.s3_service_name], verbs = ["get", "patch"] },
      ] : rule if namespace == var.namespace]
    }
  }
}

moved {
  from = kubernetes_service_account_v1.credentials
  to   = module.credentials.kubernetes_service_account_v1.this
}

moved {
  from = kubernetes_role_v1.credentials
  to   = module.credentials.kubernetes_role_v1.this
}

moved {
  from = kubernetes_role_binding_v1.credentials
  to   = module.credentials.kubernetes_role_binding_v1.this
}

moved {
  from = kubernetes_job_v1.credentials
  to   = module.credentials.kubernetes_job_v1.this
}
