# dagster-floe 0.9 creates a Secret `<job>-profile` for each Floe Job, as the Dagster service account.

# `olf check` runs module tests on a copy under .tmp/, one level deeper than the tree, so look for the file at both depths.
mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace             = "olf-dev"
  stage                 = "dev"
  base_values_file      = fileexists("../../../../infra/helm/values/local/dagster.yaml") ? "../../../../infra/helm/values/local/dagster.yaml" : "../../../../helm/values/local/dagster.yaml"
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
    endpoint    = "http://seaweedfs-s3.olf-system:8333"
    region      = "us-east-1"
    bucket_name = "ops"
  }
}

run "dagster_account_may_create_secrets_and_nothing_more_on_them" {
  command = plan

  assert {
    condition = (
      length(kubernetes_role_v1.floe_profile_secret.rule) == 1
      && join(",", flatten([for rule in kubernetes_role_v1.floe_profile_secret.rule : tolist(rule.verbs)])) == "create"
      && join(",", flatten([for rule in kubernetes_role_v1.floe_profile_secret.rule : tolist(rule.resources)])) == "secrets"
    )
    error_message = "the Floe profile Role must grant create on secrets and no other verb"
  }

  assert {
    condition     = kubernetes_role_binding_v1.floe_profile_secret.subject[0].name == "dagster"
    error_message = "the Role must bind to the dagster service account the run pods use"
  }
}
