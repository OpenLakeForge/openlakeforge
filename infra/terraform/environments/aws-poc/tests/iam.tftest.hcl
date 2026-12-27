# What the shared-service IAM policies allow, asserted on the planned policy
# documents. Providers are mocked and the foundation state and bucket ARNs are
# overridden, so the documents are known at plan and nothing reaches AWS or a
# cluster.

mock_provider "aws" {}
mock_provider "kubernetes" {}
mock_provider "helm" {}
mock_provider "random" {}

override_data {
  target = data.terraform_remote_state.aws_foundation
  values = {
    outputs = {
      foundation_contract = {
        aws_region                      = "eu-west-1"
        aws_account_id                  = "123456789012"
        cluster_name                    = "test"
        kube_context                    = "test"
        kubeconfig_path                 = "/nonexistent/kubeconfig"
        vpc_id                          = "vpc-test"
        vpc_cidr_block                  = "10.0.0.0/16"
        subnet_ids                      = ["subnet-a", "subnet-b"]
        oidc_issuer_url                 = "https://oidc.test"
        ecr_project_code_repository_url = "123456789012.dkr.ecr.eu-west-1.amazonaws.com/test"
      }
    }
  }
}

override_module {
  target          = module.s3
  override_during = plan
  outputs = {
    stage_contracts = {
      dev  = { bronze_bucket_name = "olf-dev-bronze", silver_bucket_name = "olf-dev-silver", gold_bucket_name = "olf-dev-gold" }
      prod = { bronze_bucket_name = "olf-prod-bronze", silver_bucket_name = "olf-prod-silver", gold_bucket_name = "olf-prod-gold" }
    }
    stage_bucket_arns = {
      dev  = { bronze = "arn:aws:s3:::olf-dev-bronze", silver = "arn:aws:s3:::olf-dev-silver", gold = "arn:aws:s3:::olf-dev-gold" }
      prod = { bronze = "arn:aws:s3:::olf-prod-bronze", silver = "arn:aws:s3:::olf-prod-silver", gold = "arn:aws:s3:::olf-prod-gold" }
    }
    ops_bucket_name = "olf-ops"
    ops_bucket_arn  = "arn:aws:s3:::olf-ops"
    bucket_names    = ["olf-dev-bronze", "olf-dev-silver", "olf-dev-gold", "olf-prod-bronze", "olf-prod-silver", "olf-prod-gold", "olf-ops"]
  }
}

# contracts.tf's check "stage_iam_is_not_shared" compares the stage role ARNs,
# which a plan does not know otherwise.
override_resource {
  target          = aws_iam_role.stage_workloads["dev"]
  override_during = plan
  values          = { arn = "arn:aws:iam::123456789012:role/test-dev" }
}

override_resource {
  target          = aws_iam_role.stage_workloads["prod"]
  override_during = plan
  values          = { arn = "arn:aws:iam::123456789012:role/test-prod" }
}

variables {
  stages = {
    dev  = { enabled = true, analytics = false, governance = true }
    prod = { enabled = true, analytics = false, governance = false }
  }
}

run "shared_glue_access_is_limited_to_the_stage_prefixes" {
  command = plan

  assert {
    condition = alltrue(flatten([
      for statement in jsondecode(aws_iam_policy.shared_workloads.policy).Statement : [
        for resource in flatten([statement.Resource]) : resource != "*"
      ]
    ]))
    error_message = "the shared Trino policy must not grant anything on Resource \"*\""
  }

  assert {
    condition = toset(flatten([
      for statement in jsondecode(aws_iam_policy.shared_workloads.policy).Statement : [
        for resource in flatten([statement.Resource]) : resource if startswith(resource, "arn:aws:glue:")
      ]
      ])) == toset([
      "arn:aws:glue:eu-west-1:123456789012:catalog",
      "arn:aws:glue:eu-west-1:123456789012:database/lakehouse_dev_*",
      "arn:aws:glue:eu-west-1:123456789012:table/lakehouse_dev_*/*",
      "arn:aws:glue:eu-west-1:123456789012:userDefinedFunction/lakehouse_dev_*/*",
      "arn:aws:glue:eu-west-1:123456789012:database/lakehouse_prod_*",
      "arn:aws:glue:eu-west-1:123456789012:table/lakehouse_prod_*/*",
      "arn:aws:glue:eu-west-1:123456789012:userDefinedFunction/lakehouse_prod_*/*",
    ])
    error_message = "the shared Trino policy must reach only the catalog and every enabled stage's prefixed databases, tables and functions (DeleteDatabase needs the functions)"
  }
}

run "openmetadata_reads_only" {
  command = plan

  assert {
    condition = alltrue(flatten([
      for statement in jsondecode(aws_iam_policy.governance_workloads[0].policy).Statement : [
        for action in flatten([statement.Action]) : can(regex("^(s3:(Get|List)|glue:(Get|BatchGet))", action))
      ]
    ]))
    error_message = "OpenMetadata's policy must carry read actions only"
  }

  assert {
    condition     = aws_eks_pod_identity_association.governance_workloads[0].service_account == "openmetadata"
    error_message = "the openmetadata service account must be bound to the read-only role"
  }

  assert {
    condition     = keys(aws_eks_pod_identity_association.shared_workloads) == ["trino"]
    error_message = "only Trino may hold the shared write role"
  }
}

run "the_log_archive_expires_after_the_profiles_retention" {
  command = plan

  variables {
    observability = { archive_retention_days = 90 }
  }

  # The CronJob archiver's prefix in each stage, not Dagster's compute logs beside it.
  assert {
    condition     = local.ops_retention == { "activations/dev/logs/k8s/" = 90, "activations/prod/logs/k8s/" = 90 }
    error_message = "each stage's archived pod logs expire after archive_retention_days, and nothing else"
  }

  assert {
    condition     = output.provider_contracts.shared.observability.logs.archive.retention_supported
    error_message = "the contract reports the retention the bucket applies"
  }
}
