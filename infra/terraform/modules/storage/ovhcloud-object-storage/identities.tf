# One Public Cloud user per identity row of docs/reference/storage-identities.md, each with an S3 policy that holds
# exactly the row's grants. Only names, Secret references and policies are computed here: the keys are minted by a Job
# in the cluster, so none enters Terraform state (ADR 0014).
#
# The rows and their `actions` are those of modules/storage/seaweedfs/credentials.tf, in its `Read|Write|List:<bucket>[/<prefix>*]`
# notation, so a root feeds either module the same inputs and a reviewer can compare the two lists row by row.
locals {
  admin_namespaces = distinct(concat([var.namespace], var.workload_namespaces))

  # S3 actions a grant stands for. A prefix grant names the object keys under it, and listing is a bucket-level action.
  object_actions = {
    Read  = ["s3:GetObject"]
    Write = ["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
  }

  rows = concat(
    [{
      name       = "openlakeforge-platform"
      secret     = var.credentials_secret_name
      namespaces = local.admin_namespaces
      actions    = ["Admin"]
    }],
    [for stage, binding in var.stage_credentials : {
      name       = "openlakeforge-${stage}"
      secret     = binding.credentials_secret_name
      namespaces = [binding.namespace]
      # Bronze, Silver and Gold are stage-exclusive; the ops bucket is shared, so its grant ends at this stage's
      # prefix. The trailing `/` keeps `activations/dev/*` from reaching a stage named `dev2`.
      actions = concat(
        flatten([for bucket in [
          binding.bronze_bucket_name,
          binding.silver_bucket_name,
          binding.gold_bucket_name,
        ] : ["Read:${bucket}", "Write:${bucket}", "List:${bucket}"]]),
        [for action in ["Read", "Write", "List"] : "${action}:${binding.ops_bucket_name}/activations/${stage}/*"],
      )
    }],
    var.log_reader_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-logs"
      secret     = var.log_reader_credentials.credentials_secret_name
      namespaces = [var.log_reader_credentials.namespace]
      actions = flatten([
        for prefix in var.log_reader_credentials.prefixes : [
          for action in ["Read", "List"] : "${action}:${var.log_reader_credentials.ops_bucket_name}/${prefix}*"
        ]
      ])
    }],
    [for stage, reader in var.quality_reader_credentials : {
      name       = "openlakeforge-platform-api-quality-${stage}"
      secret     = reader.credentials_secret_name
      namespaces = [reader.namespace]
      actions    = [for action in ["Read", "List"] : "${action}:${reader.ops_bucket_name}/activations/${stage}/run-artifacts/quality/*"]
    }],
    [for stage, writer in var.quality_sync_credentials : {
      name       = "openlakeforge-quality-sync-${stage}"
      secret     = writer.credentials_secret_name
      namespaces = [writer.namespace]
      actions = concat(
        [for action in ["Read", "List"] : "${action}:${writer.ops_bucket_name}/activations/${stage}/run-artifacts/quality/*"],
        [for action in ["Read", "Write", "List"] : "${action}:${writer.ops_bucket_name}/activations/${stage}/quality-sync/*"],
      )
    }],
    var.alert_state_reader_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-alerts"
      secret     = var.alert_state_reader_credentials.credentials_secret_name
      namespaces = [var.alert_state_reader_credentials.namespace]
      actions    = [for action in ["Read", "List"] : "${action}:${var.alert_state_reader_credentials.ops_bucket_name}/${var.alert_state_reader_credentials.prefix}*"]
    }],
    var.audit_writer_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-audit"
      secret     = var.audit_writer_credentials.credentials_secret_name
      namespaces = [var.audit_writer_credentials.namespace]
      actions    = ["Write:${var.audit_writer_credentials.ops_bucket_name}/${var.audit_writer_credentials.prefix}*"]
    }],
    var.log_collector_credentials == null ? [] : [{
      name       = "openlakeforge-log-collector"
      secret     = var.log_collector_credentials.credentials_secret_name
      namespaces = [var.log_collector_credentials.namespace]
      actions    = [for prefix in var.log_collector_credentials.prefixes : "Write:${var.log_collector_credentials.ops_bucket_name}/${prefix}*"]
    }],
    var.files_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-files"
      secret     = var.files_credentials.credentials_secret_name
      namespaces = [var.files_credentials.namespace]
      actions = flatten([
        for bucket in var.files_credentials.bucket_names : [for action in ["Read", "Write", "List"] : "${action}:${bucket}"]
      ])
    }],
    var.alerts_credentials == null ? [] : [{
      name       = "openlakeforge-alerts"
      secret     = var.alerts_credentials.credentials_secret_name
      namespaces = [var.alerts_credentials.namespace]
      actions = concat(
        [for action in ["Read", "Write", "List"] : "${action}:${var.alerts_credentials.ops_bucket_name}/${var.alerts_credentials.prefix}*"],
        flatten([
          for prefix in var.alerts_credentials.quality_prefixes : [
            for action in ["Read", "List"] : "${action}:${var.alerts_credentials.ops_bucket_name}/${prefix}*"
          ]
        ]),
        # Read only, no List: the evaluator follows keys it derives.
        flatten([
          for stage in var.alerts_credentials.policy_stages : [
            "Read:${var.alerts_credentials.ops_bucket_name}/activations/${stage}/ACTIVE.json*",
            "Read:${var.alerts_credentials.ops_bucket_name}/activations/${stage}/revisions/*",
          ]
        ]),
        length(var.alerts_credentials.policy_stages) == 0 ? [] : ["Read:${var.alerts_credentials.ops_bucket_name}/project/revisions/*"],
      )
    }],
  )

  # `Read:ops/alerts/*` becomes {access = Read, bucket = ops, objects = ops/alerts/*}; a whole-bucket grant covers
  # every key (`bronze` becomes `bronze/*`).
  grants = {
    for row in local.rows : row.name => [
      for action in row.actions : {
        access  = split(":", action)[0]
        bucket  = split("/", substr(action, length(split(":", action)[0]) + 1, -1))[0]
        objects = strcontains(action, "/") ? substr(action, length(split(":", action)[0]) + 1, -1) : "${substr(action, length(split(":", action)[0]) + 1, -1)}/*"
        # The key pattern after the bucket (`activations/dev/*`), empty for a whole-bucket grant.
        key = strcontains(action, "/") ? substr(action, length(split(":", action)[0]) + length(split("/", substr(action, length(split(":", action)[0]) + 1, -1))[0]) + 2, -1) : ""
      } if action != "Admin"
    ]
  }

  # The platform identity's grant: every action a client needs, plus bucket creation, on every bucket the module
  # manages. A user with no policy would reach every bucket of the project, so it never goes without one.
  admin_statements = [
    {
      Sid      = "Objects"
      Effect   = "Allow"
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
    for row in local.rows : row.name => row.actions == ["Admin"] ? jsonencode({ Statement = local.admin_statements }) : jsonencode({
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
    for row in local.rows : {
      name        = row.name
      description = "openlakeforge:${var.deployment_name}:${row.name}"
      secret      = row.secret
      namespaces  = row.namespaces
      policy      = local.policies[row.name]
    }
  ]
}
