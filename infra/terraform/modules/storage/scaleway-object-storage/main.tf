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

  all_actions = ["Read", "Write", "List"]

  platform_namespaces = distinct(concat([var.namespace], var.workload_namespaces))

  # Same identities and grants as the SeaweedFS module (storage/seaweedfs/credentials.tf),
  # one grant per bucket and key prefix. A prefix ends in `/` (variable validation), so the
  # `*` appended to it stays under it; an empty prefix is the whole bucket.
  identities = concat(
    # The page's `Admin` is object access to every bucket here, not bucket-policy
    # management, so the key Polaris holds cannot widen its own grant.
    [{
      name       = "openlakeforge-platform"
      secret     = var.credentials_secret_name
      namespaces = local.platform_namespaces
      grants     = [for bucket in var.bucket_names : { bucket = bucket, prefix = "", verbs = local.all_actions }]
    }],
    [for stage, binding in var.stage_credentials : {
      name       = "openlakeforge-${stage}"
      secret     = binding.credentials_secret_name
      namespaces = distinct(concat([binding.namespace], binding.extra_namespaces))
      # Bronze/Silver/Gold are stage-exclusive buckets. The ops bucket is shared
      # by every stage's activation artifacts, so the grant stops at the stage's
      # own prefix; the trailing slash keeps `dev` from reaching `dev2`.
      grants = concat(
        [for bucket in [binding.bronze_bucket_name, binding.silver_bucket_name, binding.gold_bucket_name] : { bucket = bucket, prefix = "", verbs = local.all_actions }],
        [{ bucket = binding.ops_bucket_name, prefix = "activations/${stage}/", verbs = local.all_actions }],
      )
    }],
    var.log_reader_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-logs"
      secret     = var.log_reader_credentials.credentials_secret_name
      namespaces = [var.log_reader_credentials.namespace]
      grants     = [for prefix in var.log_reader_credentials.prefixes : { bucket = var.log_reader_credentials.ops_bucket_name, prefix = prefix, verbs = ["Read", "List"] }]
    }],
    [for stage, reader in var.quality_reader_credentials : {
      name       = "openlakeforge-platform-api-quality-${stage}"
      secret     = reader.credentials_secret_name
      namespaces = [reader.namespace]
      grants     = [{ bucket = reader.ops_bucket_name, prefix = "activations/${stage}/run-artifacts/quality/", verbs = ["Read", "List"] }]
    }],
    [for stage, writer in var.quality_sync_credentials : {
      name       = "openlakeforge-quality-sync-${stage}"
      secret     = writer.credentials_secret_name
      namespaces = [writer.namespace]
      grants = [
        { bucket = writer.ops_bucket_name, prefix = "activations/${stage}/run-artifacts/quality/", verbs = ["Read", "List"] },
        { bucket = writer.ops_bucket_name, prefix = "activations/${stage}/quality-sync/", verbs = local.all_actions },
      ]
    }],
    var.alert_state_reader_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-alerts"
      secret     = var.alert_state_reader_credentials.credentials_secret_name
      namespaces = [var.alert_state_reader_credentials.namespace]
      grants     = [{ bucket = var.alert_state_reader_credentials.ops_bucket_name, prefix = var.alert_state_reader_credentials.prefix, verbs = ["Read", "List"] }]
    }],
    var.audit_writer_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-audit"
      secret     = var.audit_writer_credentials.credentials_secret_name
      namespaces = [var.audit_writer_credentials.namespace]
      grants     = [{ bucket = var.audit_writer_credentials.ops_bucket_name, prefix = var.audit_writer_credentials.prefix, verbs = ["Write"] }]
    }],
    var.log_collector_credentials == null ? [] : [{
      name       = "openlakeforge-log-collector"
      secret     = var.log_collector_credentials.credentials_secret_name
      namespaces = [var.log_collector_credentials.namespace]
      grants     = [for prefix in var.log_collector_credentials.prefixes : { bucket = var.log_collector_credentials.ops_bucket_name, prefix = prefix, verbs = ["Write"] }]
    }],
    var.files_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-files"
      secret     = var.files_credentials.credentials_secret_name
      namespaces = [var.files_credentials.namespace]
      grants     = [for bucket in var.files_credentials.bucket_names : { bucket = bucket, prefix = "", verbs = local.all_actions }]
    }],
    var.alerts_credentials == null ? [] : [{
      name       = "openlakeforge-alerts"
      secret     = var.alerts_credentials.credentials_secret_name
      namespaces = [var.alerts_credentials.namespace]
      grants = concat(
        [{ bucket = var.alerts_credentials.ops_bucket_name, prefix = var.alerts_credentials.prefix, verbs = local.all_actions }],
        [for prefix in var.alerts_credentials.quality_prefixes : { bucket = var.alerts_credentials.ops_bucket_name, prefix = prefix, verbs = ["Read", "List"] }],
        # The alert policy (ADR 0023, decision 10): each stage's pointer and activation records and the frozen
        # revisions, Read only. The ACTIVE.json prefix has no trailing slash so the `*` matches the object itself.
        flatten([
          for stage in var.alerts_credentials.policy_stages : [
            { bucket = var.alerts_credentials.ops_bucket_name, prefix = "activations/${stage}/ACTIVE.json", verbs = ["Read"] },
            { bucket = var.alerts_credentials.ops_bucket_name, prefix = "activations/${stage}/revisions/", verbs = ["Read"] },
          ]
        ]),
        length(var.alerts_credentials.policy_stages) == 0 ? [] : [{ bucket = var.alerts_credentials.ops_bucket_name, prefix = "project/revisions/", verbs = ["Read"] }],
      )
    }],
  )

  identities_by_name = { for identity in local.identities : identity.name => identity }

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

  granted_buckets = toset(flatten([for identity in local.identities : [for grant in identity.grants : grant.bucket]]))

  # A listing is granted on the bucket, and a prefix-scoped row narrows it with an `s3:prefix` condition, one pattern
  # per granted prefix. Verified live (2026-12-07): `Resource = ["<bucket>/prefix/*"]` is rejected by PutBucketPolicy
  # (MalformedPolicy), and the condition allows `Prefix="allowed/"` while denying no prefix and `Prefix="other/"`.
  listed_prefixes = {
    for identity in local.identities : identity.name => {
      for bucket in var.bucket_names : bucket => distinct([
        for grant in identity.grants : "${grant.prefix}*" if grant.bucket == bucket && contains(grant.verbs, "List")
      ])
    }
  }

  # Per bucket, the statements of every identity that has a grant on it. Resources are bucket names, which is how
  # Scaleway writes them.
  bucket_statements = {
    for bucket in var.bucket_names : bucket => flatten([
      for identity in local.identities : concat(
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
