# One Public Cloud user per identity row of docs/reference/storage-identities.md, each with an S3 policy that holds
# exactly the row's grants. Only names, Secret references and policies are computed here: the keys are minted by a Job
# in the cluster, so none enters Terraform state (ADR 0014).
#
# The rows are those of modules/storage/identities, which the Scaleway store reads too; this file turns each row's
# grants into an S3 policy.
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

locals {
  # S3 actions a grant stands for. A prefix grant names the object keys under it, and listing is a bucket-level action.
  object_actions = {
    Read  = ["s3:GetObject"]
    Write = ["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
  }

  # One entry per row, grant and verb: `Read` on `ops` with prefix `alerts/` is {access = Read, bucket = ops,
  # objects = ops/alerts/*}. A whole-bucket grant covers every key (`bronze` becomes `bronze/*`) and has an empty
  # `key`, the pattern after the bucket (`activations/dev/*`) that a prefix grant lists under.
  grants = {
    for row in module.identities.rows : row.name => flatten([
      for grant in row.grants : [
        for verb in grant.verbs : {
          access  = verb
          bucket  = grant.bucket
          objects = "${grant.bucket}/${grant.prefix}*"
          key     = grant.prefix == "" ? "" : "${grant.prefix}*"
        }
      ]
    ])
  }

  # The platform identity's grant: every action a client needs, plus bucket creation, on every bucket the module
  # manages. The user needs its grants, so it never goes without a policy.
  admin_statements = [
    {
      Sid    = "Objects"
      Effect = "Allow"
      # No s3:DeleteObjectVersion: OVHcloud's user policy API refuses it ("Some fields are not yet managed", HTTP 400,
      # seen live 2026-12-10), which fails the key Job and so every deploy. The buckets are not versioned.
      Action   = concat(local.object_actions.Read, local.object_actions.Write)
      Resource = [for bucket in var.bucket_names : "arn:aws:s3:::${bucket}/*"]
    },
    {
      Sid    = "Buckets"
      Effect = "Allow"
      Action = [
        "s3:CreateBucket", "s3:ListBucket", "s3:ListBucketMultipartUploads", "s3:GetBucketLocation",
        "s3:ListBucketVersions", "s3:GetBucketVersioning",
      ]
      Resource = [for bucket in var.bucket_names : "arn:aws:s3:::${bucket}"]
    },
  ]

  # JSON strings, as the API takes them: the two branches have different shapes.
  policies = {
    for row in module.identities.rows : row.name => row.admin ? jsonencode({ Statement = local.admin_statements }) : jsonencode({
      Statement = flatten([
        [
          for index, grant in local.grants[row.name] : concat(
            grant.access == "List" ? [] : [{
              Sid      = "Objects${index}"
              Effect   = "Allow"
              Action   = local.object_actions[grant.access]
              Resource = ["arn:aws:s3:::${grant.objects}"]
            }],
            # A whole-bucket Write grant also lists the bucket's uploads in progress. That is bucket-level, so a prefix
            # grant leaves it out: it would list every stage's uploads in the shared ops bucket.
            grant.access == "Write" && grant.key == "" ? [{
              Sid      = "Uploads${index}"
              Effect   = "Allow"
              Action   = ["s3:ListBucketMultipartUploads"]
              Resource = ["arn:aws:s3:::${grant.bucket}"]
            }] : [],
          )
        ],
        # A key with no Read grant is denied reads of what it writes, explicitly: nothing here can rule out an
        # object-owner grant OVHcloud applies to the uploader, and an explicit Deny wins over any Allow.
        anytrue([for grant in local.grants[row.name] : grant.access == "Read"]) ? [] : [{
          Sid      = "NoRead"
          Effect   = "Deny"
          Action   = ["s3:GetObject"]
          Resource = distinct([for grant in local.grants[row.name] : "arn:aws:s3:::${grant.objects}" if grant.access == "Write"])
        }],
        # Listing is on the bucket, so a prefix grant is a condition on the prefix being listed: without it the key
        # could list every key name in the bucket. One statement per bucket, all of the row's prefixes in it; a
        # whole-bucket List grant leaves the bucket unconditioned.
        [
          for index, bucket in distinct([for grant in local.grants[row.name] : grant.bucket if grant.access == "List"]) : merge(
            {
              Sid      = "List${index}"
              Effect   = "Allow"
              Action   = ["s3:ListBucket"]
              Resource = ["arn:aws:s3:::${bucket}"]
            },
            anytrue([for grant in local.grants[row.name] : grant.key == "" if grant.access == "List" && grant.bucket == bucket]) ? {} : {
              Condition = { StringLike = { "s3:prefix" = distinct([for grant in local.grants[row.name] : grant.key if grant.access == "List" && grant.bucket == bucket]) } }
            },
          )
        ],
      ])
    })
  }

  identities = [
    for row in module.identities.rows : {
      name        = row.name
      description = "openlakeforge:${var.deployment_name}:${row.name}"
      secret      = row.secret
      namespaces  = row.namespaces
      policy      = local.policies[row.name]
    }
  ]
}
