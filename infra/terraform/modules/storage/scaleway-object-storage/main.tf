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

  # The rows (identity, Secret, namespaces, grants) are those of modules/storage/identities, computed by the root; the
  # resources below turn each into an IAM application, an IAM policy and bucket policy statements. A prefix ends in
  # `/` (variable validation), so the `*` appended to it stays under it; an empty prefix is the whole bucket.
  identities_by_name = { for identity in var.identities.rows : identity.name => identity }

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

  granted_buckets = toset(flatten([for identity in var.identities.rows : [for grant in identity.grants : grant.bucket]]))

  # A listing is granted on the bucket, and a prefix-scoped row narrows it with an `s3:prefix` condition, one pattern
  # per granted prefix. Verified live (2026-12-07): `Resource = ["<bucket>/prefix/*"]` is rejected by PutBucketPolicy
  # (MalformedPolicy), and the condition allows `Prefix="allowed/"` while denying no prefix and `Prefix="other/"`.
  # The quality reconciler lists its stage's whole ops prefix instead of its two prefixes in it, so its listing is the
  # stage key's statement (#1947). It reads more object names of its own stage; its object grants stay narrow.
  quality_sync_prefix = "openlakeforge-quality-sync-"
  listed_prefixes = {
    for identity in var.identities.rows : identity.name => {
      for bucket in var.bucket_names : bucket => distinct([
        for grant in identity.grants :
        startswith(identity.name, local.quality_sync_prefix) ? "activations/${trimprefix(identity.name, local.quality_sync_prefix)}/*" : "${grant.prefix}*"
        if grant.bucket == bucket && contains(grant.verbs, "List")
      ])
    }
  }

  # A Scaleway bucket policy holds at most 10 statements and has no `...IfExists` condition, so a prefix-scoped
  # listing needs a statement of its own (#1947). Besides the reconciler's listing above, three rules keep the count
  # down, and none widens what a pod reaches:
  # - an identity's grants with the same verbs share one statement, over all their prefixes;
  # - a whole-bucket grant is one statement for its objects and its listing;
  # - where a workload holds a whole bucket (the platform API's files key holds ops), its other keys that have a grant
  #   on that bucket join that statement instead of their narrower ones: the pod already holds the wider key. Each
  #   key's IAM permission sets still cap it, so a read-only key stays read-only.
  # Statements that then differ only by principal are one statement.
  full_verbs = ["List", "Read", "Write"]
  full_grant_buckets = {
    for identity in var.identities.rows : identity.name => toset([
      for grant in identity.grants : grant.bucket if grant.prefix == "" && length(setsubtract(local.full_verbs, grant.verbs)) == 0
    ])
  }
  workload_full_buckets = {
    for identity in var.identities.rows : identity.workload => local.full_grant_buckets[identity.name]...
  }

  # Each identity's statements on each bucket it has a grant on, as a body (actions, resources, condition) and its
  # principal; `body` is JSON so that statements with the same body group below.
  identity_statements = flatten([
    for identity in var.identities.rows : [
      # Only buckets this module creates: a grant on another is refused by the precondition below.
      for bucket in distinct([for grant in identity.grants : grant.bucket if contains(var.bucket_names, grant.bucket)]) : (
        contains(flatten([for buckets in local.workload_full_buckets[identity.workload] : tolist(buckets)]), bucket)
        ? [{
          bucket    = bucket
          principal = "application_id:${scaleway_iam_application.this[identity.name].id}"
          body = jsonencode({
            Action   = concat(local.object_actions.Read, local.object_actions.Write, ["s3:ListBucket"])
            Resource = [bucket, "${bucket}/*"]
          })
        }]
        : concat(
          [
            for actions, resources in {
              for grant in identity.grants : jsonencode(distinct(flatten([for verb in sort(grant.verbs) : lookup(local.object_actions, verb, [])]))) => "${bucket}/${grant.prefix}*"...
              if grant.bucket == bucket && length(setintersection(grant.verbs, ["Read", "Write"])) > 0
              } : {
              bucket    = bucket
              principal = "application_id:${scaleway_iam_application.this[identity.name].id}"
              body      = jsonencode({ Action = jsondecode(actions), Resource = sort(distinct(resources)) })
            }
          ],
          [
            for _ in [1] : {
              bucket    = bucket
              principal = "application_id:${scaleway_iam_application.this[identity.name].id}"
              body = jsonencode({
                Action    = ["s3:ListBucket"]
                Resource  = [bucket]
                Condition = { StringLike = { "s3:prefix" = sort(local.listed_prefixes[identity.name][bucket]) } }
              })
            } if length(local.listed_prefixes[identity.name][bucket]) > 0
          ],
        )
      )
    ]
  ])

  # Per bucket, one statement per body, granted to every principal that has it. Resources are bucket names, which is
  # how Scaleway writes them.
  bucket_statements = {
    for bucket in var.bucket_names : bucket => [
      for body, principals in {
        for statement in local.identity_statements : statement.body => statement.principal... if statement.bucket == bucket
      } : merge({ Effect = "Allow", Principal = { SCW = sort(distinct(principals)) } }, jsondecode(body))
    ]
  }
}

resource "scaleway_object_bucket" "this" {
  for_each = toset(var.bucket_names)

  name          = each.key
  region        = var.region
  project_id    = var.project_id
  force_destroy = var.force_destroy
  tags          = var.tags

  # A killed writer's unfinished upload is billed until aborted. No prefix: it removes no object.
  lifecycle_rule {
    id      = "abort-unfinished-uploads"
    enabled = true

    abort_incomplete_multipart_upload_days = 7
  }

  dynamic "lifecycle_rule" {
    for_each = try(var.object_retention.bucket, null) == each.key ? var.object_retention.days_by_prefix : {}

    content {
      id      = "expire-${lifecycle_rule.key}"
      prefix  = lifecycle_rule.key
      enabled = true

      expiration {
        days = lifecycle_rule.value
      }
    }
  }
}

# Application names are unique in the organization, so the deployment name leads.
resource "scaleway_iam_application" "this" {
  for_each = local.identities_by_name

  name        = "${var.deployment_name}-${each.key}"
  description = "OpenLakeForge S3 identity ${each.key}; its key is minted in the cluster"
  tags        = [for key, value in var.tags : "${key}=${value}"]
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
    # Scaleway's own limit, refused only at apply time; the per-stage ops buckets that would lift it are #1947.
    precondition {
      condition     = length(local.bucket_statements[each.key]) + 1 <= 10
      error_message = "The ${each.key} bucket policy needs ${length(local.bucket_statements[each.key]) + 1} statements, and Scaleway accepts at most 10 (#1947). Enable fewer stages, or no alert receivers, on this store."
    }
    precondition {
      condition     = length(setsubtract(local.granted_buckets, toset(var.bucket_names))) == 0
      error_message = "An identity is granted a bucket that bucket_names does not create: ${join(", ", setsubtract(local.granted_buckets, toset(var.bucket_names)))}."
    }
  }
}
