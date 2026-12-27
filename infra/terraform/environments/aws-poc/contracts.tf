data "terraform_remote_state" "aws_foundation" {
  backend = "local"

  config = {
    path = local.foundation_state_path
  }
}

locals {
  aws_provider_name     = "aws"
  foundation_state_path = var.foundation_state_path != null ? abspath(pathexpand(var.foundation_state_path)) : abspath("${path.root}/../../foundations/aws-eks/terraform.tfstate")

  foundation_contract = merge(data.terraform_remote_state.aws_foundation.outputs.foundation_contract, {
    provider       = local.aws_provider_name
    implementation = "foundation.eks"
    adapter        = "foundation.eks"
    cluster_type   = "eks"
  })

  kube_context = coalesce(try(local.foundation_contract.kube_context, null), var.kube_context)

  stage_storage_contracts = {
    for name, binding in module.s3.stage_contracts : name => merge(binding, {
      provider       = local.aws_provider_name
      implementation = "storage.aws_s3"
      adapter        = "storage.aws_s3"
      logical_name   = "stage/${name}/storage"
      protocol       = "s3"
      region         = local.aws_region
      # Legacy single-bucket alias every storage_contract consumer's
      # variable schema still requires (see local/contracts.tf's own
      # seaweedfs.contract, whose `bucket_name` is likewise its bronze
      # bucket by convention). Bronze/Silver/Gold are the real inputs.
      bucket_name  = binding.bronze_bucket_name
      auth_mode    = "aws-pod-identity"
      ssl_mode     = "required"
      ingress_mode = "aws-service-endpoint"
      local_only   = false
    })
  }

  # Shared platform services (Trino, OpenMetadata) authenticate via their own
  # broad IAM role, not a stage's. Runtime workloads below receive only the
  # corresponding stage_storage_contract.
  storage_contract = merge(module.s3.stage_contracts[local.selected_stage], {
    provider        = local.aws_provider_name
    implementation  = "storage.aws_s3"
    adapter         = "storage.aws_s3"
    logical_name    = "lakehouse_storage"
    protocol        = "s3"
    region          = local.aws_region
    bucket_name     = module.s3.stage_contracts[local.selected_stage].bronze_bucket_name
    auth_mode       = "aws-pod-identity"
    ssl_mode        = "required"
    ingress_mode    = "aws-service-endpoint"
    local_only      = false
    ops_bucket_name = module.s3.ops_bucket_name
  })

  stage_metadata_database_contracts = module.provider_contract.stage_metadata_database_contracts

  governance_database = local.governance_enabled ? local.stage_databases["openmetadata"] : null

  metadata_database_contract = merge(module.rds_postgresql.contract, {
    openmetadata_db_name                 = try(local.governance_database.db_name, null)
    openmetadata_db_user                 = try(local.governance_database.db_user, null)
    openmetadata_credentials_secret_name = try(local.governance_database.credentials_secret_name, null)

    provider       = local.aws_provider_name
    implementation = "metadata_database.aws_rds_postgresql"
    adapter        = "metadata_database.aws_rds_postgresql"
    engine         = "postgresql"
    logical_name   = "platform_metadata"
    auth_mode      = "static-password-secret"
    ssl_mode       = "required"
    endpoint       = "${module.rds_postgresql.contract.host}:${module.rds_postgresql.contract.port}"
    local_only     = false
  })

  catalog_contract = merge(module.glue.stage_contracts[local.selected_stage], {
    provider                   = local.aws_provider_name
    implementation             = "catalog.aws_glue"
    adapter                    = "catalog.aws_glue"
    logical_name               = "iceberg_catalog"
    catalog_provider           = "aws-glue"
    catalog_type               = "glue"
    default_warehouse_location = "s3://${local.stage_storage_contracts[local.selected_stage].silver_bucket_name}"
    catalog_namespace_model    = local.catalog_namespace_model
    auth_mode                  = "aws-sigv4-pod-identity"
    ssl_mode                   = "required"
    glue_database              = null
    glue_warehouse_prefix      = "warehouse/iceberg"
    endpoint                   = module.glue.stage_contracts[local.selected_stage].rest_uri
    ingress_mode               = "aws-service-endpoint"
    local_only                 = false
    catalog_database_fqn       = "aws_glue.lakehouse_${local.selected_stage}"
    # Per-product namespaces and schema FQNs are deliberately absent: Phase 2
    # reconciles them from the descriptors (ADR 0002), and olf/infra/contracts.py
    # derives both from the same inventory when the contract omits them.
  })

  stage_catalog_contracts = {
    for name, binding in module.glue.stage_contracts : name => merge(binding, {
      provider                = local.aws_provider_name
      implementation          = "catalog.aws_glue"
      adapter                 = "catalog.aws_glue"
      logical_name            = "stage/${name}/catalog"
      catalog_provider        = "aws-glue"
      catalog_type            = "glue"
      catalog_namespace_model = local.catalog_namespace_model
      auth_mode               = "aws-sigv4-pod-identity"
      ssl_mode                = "required"
      glue_database           = null
      glue_warehouse_prefix   = "warehouse/iceberg"
      endpoint                = binding.rest_uri
      ingress_mode            = "aws-service-endpoint"
      local_only              = false
      catalog_database_fqn    = "aws_glue.${binding.catalog_name}"
    })
  }

  governance_contract = merge(local.governance_enabled ? module.openmetadata[0].contract : {}, {
    enabled        = local.governance_enabled
    provider       = local.aws_provider_name
    implementation = "governance.openmetadata_on_eks"
    adapter        = "governance.openmetadata_on_eks"
    logical_name   = "governance_catalog"
    auth_mode      = "local-development"
    endpoint       = local.governance_enabled ? "http://${module.openmetadata[0].contract.service_name}.${module.openmetadata[0].contract.service_namespace}:${module.openmetadata[0].contract.http_port}" : null
    ingress_mode   = "cluster-internal"
    local_only     = false
  })

  query_contract = {
    provider          = local.aws_provider_name
    implementation    = "query.trino_on_eks"
    adapter           = "query.trino_on_eks"
    logical_name      = "sql_query"
    service_name      = "trino"
    service_namespace = var.shared_namespace
    http_port         = 8080
    # Namespace-qualified: stage-scoped Dagster and Superset resolve this
    # from their own namespace, where a bare service name would not resolve.
    endpoint     = "http://trino.${var.shared_namespace}:8080"
    catalog_name = local.catalog_contract.catalog_name
    catalog_ref  = local.catalog_contract.logical_name
    ingress_mode = "cluster-internal"
  }

  orchestration_contract = {
    code_locations = [
      {
        name               = "openlakeforge-dagster"
        definitions_module = "lakehouse_code.pipelines.definitions"
      },
    ]
  }

  artifact_bucket_contract = {
    implementation           = "artifacts.aws_s3_bucket"
    bucket_name              = module.s3.ops_bucket_name
    artifact_base_uri        = local.artifact_base_uri
    access_mode              = "remote"
    distribution_mode        = "aws-s3-upload"
    credentials_secret_name  = null
    access_key_id_key        = null
    secret_access_key_key    = null
    local_upload_access_mode = "direct"
    local_only               = false
  }

  # ADR 0014: the product-level role model, identical on every provider.
  identity_roles = yamldecode(file("${path.root}/../../../../release/identity-roles.yaml"))

  provider_contracts = module.provider_contract.provider_contracts
}

# The contract document, the per-stage metadata database contracts and the
# cross-field checks come from the shared module; this root supplies only what
# is specific to the AWS provider.
module "provider_contract" {
  source = "../../modules/contracts/provider-contract"

  profile_name            = var.profile_name
  provider_name           = local.aws_provider_name
  region                  = local.aws_region
  environment_label       = "AWS POC"
  shared_namespace        = var.shared_namespace
  stage_namespaces        = local.stage_namespaces
  kube_context            = local.kube_context
  foundation_kube_context = local.foundation_contract.kube_context

  observability = var.observability
  # Archive only. CloudWatch and managed Prometheus are future adapter shapes.
  observability_support = {
    logs_archive = true
    # The archive retention is a lifecycle rule on the ops bucket (local.ops_retention). metrics_retention flips
    # once an adapter enforces it.
    logs_archive_retention = true
    logs_search            = false
    metrics                = false
    metrics_retention      = false
    grafana                = false
    alerts                 = false
  }

  implementations = {
    foundation          = local.foundation_contract.implementation
    kubernetes_platform = "kubernetes.eks"
    metadata_database   = local.metadata_database_contract.implementation
    secrets             = "secrets.kubernetes_secret_on_eks"
    observability       = "observability.object_log_archive_on_eks"
    artifact_registry   = "artifacts.aws_ecr"
  }

  query = local.query_contract

  # Glue is stage-scoped, so there is no shared catalog service to bind.

  # AWS S3 authenticates through Pod Identity, and olf's own upload path uses
  # --via direct (boto3's own credential chain), never port-forward with a
  # static Secret: the credential fields are always null.
  ops_storage = local.artifact_bucket_contract

  identity = {
    implementation = "identity.aws_pod_identity"
    roles          = local.identity_roles
  }

  access = {
    implementation = "access.kubectl_port_forward"
  }

  # OpenMetadata is one shared instance across every governed stage, so its
  # binding is shared rather than duplicated per stage.
  governance_service = local.governance_enabled ? local.governance_contract : null

  # The same list the Dagster module renders workspace.yaml from, and the set
  # a stage's user deployments are rendered from.
  code_locations = local.orchestration_contract.code_locations

  metadata_database = local.metadata_database_contract
  stage_databases   = local.stage_databases

  stage_service_namespaces = concat(
    [for name, instance in module.dagster : { stage = name, namespace = instance.namespace }],
    [for name, instance in module.superset : { stage = name, namespace = instance.namespace }],
  )

  stages = {
    for name, stage in local.enabled_stages : name => {
      namespace            = local.stage_namespaces[name]
      analytics            = stage.analytics
      governance           = stage.governance
      service_account      = local.stage_service_accounts[name]
      catalog_endpoint_ref = "stage/${name}/catalog"
      query_catalog_name   = local.stage_catalog_contracts[name].catalog_name
      storage = {
        provider          = local.aws_provider_name
        implementation    = "storage.aws_s3"
        protocol          = "s3"
        region            = local.aws_region
        path_style_access = false
        ssl_mode          = "required"
        identity_ref      = "stage/${name}/runtime_identity"
        bronze = {
          physical_id = local.stage_storage_contracts[name].bronze_bucket_name
          bucket_name = local.stage_storage_contracts[name].bronze_bucket_name
          uri         = "s3://${local.stage_storage_contracts[name].bronze_bucket_name}"
        }
        silver = {
          physical_id = local.stage_storage_contracts[name].silver_bucket_name
          bucket_name = local.stage_storage_contracts[name].silver_bucket_name
          uri         = "s3://${local.stage_storage_contracts[name].silver_bucket_name}"
        }
        gold = {
          physical_id = local.stage_storage_contracts[name].gold_bucket_name
          bucket_name = local.stage_storage_contracts[name].gold_bucket_name
          uri         = "s3://${local.stage_storage_contracts[name].gold_bucket_name}"
        }
      }
      catalog = {
        logical_name     = "iceberg_catalog"
        implementation   = local.stage_catalog_contracts[name].implementation
        catalog_type     = "glue"
        catalog_provider = "aws-glue"
        catalog_name     = local.stage_catalog_contracts[name].catalog_name
        runtime_profile  = "aws-glue-rest"
        physical_id      = local.stage_catalog_contracts[name].glue_catalog_id
        warehouse        = local.stage_catalog_contracts[name].glue_catalog_id
        glue_region      = local.aws_region
        glue_catalog_id  = local.stage_catalog_contracts[name].glue_catalog_id
      }
    }
  }
}

check "aws_poc_uses_managed_services" {
  assert {
    condition = alltrue([
      local.storage_contract.implementation == "storage.aws_s3",
      local.metadata_database_contract.implementation == "metadata_database.aws_rds_postgresql",
      local.catalog_contract.implementation == "catalog.aws_glue",
      local.artifact_bucket_contract.distribution_mode == "aws-s3-upload",
    ])
    error_message = "The AWS POC must use S3, RDS PostgreSQL, Glue, and S3 artifact upload."
  }
}

check "stage_iam_is_not_shared" {
  assert {
    condition = alltrue([
      length(distinct([for role in values(aws_iam_role.stage_workloads) : role.arn])) == length(aws_iam_role.stage_workloads),
      length(distinct([for arns in values(module.s3.stage_bucket_arns) : join(",", values(arns))])) == length(module.s3.stage_bucket_arns),
    ])
    error_message = "Every stage must have its own IAM role and its own set of S3 bucket ARNs; sharing either breaks IAM-enforced stage isolation."
  }
}
