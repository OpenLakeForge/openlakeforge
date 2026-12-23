terraform {
  # >= 1.7.0 for the `removed` block in modules/catalog/aws-glue (ADR 0002):
  # Glue database lifecycle moved to Phase 2, and `removed` is how existing
  # deployments hand those databases to olf without Terraform destroying them.
  required_version = ">= 1.11.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.62"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "~> 3.1"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.36"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }
}

provider "aws" {
  region = local.aws_region

  default_tags {
    tags = var.default_tags
  }
}

provider "kubernetes" {
  config_path    = local.kubeconfig_path
  config_context = local.kubernetes_platform_contract.kube_context
}

provider "helm" {
  repository_cache       = local.helm_repository_cache_path
  repository_config_path = local.helm_repository_config_path

  kubernetes = {
    config_path    = local.kubeconfig_path
    config_context = local.kubernetes_platform_contract.kube_context
  }
}

locals {
  aws_region      = coalesce(try(local.foundation_contract.aws_region, null), var.aws_region)
  kubeconfig_path = var.kubeconfig_path != null ? abspath(pathexpand(var.kubeconfig_path)) : coalesce(try(local.foundation_contract.kubeconfig_path, null), abspath("${path.root}/../../../../.tmp/kubeconfigs/aws.yaml"))
  helm_repository_cache_path = (
    var.helm_repository_cache_path != null
    ? abspath(pathexpand(var.helm_repository_cache_path))
    : abspath("${path.root}/../../../../.tmp/helm/aws/repository-cache")
  )
  helm_repository_config_path = (
    var.helm_repository_config_path != null
    ? abspath(pathexpand(var.helm_repository_config_path))
    : abspath("${path.root}/../../../../.tmp/helm/aws/repositories.yaml")
  )
  artifact_base_uri     = "s3://${module.s3.ops_bucket_name}"
  log_base_uri          = "${local.artifact_base_uri}/logs"
  run_artifact_base_uri = "${local.artifact_base_uri}/run-artifacts"
  # Databases/namespaces themselves are not declared here. `olf infra catalog
  # sync-namespaces` reconciles them from the lakehouse inventory during
  # artifacts-deploy (ADR 0002); this root only records which naming model
  # those databases follow.
  catalog_namespace_model = "medallion-owner"

  # The resolved topology drives every namespace, service instance, IAM
  # binding, and capability gate below. Nothing here re-reads the Deployment
  # Profile.
  enabled_stages     = { for name, stage in var.stages : name => stage if stage.enabled }
  analytics_stages   = { for name, stage in local.enabled_stages : name => stage if stage.analytics }
  governed_stages    = { for name, stage in local.enabled_stages : name => stage if stage.governance }
  governance_enabled = length([for stage in values(local.enabled_stages) : true if stage.governance]) > 0

  stage_namespaces = { for name in keys(local.enabled_stages) : name => "olf-${name}" }

  selected_stage           = contains(keys(local.enabled_stages), "dev") ? "dev" : sort(keys(local.enabled_stages))[0]
  selected_stage_namespace = local.stage_namespaces[local.selected_stage]

  governance_dagster_stage = contains(keys(local.governed_stages), local.selected_stage) ? local.selected_stage : try(sort(keys(local.governed_stages))[0], local.selected_stage)
  # The logical Trino/dbt identity for this stage's Dagster runtime
  # (OPENLAKEFORGE_DBT_TRINO_USER, query_contract.runtime_identity_principal
  # below) - not a Kubernetes identity. Must match the Trino catalog access
  # rule's user pattern (modules/query/trino/main.tf: "olf-<stage>-runtime"),
  # the same convention local/azure already use - a mismatch here is exactly
  # what Trino's catalog rule is keyed on to tell stages apart. The Dagster
  # Helm chart's `global.serviceAccountName` is a separate, unrelated fixed
  # literal "dagster" regardless of release name or stage (modules/
  # orchestration/dagster/release.tf), so the per-stage
  # aws_eks_pod_identity_association below binds that bare name,
  # namespace-scoped instead of name-scoped.
  stage_service_accounts = { for name in keys(local.enabled_stages) : name => "olf-${name}-runtime" }
  stage_buckets = {
    for name in keys(local.enabled_stages) : name => {
      # The old AWS POC owned the unqualified Bronze/Silver/Gold buckets at
      # the module's `bronze`/`silver`/`gold` addresses. Keep those physical
      # DEV names (and move the addresses in aws-s3) so this platform upgrade
      # cannot replace force-destroyable buckets; UAT/PROD get new identities.
      bronze_bucket_name    = name == "dev" ? var.bronze_bucket_name : "${var.profile_name}-${name}-bronze",
      silver_bucket_name    = name == "dev" ? var.silver_bucket_name : "${var.profile_name}-${name}-silver",
      gold_bucket_name      = name == "dev" ? var.gold_bucket_name : "${var.profile_name}-${name}-gold",
      preserve_legacy_names = name == "dev"
    }
  }
  stage_catalogs_desired = {
    for name in keys(local.enabled_stages) : name => {
      catalog_name = "lakehouse_${name}"
    }
  }
  legacy_stage_database_identities = {
    dev = {
      dagster = {
        db_name                 = "dagster"
        db_user                 = "dagster"
        credentials_secret_name = "dagster-postgresql-secret"
      }
      superset = {
        db_name                 = "superset"
        db_user                 = "superset"
        credentials_secret_name = "superset-postgresql"
      }
    }
  }
  stage_labels = { for name in keys(local.enabled_stages) : name => {
    "openlakeforge.io/stage"      = name
    "openlakeforge.io/managed-by" = "openlakeforge"
    "openlakeforge.io/profile"    = var.profile_name
  } }

  stage_databases = merge(
    {
      for name in keys(local.enabled_stages) : "dagster_${name}" => {
        key = "dagster_${name}"
        # The v0.2 POC used these unqualified DEV identities. Reusing them
        # lets the new stage contract adopt the existing RDS history instead
        # of switching Dagster to a blank database during the platform apply.
        db_name                 = try(local.legacy_stage_database_identities[name].dagster.db_name, "dagster_${name}")
        db_user                 = try(local.legacy_stage_database_identities[name].dagster.db_user, "dagster_${name}")
        credentials_secret_name = try(local.legacy_stage_database_identities[name].dagster.credentials_secret_name, "postgresql-dagster-${name}-creds")
        namespaces              = [local.stage_namespaces[name]]
      }
    },
    {
      for name in keys(local.analytics_stages) : "superset_${name}" => {
        key                     = "superset_${name}"
        db_name                 = try(local.legacy_stage_database_identities[name].superset.db_name, "superset_${name}")
        db_user                 = try(local.legacy_stage_database_identities[name].superset.db_user, "superset_${name}")
        credentials_secret_name = try(local.legacy_stage_database_identities[name].superset.credentials_secret_name, "postgresql-superset-${name}-creds")
        namespaces              = [local.stage_namespaces[name]]
      }
    },
    local.governance_enabled ? {
      openmetadata = {
        key                     = "openmetadata"
        db_name                 = "openmetadata"
        db_user                 = "openmetadata"
        credentials_secret_name = "openmetadata-postgresql"
        namespaces              = [var.shared_namespace]
      }
    } : {},
  )
  # EKS Pod Identity: Trino is one shared coordinator serving every enabled
  # stage, so its role spans every stage's buckets and prefixed Glue
  # databases; IAM cannot tell stages apart through it, and per-stage
  # isolation there rests on Trino's own `tables` rules (modules/query/trino).
  # OpenMetadata only reads, so it gets its own read-only role. Dagster is
  # stage-scoped and gets its own per-stage role below, confined to only its
  # own stage's bucket ARNs and Glue prefixes: on AWS this is real IAM
  # enforcement, not app-level configuration.
  shared_service_accounts = ["trino"]
  # Every enabled stage's databases, tables and functions in the account's one
  # Glue catalog. The catalog cannot be scoped per stage (ADR 0010 D2), so the
  # bare `catalog` ARN is the parent every Glue call also needs. DeleteDatabase
  # also needs the database's userDefinedFunction ARNs, or dropping a stage
  # database is denied.
  glue_catalog_arn = "arn:aws:glue:${local.aws_region}:${local.foundation_contract.aws_account_id}:catalog"
  stage_glue_arns = {
    for name in keys(local.enabled_stages) : name => [
      "arn:aws:glue:${local.aws_region}:${local.foundation_contract.aws_account_id}:database/${local.stage_catalogs_desired[name].catalog_name}_*",
      "arn:aws:glue:${local.aws_region}:${local.foundation_contract.aws_account_id}:table/${local.stage_catalogs_desired[name].catalog_name}_*/*",
      "arn:aws:glue:${local.aws_region}:${local.foundation_contract.aws_account_id}:userDefinedFunction/${local.stage_catalogs_desired[name].catalog_name}_*/*",
    ]
  }
}

resource "kubernetes_namespace_v1" "shared" {
  metadata {
    name = var.shared_namespace
    labels = {
      "openlakeforge.io/managed-by" = "openlakeforge"
      "openlakeforge.io/profile"    = var.profile_name
      "openlakeforge.io/scope"      = "shared"
    }
  }
}

resource "kubernetes_namespace_v1" "stage" {
  for_each = local.stage_namespaces

  metadata {
    name   = each.value
    labels = local.stage_labels[each.key]
  }
}

# EKS does not ship a default StorageClass (kind does), so PVCs created without an
# explicit class never bind. Provide a gp3 default backed by the EBS CSI driver
# (which authenticates via Pod Identity). WaitForFirstConsumer provisions the
# volume in the consuming pod's availability zone.
resource "kubernetes_storage_class_v1" "gp3" {
  metadata {
    name = "gp3"
    annotations = {
      "storageclass.kubernetes.io/is-default-class" = "true"
    }
  }

  storage_provisioner    = "ebs.csi.aws.com"
  volume_binding_mode    = "WaitForFirstConsumer"
  allow_volume_expansion = true

  parameters = {
    type = "gp3"
  }
}

module "s3" {
  source = "../../modules/storage/aws-s3"

  bucket_name_prefix = var.bucket_name_prefix
  region             = local.aws_region
  ops_bucket_name    = var.ops_bucket_name
  stage_buckets      = local.stage_buckets
}

module "glue" {
  source = "../../modules/catalog/aws-glue"

  region         = local.aws_region
  account_id     = local.foundation_contract.aws_account_id
  stage_catalogs = local.stage_catalogs_desired
}

module "rds_postgresql" {
  source = "../../modules/storage/rds-postgresql"

  namespace           = kubernetes_namespace_v1.shared.metadata[0].name
  name_prefix         = "openlakeforge"
  vpc_id              = local.foundation_contract.vpc_id
  subnet_ids          = local.foundation_contract.subnet_ids
  allowed_cidr_blocks = [local.foundation_contract.vpc_cidr_block]
  instance_class      = var.rds_instance_class
  databases           = values(local.stage_databases)
  cluster_name        = local.foundation_contract.cluster_name
  region              = local.aws_region
  bootstrap_job_image = yamldecode(file("${path.root}/../../../../release/component-catalog.yaml")).components.images.k8s_bootstrap

  depends_on = [
    kubernetes_namespace_v1.stage,
  ]
}

# Preserve the v0.2 passwords while moving their Secrets into the stage/shared
# namespaces. The bootstrap job then adopts the existing RDS databases and
# roles instead of resetting credentials or starting DEV services from empty
# metadata stores.
moved {
  from = module.rds_postgresql.random_password.dagster
  to   = module.rds_postgresql.random_password.database["dagster_dev"]
}

moved {
  from = module.rds_postgresql.random_password.superset[0]
  to   = module.rds_postgresql.random_password.database["superset_dev"]
}

moved {
  from = module.rds_postgresql.random_password.openmetadata[0]
  to   = module.rds_postgresql.random_password.database["openmetadata"]
}

moved {
  from = module.rds_postgresql.kubernetes_secret_v1.dagster
  to   = module.rds_postgresql.kubernetes_secret_v1.database_credentials["dagster_dev/olf-dev"]
}

moved {
  from = module.rds_postgresql.kubernetes_secret_v1.superset[0]
  to   = module.rds_postgresql.kubernetes_secret_v1.database_credentials["superset_dev/olf-dev"]
}

moved {
  from = module.rds_postgresql.kubernetes_secret_v1.openmetadata[0]
  to   = module.rds_postgresql.kubernetes_secret_v1.database_credentials["openmetadata/olf-system"]
}

# The shared Trino role: every stage's buckets and prefixed Glue databases,
# because one coordinator serves them all and writes Gold. Never bound to a
# stage-scoped Dagster service account - see aws_iam_role.stage_workloads below.
# The description still names OpenMetadata, which has its own role now: the
# provider replaces a policy whose description changes, which would detach
# Trino's grants mid-apply.
resource "aws_iam_policy" "shared_workloads" {
  name        = "${local.foundation_contract.cluster_name}-openlakeforge-shared"
  description = "OpenLakeForge AWS POC shared-service (Trino/OpenMetadata) access to every stage's S3 and Glue resources"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:ListBucket",
          "s3:GetBucketLocation",
          "s3:ListBucketMultipartUploads",
        ]
        Resource = concat(
          flatten([for arns in values(module.s3.stage_bucket_arns) : values(arns)]),
          [module.s3.ops_bucket_arn],
        )
      },
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:AbortMultipartUpload",
          "s3:ListMultipartUploadParts",
        ]
        Resource = concat(
          [for arn in flatten([for arns in values(module.s3.stage_bucket_arns) : values(arns)]) : "${arn}/*"],
          ["${module.s3.ops_bucket_arn}/*"],
        )
      },
      {
        Effect = "Allow"
        Action = [
          "glue:GetCatalog",
          "glue:GetCatalogs",
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:CreateDatabase",
          "glue:UpdateDatabase",
          "glue:DeleteDatabase",
          "glue:GetTable",
          "glue:GetTables",
          "glue:CreateTable",
          "glue:UpdateTable",
          "glue:DeleteTable",
          "glue:GetPartition",
          "glue:GetPartitions",
          "glue:BatchGetPartition",
          "glue:CreatePartition",
          "glue:UpdatePartition",
          "glue:DeletePartition",
        ]
        Resource = concat([local.glue_catalog_arn], flatten(values(local.stage_glue_arns)))
      },
    ]
  })
}

resource "aws_iam_role" "shared_workloads" {
  name = "${local.foundation_contract.cluster_name}-openlakeforge-shared"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "pods.eks.amazonaws.com" }
        Action = [
          "sts:AssumeRole",
          "sts:TagSession",
        ]
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "shared_workloads" {
  role       = aws_iam_role.shared_workloads.name
  policy_arn = aws_iam_policy.shared_workloads.arn
}

resource "aws_eks_pod_identity_association" "shared_workloads" {
  for_each = toset(local.shared_service_accounts)

  cluster_name    = local.foundation_contract.cluster_name
  namespace       = kubernetes_namespace_v1.shared.metadata[0].name
  service_account = each.value
  role_arn        = aws_iam_role.shared_workloads.arn
}

# OpenMetadata reads bucket and table metadata for every stage and writes none.
# Its Fernet-key Job (openmetadata-bootstrap) calls no AWS API, so it has no
# association at all.
resource "aws_iam_policy" "governance_workloads" {
  count = local.governance_enabled ? 1 : 0

  name        = "${local.foundation_contract.cluster_name}-openlakeforge-governance"
  description = "OpenLakeForge AWS POC OpenMetadata read-only access to every stage's S3 buckets and prefixed Glue databases"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:ListBucket",
          "s3:GetBucketLocation",
        ]
        Resource = flatten([for arns in values(module.s3.stage_bucket_arns) : values(arns)])
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject"]
        Resource = [for arn in flatten([for arns in values(module.s3.stage_bucket_arns) : values(arns)]) : "${arn}/*"]
      },
      {
        Effect = "Allow"
        Action = [
          "glue:GetCatalog",
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:GetTable",
          "glue:GetTables",
          "glue:GetPartition",
          "glue:GetPartitions",
          "glue:BatchGetPartition",
        ]
        Resource = concat([local.glue_catalog_arn], flatten(values(local.stage_glue_arns)))
      },
    ]
  })
}

resource "aws_iam_role" "governance_workloads" {
  count = local.governance_enabled ? 1 : 0

  name = "${local.foundation_contract.cluster_name}-openlakeforge-governance"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "pods.eks.amazonaws.com" }
        Action = [
          "sts:AssumeRole",
          "sts:TagSession",
        ]
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "governance_workloads" {
  count = local.governance_enabled ? 1 : 0

  role       = aws_iam_role.governance_workloads[0].name
  policy_arn = aws_iam_policy.governance_workloads[0].arn
}

resource "aws_eks_pod_identity_association" "governance_workloads" {
  count = local.governance_enabled ? 1 : 0

  cluster_name    = local.foundation_contract.cluster_name
  namespace       = kubernetes_namespace_v1.shared.metadata[0].name
  service_account = "openmetadata"
  role_arn        = aws_iam_role.governance_workloads[0].arn

  # Switch the existing association only once the new role carries its policy.
  depends_on = [aws_iam_role_policy_attachment.governance_workloads]
}

# The association keeps its identity and only changes role; one for the
# Fernet-key Job is destroyed.
moved {
  from = aws_eks_pod_identity_association.shared_workloads["openmetadata"]
  to   = aws_eks_pod_identity_association.governance_workloads[0]
}

# One IAM role per stage, scoped to only that stage's three bucket ARNs and
# its own Glue catalog ARN - the real isolation boundary on AWS (enforced by
# IAM itself, not app configuration). Bound to that stage's Dagster
# service accounts (Floe and dbt inherit this identity, since both run
# inside the Dagster pod).
resource "aws_iam_policy" "stage_workloads" {
  for_each = local.enabled_stages

  name        = "${local.foundation_contract.cluster_name}-openlakeforge-${each.key}"
  description = "OpenLakeForge AWS POC ${each.key}-stage workload access to its own S3 buckets and Glue catalog only"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "s3:ListBucket",
          "s3:GetBucketLocation",
          "s3:ListBucketMultipartUploads",
        ]
        Resource = values(module.s3.stage_bucket_arns[each.key])
      },
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
          "s3:AbortMultipartUpload",
          "s3:ListMultipartUploadParts",
        ]
        Resource = [for arn in values(module.s3.stage_bucket_arns[each.key]) : "${arn}/*"]
      },
      {
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
        ]
        # Dagster/Floe upload the stage's own activation artifacts (manifests,
        # reports, run logs) into the shared ops bucket under its own prefix
        # only - never another stage's.
        Resource = [
          "${module.s3.ops_bucket_arn}/activations/${each.key}/*",
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = [module.s3.ops_bucket_arn]
        Condition = {
          StringLike = {
            "s3:prefix" = ["activations/${each.key}/*"]
          }
        }
      },
      {
        Effect = "Allow"
        Action = [
          "glue:GetCatalog",
          "glue:GetDatabase",
          "glue:GetDatabases",
          "glue:CreateDatabase",
          "glue:UpdateDatabase",
          "glue:DeleteDatabase",
          "glue:GetTable",
          "glue:GetTables",
          "glue:CreateTable",
          "glue:UpdateTable",
          "glue:DeleteTable",
          "glue:GetPartition",
          "glue:GetPartitions",
          "glue:BatchGetPartition",
          "glue:CreatePartition",
          "glue:UpdatePartition",
          "glue:DeletePartition",
        ]
        # This account's Glue service refuses to create a custom catalog per
        # stage, so every stage shares the account's one default catalog
        # (bare "catalog" ARN, no trailing name). Isolation instead comes
        # from the physical database name: olf.infra.contracts.resolve_physical_
        # names prefixes every database this stage owns with its own
        # catalog_name ("lakehouse_dev_sales_silver", never bare
        # "sales_silver"), so a `database/<prefix>_*` / `table/<prefix>_*`
        # wildcard is what actually scopes this policy to one stage.
        Resource = concat([local.glue_catalog_arn], local.stage_glue_arns[each.key])
      },
    ]
  })
}

resource "aws_iam_role" "stage_workloads" {
  for_each = local.enabled_stages

  name = "${local.foundation_contract.cluster_name}-openlakeforge-${each.key}"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "pods.eks.amazonaws.com" }
        Action = [
          "sts:AssumeRole",
          "sts:TagSession",
        ]
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "stage_workloads" {
  for_each = local.enabled_stages

  role       = aws_iam_role.stage_workloads[each.key].name
  policy_arn = aws_iam_policy.stage_workloads[each.key].arn
}

resource "aws_eks_pod_identity_association" "stage_workloads" {
  for_each = local.enabled_stages

  cluster_name = local.foundation_contract.cluster_name
  namespace    = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  # Every Dagster pod in this namespace (webserver, daemon, user-deployments,
  # and k8s-run-launcher job pods) runs under the same bare "dagster" SA -
  # the chart's `global.serviceAccountName` (release.tf), not release- or
  # stage-derived. The stage namespace is what disambiguates this
  # association from every other stage's, not the SA name.
  service_account = "dagster"
  role_arn        = aws_iam_role.stage_workloads[each.key].arn
}

module "trino" {
  source = "../../modules/query/trino"

  namespace               = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file        = "${path.root}/../../../helm/values/local/trino.yaml"
  chart_package_path      = var.trino_chart_package_path
  storage_contract        = local.storage_contract
  catalog_contract        = local.catalog_contract
  stage_catalog_contracts = local.stage_catalog_contracts
  # EKS Pod Identity binds the shared workload role to the "trino" service
  # account (aws_eks_pod_identity_association.shared_workloads). Force the
  # Trino chart to create and run under that SA; annotations stay empty
  # under Pod Identity.
  service_account_name = "trino"

  depends_on = [
    module.glue,
    aws_iam_role_policy_attachment.shared_workloads,
    aws_eks_pod_identity_association.shared_workloads,
  ]
}

module "openmetadata" {
  source = "../../modules/governance/openmetadata"
  count  = local.governance_enabled ? 1 : 0

  namespace               = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file        = "${path.root}/../../../helm/values/local/openmetadata.yaml"
  deps_values_file        = "${path.root}/../../../helm/values/local/openmetadata-deps.yaml"
  chart_package_path      = var.openmetadata_chart_package_path
  chart_version           = var.openmetadata_chart_version
  deps_chart_package_path = var.openmetadata_deps_chart_package_path
  storage_contract = merge(
    local.storage_contract,
    local.stage_storage_contracts[local.governance_dagster_stage],
  )
  postgresql_contract = local.metadata_database_contract
  postgresql_ssl_mode = "require"

  depends_on = [
    module.glue,
    module.rds_postgresql,
    aws_iam_role_policy_attachment.governance_workloads,
    aws_eks_pod_identity_association.governance_workloads,
  ]
}

check "openmetadata_governance_catalog_is_unambiguous" {
  assert {
    condition     = length(local.governed_stages) <= 1
    error_message = "OpenMetadata currently has one Iceberg connection. Enable governance for one stage only; multi-stage OpenMetadata catalog connections are tracked by #131."
  }
}

module "superset" {
  source   = "../../modules/analytics/superset"
  for_each = local.analytics_stages

  namespace           = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  base_values_file    = "${path.root}/../../../helm/values/local/superset.yaml"
  chart_package_path  = var.superset_chart_package_path
  chart_version       = var.superset_chart_version
  bootstrap_job_image = yamldecode(file("${path.root}/../../../../release/component-catalog.yaml")).components.images.k8s_bootstrap
  postgresql_contract = local.stage_metadata_database_contracts[each.key]
  postgresql_ssl_mode = "require"

  depends_on = [
    module.rds_postgresql,
    module.trino,
  ]
}

moved {
  from = module.openmetadata
  to   = module.openmetadata[0]
}

module "dagster" {
  source   = "../../modules/orchestration/dagster"
  for_each = local.enabled_stages
  stage    = each.key

  # Bare "dagster" (the module default), same as local/azure-poc - the
  # release's own namespace already disambiguates stages, and the webserver
  # and the activation release both address it by that fixed name.
  namespace                      = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  chart_package_path             = var.dagster_chart_package_path
  base_values_file               = "${path.root}/../../../helm/values/local/dagster.yaml"
  project_code_image_repository  = var.project_code_image_repository
  project_code_image_tag         = var.project_code_image_tag
  project_code_image_pull_policy = var.project_code_image_pull_policy
  project_code_image_revision    = var.project_code_image_revision
  storage_contract               = local.stage_storage_contracts[each.key]
  catalog_contract               = local.stage_catalog_contracts[each.key]
  governance_contract = merge(local.governance_contract, {
    enabled = local.governance_enabled && each.value.governance
  })
  query_contract = merge(local.query_contract, {
    catalog_name               = local.stage_catalog_contracts[each.key].catalog_name
    runtime_identity_principal = local.stage_service_accounts[each.key]
  })
  postgresql_contract   = local.stage_metadata_database_contracts[each.key]
  postgresql_ssl_mode   = "require"
  code_locations        = local.orchestration_contract.code_locations
  artifact_bucket_name  = local.artifact_bucket_contract.bucket_name
  artifact_base_uri     = "${local.artifact_bucket_contract.artifact_base_uri}/activations/${each.key}"
  log_base_uri          = "${local.artifact_bucket_contract.artifact_base_uri}/activations/${each.key}/logs"
  run_artifact_base_uri = "${local.artifact_bucket_contract.artifact_base_uri}/activations/${each.key}/run-artifacts"

  # Not module.openmetadata: olf writes the ingestion-bot Secret these pods mount
  # after the apply (#562), and the release does not wait for its pods.
  depends_on = [
    module.trino,
    module.rds_postgresql,
    module.superset,
    aws_eks_pod_identity_association.stage_workloads,
  ]
}
