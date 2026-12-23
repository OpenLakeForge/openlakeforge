# Pins every identity's full action set (#1662): the gateway's auth config is the
# security boundary, so the shared identity rows must keep translating to exactly
# these strings. Inputs mirror the local root with every optional identity on.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  identities = run.identities

  namespace               = "olf-system"
  base_values_file        = "tests/values.yaml"
  storage_sizes_file      = "tests/sizes.yaml"
  bucket_names            = ["dev-bronze", "dev-silver", "dev-gold", "ops"]
  region                  = "us-east-1"
  credentials_secret_name = "seaweedfs-s3-creds"
  stage_credentials = {
    dev = {
      namespace               = "stage-dev"
      credentials_secret_name = "dev-s3-creds"
      bronze_bucket_name      = "dev-bronze"
      silver_bucket_name      = "dev-silver"
      gold_bucket_name        = "dev-gold"
      ops_bucket_name         = "ops"
    }
  }
  log_reader_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "logs-s3-creds"
    ops_bucket_name         = "ops"
    prefixes                = ["logs/v2/a/", "logs/v2/b/"]
  }
  quality_reader_credentials = {
    dev = { namespace = "olf-system", credentials_secret_name = "qr-s3-creds", ops_bucket_name = "ops" }
  }
  quality_sync_credentials = {
    dev = { namespace = "olf-system", credentials_secret_name = "qs-s3-creds", ops_bucket_name = "ops" }
  }
  audit_writer_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "audit-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "audit/"
  }
  log_collector_credentials = {
    namespace               = "olf-logging"
    credentials_secret_name = "collector-s3-creds"
    ops_bucket_name         = "ops"
    prefixes                = ["logs/v2/"]
  }
  files_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "files-s3-creds"
    bucket_names            = ["dev-bronze", "ops"]
  }
  alerts_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "alerts-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "alerts/"
    quality_prefixes        = ["activations/dev/run-artifacts/quality/"]
    policy_stages           = ["dev"]
  }
  alert_state_reader_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "alert-state-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "alerts/state/"
  }
}

# The root hands the store what the identities module returns, so each file computes it the same way first.
run "identities" {
  command = plan

  module {
    source = "../identities"
  }
}

run "every_identity_keeps_its_exact_actions" {
  command = plan

  assert {
    condition = jsonencode({
      for i in jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0]) : i.name => sort(i.actions)
      }) == jsonencode({
      "openlakeforge-platform"                 = ["Admin"]
      "openlakeforge-dev"                      = sort(["Read:dev-bronze", "Write:dev-bronze", "List:dev-bronze", "Read:dev-silver", "Write:dev-silver", "List:dev-silver", "Read:dev-gold", "Write:dev-gold", "List:dev-gold", "Read:ops/activations/dev/*", "Write:ops/activations/dev/*", "List:ops/activations/dev/*"])
      "openlakeforge-platform-api-logs"        = sort(["Read:ops/logs/v2/a/*", "List:ops/logs/v2/a/*", "Read:ops/logs/v2/b/*", "List:ops/logs/v2/b/*"])
      "openlakeforge-platform-api-quality-dev" = sort(["Read:ops/activations/dev/run-artifacts/quality/*", "List:ops/activations/dev/run-artifacts/quality/*"])
      "openlakeforge-quality-sync-dev"         = sort(["Read:ops/activations/dev/run-artifacts/quality/*", "List:ops/activations/dev/run-artifacts/quality/*", "Read:ops/activations/dev/quality-sync/*", "Write:ops/activations/dev/quality-sync/*", "List:ops/activations/dev/quality-sync/*"])
      "openlakeforge-platform-api-alerts"      = sort(["Read:ops/alerts/state/*", "List:ops/alerts/state/*"])
      "openlakeforge-platform-api-audit"       = ["Write:ops/audit/*"]
      "openlakeforge-log-collector"            = ["Write:ops/logs/v2/*"]
      "openlakeforge-platform-api-files"       = sort(["Read:dev-bronze", "Write:dev-bronze", "List:dev-bronze", "Read:ops", "Write:ops", "List:ops"])
      "openlakeforge-alerts"                   = sort(["Read:ops/alerts/*", "Write:ops/alerts/*", "List:ops/alerts/*", "Read:ops/activations/dev/run-artifacts/quality/*", "List:ops/activations/dev/run-artifacts/quality/*", "Read:ops/activations/dev/ACTIVE.json*", "Read:ops/activations/dev/revisions/*", "Read:ops/project/revisions/*"])
    })
    error_message = "every identity keeps exactly its action set"
  }
}
