terraform {
  required_providers {
    scaleway = {
      source  = "scaleway/scaleway"
      version = "~> 2.94"
    }
    kubernetes = {
      source = "hashicorp/kubernetes"
    }
  }
}

# Terraform owns everything on Scaleway that holds no secret: the buckets, one IAM
# application per identity and the bucket policies that say what each may do. The
# API keys are the only secret, so the in-cluster Job in credentials.tf mints them
# and no key value enters state, outputs or the contract (ADR 0014).
#
# Verified live (2026-12-07): an application needs both. Without an IAM policy a
# bucket policy alone gives it AccessDenied. The IAM policy is project-wide, so on a
# bucket with no policy the application could do everything its permission sets
# allow; once a bucket has a policy, that policy scopes access to the prefixes it
# names. So every bucket this module creates carries a policy, and the permission
# sets below are the ceiling, never the scope.
locals {
  labels = {
    "app.kubernetes.io/name"       = "scaleway-object-storage"
    "app.kubernetes.io/managed-by" = "terraform"
    "openlakeforge.io/component"   = "storage"
  }

  # The rows (identity, Secret, namespaces, grants) come from the identity module the OVHcloud store reads too; the
  # resources below turn each into an IAM application, an IAM policy and bucket policy statements. A prefix ends in
  # `/` (variable validation), so the `*` appended to it stays under it; an empty prefix is the whole bucket.
  identities_by_name = { for identity in module.identities.rows : identity.name => identity }

  # Write includes delete, as it does on SeaweedFS: Iceberg maintenance and dbt rebuilds remove objects.
  object_actions = {
    Read  = ["s3:GetObject"]
    Write = ["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload"]
  }

  # The ceiling of each identity's IAM policy, from the verbs of its rows: delete only where Write is
  # granted (it includes delete, as on SeaweedFS), nothing but read for a read-only row.
  permission_sets = {
    for name, identity in local.identities_by_name : name => concat(
      ["ObjectStorageBucketsRead"],
      anytrue([for grant in identity.grants : contains(grant.verbs, "Read")]) ? ["ObjectStorageObjectsRead"] : [],
      anytrue([for grant in identity.grants : contains(grant.verbs, "Write")]) ? ["ObjectStorageObjectsWrite", "ObjectStorageObjectsDelete"] : [],
    )
  }

  granted_buckets = toset(flatten([for identity in module.identities.rows : [for grant in identity.grants : grant.bucket]]))

  # A listing is granted on the bucket, and a prefix-scoped row narrows it with an `s3:prefix` condition, one pattern
  # per granted prefix. Verified live (2026-12-07): `Resource = ["<bucket>/prefix/*"]` is rejected by PutBucketPolicy
  # (MalformedPolicy), and the condition allows `Prefix="allowed/"` while denying no prefix and `Prefix="other/"`.
  listed_prefixes = {
    for identity in module.identities.rows : identity.name => {
      for bucket in var.bucket_names : bucket => distinct([
        for grant in identity.grants : "${grant.prefix}*" if grant.bucket == bucket && contains(grant.verbs, "List")
      ])
    }
  }

  # Per bucket, the statements of every identity that has a grant on it. Resources are bucket names, which is how
  # Scaleway writes them.
  bucket_statements = {
    for bucket in var.bucket_names : bucket => flatten([
      for identity in module.identities.rows : concat(
        [
          for grant in identity.grants : {
            Effect    = "Allow"
            Principal = { SCW = ["application_id:${scaleway_iam_application.this[identity.name].id}"] }
            Action    = distinct(flatten([for verb in grant.verbs : lookup(local.object_actions, verb, [])]))
            Resource  = ["${bucket}/${grant.prefix}*"]
          } if grant.bucket == bucket && length(setintersection(grant.verbs, ["Read", "Write"])) > 0
        ],
        [
          for _ in [1] : {
            Effect    = "Allow"
            Principal = { SCW = ["application_id:${scaleway_iam_application.this[identity.name].id}"] }
            Action    = ["s3:ListBucket"]
            Resource  = [bucket]
          } if anytrue([for grant in identity.grants : grant.bucket == bucket && grant.prefix == "" && contains(grant.verbs, "List")])
        ],
        [
          for _ in [1] : {
            Effect    = "Allow"
            Principal = { SCW = ["application_id:${scaleway_iam_application.this[identity.name].id}"] }
            Action    = ["s3:ListBucket"]
            Resource  = [bucket]
            Condition = { StringLike = { "s3:prefix" = local.listed_prefixes[identity.name][bucket] } }
          } if length(local.listed_prefixes[identity.name][bucket]) > 0 && !anytrue([for grant in identity.grants : grant.bucket == bucket && grant.prefix == "" && contains(grant.verbs, "List")])
        ],
      )
    ])
  }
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

resource "scaleway_object_bucket" "this" {
  for_each = toset(var.bucket_names)

  name          = each.key
  region        = var.region
  project_id    = var.project_id
  force_destroy = var.force_destroy
}

# Application names are unique in the organization, so the deployment name leads.
resource "scaleway_iam_application" "this" {
  for_each = local.identities_by_name

  name        = "${var.deployment_name}-${each.key}"
  description = "OpenLakeForge S3 identity ${each.key}; its key is minted in the cluster"
}

resource "scaleway_iam_policy" "this" {
  for_each = local.identities_by_name

  name           = "${var.deployment_name}-${each.key}"
  description    = "Object Storage permission sets of ${each.key}; the bucket policies scope them"
  application_id = scaleway_iam_application.this[each.key].id

  rule {
    project_ids          = [var.project_id]
    permission_set_names = local.permission_sets[each.key]
  }
}

# A Scaleway bucket policy denies every principal it does not list, the operator's own key
# included, and with it Terraform's next plan or destroy. So each policy opens with a full
# grant to admin_principal.
resource "scaleway_object_bucket_policy" "this" {
  for_each = scaleway_object_bucket.this

  bucket     = each.value.name
  region     = var.region
  project_id = var.project_id
  policy = jsonencode({
    Version = "2023-04-17"
    Statement = concat(
      [{
        Effect    = "Allow"
        Principal = { SCW = [var.admin_principal] }
        Action    = ["s3:*"]
        Resource  = [each.key, "${each.key}/*"]
      }],
      local.bucket_statements[each.key],
    )
  })

  lifecycle {
    precondition {
      condition     = length(setsubtract(local.granted_buckets, toset(var.bucket_names))) == 0
      error_message = "An identity is granted a bucket that bucket_names does not create: ${join(", ", setsubtract(local.granted_buckets, toset(var.bucket_names)))}."
    }
  }
}
