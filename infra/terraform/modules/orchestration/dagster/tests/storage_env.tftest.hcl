# S3-compatible stores such as OVHcloud reject the AWS SDK's flexible-checksum
# headers (#1721): every workload on one asks only for checksums an operation
# requires. AWS S3 keeps the SDK default.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace             = "olf-dev"
  stage                 = "dev"
  base_values_file      = "tests/base-values.yaml"
  artifact_bucket_name  = "ops"
  artifact_base_uri     = "s3://ops/activations/dev"
  run_artifact_base_uri = "s3://ops/runs"
  log_base_uri          = "s3://ops/logs"
  catalog_contract      = {}
  governance_contract   = { enabled = false }
  query_contract        = { service_name = "trino", http_port = 8080, catalog_name = "iceberg" }
  postgresql_contract = {
    host                            = "postgresql"
    port                            = 5432
    dagster_db_name                 = "dagster"
    dagster_db_user                 = "dagster"
    dagster_credentials_secret_name = "dagster-db"
  }
  storage_contract = {
    endpoint    = "https://s3.gra.io.cloud.ovh.net"
    region      = "gra"
    bucket_name = "ops"
  }
}

run "a_compatible_store_asks_only_for_required_checksums" {
  command = plan

  assert {
    condition = (
      contains([for item in local.storage_env : item.name if item.value == "when_required"], "AWS_REQUEST_CHECKSUM_CALCULATION")
      && contains([for item in local.storage_env : item.name if item.value == "when_required"], "AWS_RESPONSE_CHECKSUM_VALIDATION")
    )
    error_message = "a store with an endpoint needs both when_required checksum variables"
  }
}

run "aws_s3_keeps_the_sdk_default" {
  command = plan

  variables {
    storage_contract = {
      region      = "eu-west-1"
      bucket_name = "ops"
    }
  }

  assert {
    condition     = length([for item in local.storage_env : item if strcontains(item.name, "CHECKSUM")]) == 0
    error_message = "AWS S3 must not get the checksum variables"
  }
}
