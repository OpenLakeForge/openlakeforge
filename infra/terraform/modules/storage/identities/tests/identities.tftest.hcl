# The rows are pinned against docs/reference/storage-identities.md ("The identities"): which identities exist, the Secret
# each writes, the namespaces it lands in and the grants it holds. The module has no provider, so nothing is mocked.

variables {
  namespace               = "olf-system"
  workload_namespaces     = ["olf-dev"]
  credentials_secret_name = "platform-s3-creds"
  bucket_names            = ["dev-bronze", "dev-silver", "dev-gold", "ops"]
  stage_credentials = {
    dev = {
      namespace               = "olf-dev"
      credentials_secret_name = "dev-s3-creds"
      bronze_bucket_name      = "dev-bronze"
      silver_bucket_name      = "dev-silver"
      gold_bucket_name        = "dev-gold"
      ops_bucket_name         = "ops"
      extra_namespaces        = ["olf-system", "olf-dev"]
    }
  }
  log_reader_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "log-reader-s3-creds"
    ops_bucket_name         = "ops"
    prefixes                = ["activations/dev/logs/k8s/", "platform/logs/v2/"]
  }
  quality_reader_credentials = {
    dev = { namespace = "olf-system", credentials_secret_name = "quality-reader-dev", ops_bucket_name = "ops" }
  }
  quality_sync_credentials = {
    dev = { namespace = "olf-dev", credentials_secret_name = "quality-sync-dev", ops_bucket_name = "ops" }
  }
  audit_writer_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "audit-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "audit/platform-api/"
  }
  log_collector_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "log-collector-s3-creds"
    ops_bucket_name         = "ops"
    prefixes                = ["activations/dev/logs/v2/", "platform/logs/v2/"]
  }
  files_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "files-s3-creds"
    bucket_names            = ["dev-bronze", "ops"]
  }
  alerts_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "alert-evaluator-s3-creds"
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

run "every_documented_identity_has_a_row_with_its_secret_platform_first" {
  command = plan

  assert {
    condition = [for row in output.rows : row.name] == [
      "openlakeforge-platform",
      "openlakeforge-dev",
      "openlakeforge-platform-api-logs",
      "openlakeforge-platform-api-quality-dev",
      "openlakeforge-quality-sync-dev",
      "openlakeforge-platform-api-alerts",
      "openlakeforge-platform-api-audit",
      "openlakeforge-log-collector",
      "openlakeforge-platform-api-files",
      "openlakeforge-alerts",
    ]
    error_message = "One row per identity of the page, the platform identity first."
  }

  assert {
    condition = { for row in output.rows : row.name => row.secret } == {
      "openlakeforge-platform"                 = "platform-s3-creds"
      "openlakeforge-dev"                      = "dev-s3-creds"
      "openlakeforge-platform-api-logs"        = "log-reader-s3-creds"
      "openlakeforge-platform-api-quality-dev" = "quality-reader-dev"
      "openlakeforge-quality-sync-dev"         = "quality-sync-dev"
      "openlakeforge-platform-api-alerts"      = "alert-state-s3-creds"
      "openlakeforge-platform-api-audit"       = "audit-s3-creds"
      "openlakeforge-log-collector"            = "log-collector-s3-creds"
      "openlakeforge-platform-api-files"       = "files-s3-creds"
      "openlakeforge-alerts"                   = "alert-evaluator-s3-creds"
    }
    error_message = "Each identity writes the Secret its input names."
  }
}

run "only_the_platform_identity_is_admin_and_holds_every_bucket" {
  command = plan

  assert {
    condition     = [for row in output.rows : row.name if row.admin] == ["openlakeforge-platform"]
    error_message = "Only openlakeforge-platform is the admin row."
  }

  assert {
    condition = [for row in output.rows : row.grants if row.admin][0] == [
      for bucket in ["dev-bronze", "dev-silver", "dev-gold", "ops"] : { bucket = bucket, prefix = "", verbs = ["Read", "Write", "List"] }
    ]
    error_message = "Admin is Read, Write and List on every bucket, whole bucket."
  }

  assert {
    condition     = [for row in output.rows : row.namespaces if row.admin][0] == tolist(["olf-system", "olf-dev"])
    error_message = "The platform Secret lands in namespace and in each workload namespace, once."
  }
}

run "a_stage_identity_holds_its_buckets_and_only_its_ops_prefix_and_lands_in_its_extra_namespaces" {
  command = plan

  assert {
    condition = [for row in output.rows : row.grants if row.name == "openlakeforge-dev"][0] == [
      { bucket = "dev-bronze", prefix = "", verbs = ["Read", "Write", "List"] },
      { bucket = "dev-silver", prefix = "", verbs = ["Read", "Write", "List"] },
      { bucket = "dev-gold", prefix = "", verbs = ["Read", "Write", "List"] },
      { bucket = "ops", prefix = "activations/dev/", verbs = ["Read", "Write", "List"] },
    ]
    error_message = "A stage holds its three layer buckets and `<ops>/activations/<stage>/`, with the trailing slash."
  }

  assert {
    condition     = [for row in output.rows : row.namespaces if row.name == "openlakeforge-dev"][0] == ["olf-dev", "olf-system"]
    error_message = "extra_namespaces follows the stage namespace, without repeating it."
  }
}

run "the_ops_bucket_identities_hold_the_documented_grants" {
  command = plan

  assert {
    condition = { for row in output.rows : row.name => row.grants if !row.admin && row.name != "openlakeforge-dev" && row.name != "openlakeforge-platform-api-files" } == {
      "openlakeforge-platform-api-logs" = [
        { bucket = "ops", prefix = "activations/dev/logs/k8s/", verbs = ["Read", "List"] },
        { bucket = "ops", prefix = "platform/logs/v2/", verbs = ["Read", "List"] },
      ]
      "openlakeforge-platform-api-quality-dev" = [
        { bucket = "ops", prefix = "activations/dev/run-artifacts/quality/", verbs = ["Read", "List"] },
      ]
      "openlakeforge-quality-sync-dev" = [
        { bucket = "ops", prefix = "activations/dev/run-artifacts/quality/", verbs = ["Read", "List"] },
        { bucket = "ops", prefix = "activations/dev/quality-sync/", verbs = ["Read", "Write", "List"] },
      ]
      "openlakeforge-platform-api-alerts" = [
        { bucket = "ops", prefix = "alerts/state/", verbs = ["Read", "List"] },
      ]
      "openlakeforge-platform-api-audit" = [
        { bucket = "ops", prefix = "audit/platform-api/", verbs = ["Write"] },
      ]
      "openlakeforge-log-collector" = [
        { bucket = "ops", prefix = "activations/dev/logs/v2/", verbs = ["Write"] },
        { bucket = "ops", prefix = "platform/logs/v2/", verbs = ["Write"] },
      ]
      "openlakeforge-alerts" = [
        { bucket = "ops", prefix = "alerts/", verbs = ["Read", "Write", "List"] },
        { bucket = "ops", prefix = "activations/dev/run-artifacts/quality/", verbs = ["Read", "List"] },
        { bucket = "ops", prefix = "activations/dev/ACTIVE.json", verbs = ["Read"] },
        { bucket = "ops", prefix = "activations/dev/revisions/", verbs = ["Read"] },
        { bucket = "ops", prefix = "project/revisions/", verbs = ["Read"] },
      ]
    }
    error_message = "The grants of the ops-bucket identities are those of docs/reference/storage-identities.md."
  }

  assert {
    condition = [for row in output.rows : row.grants if row.name == "openlakeforge-platform-api-files"][0] == [
      { bucket = "dev-bronze", prefix = "", verbs = ["Read", "Write", "List"] },
      { bucket = "ops", prefix = "", verbs = ["Read", "Write", "List"] },
    ]
    error_message = "The files identity holds each bucket it names, whole bucket."
  }
}

run "an_alert_state_prefix_without_a_trailing_slash_is_refused" {
  command = plan

  variables {
    alert_state_reader_credentials = {
      namespace               = "olf-system"
      credentials_secret_name = "x"
      ops_bucket_name         = "ops"
      prefix                  = "alerts/state"
    }
  }

  expect_failures = [var.alert_state_reader_credentials]
}

run "a_quality_reader_stage_that_could_widen_the_prefix_is_refused" {
  command = plan

  variables {
    quality_reader_credentials = {
      "dev*" = { namespace = "olf-system", credentials_secret_name = "x", ops_bucket_name = "ops" }
    }
  }

  expect_failures = [var.quality_reader_credentials]
}

run "a_quality_sync_stage_that_could_widen_the_prefix_is_refused" {
  command = plan

  variables {
    quality_sync_credentials = {
      "dev*" = { namespace = "olf-system", credentials_secret_name = "x", ops_bucket_name = "ops" }
    }
  }

  expect_failures = [var.quality_sync_credentials]
}

run "no_row_is_added_for_an_identity_the_deployment_does_not_need" {
  command = plan

  variables {
    stage_credentials              = {}
    log_reader_credentials         = null
    quality_reader_credentials     = {}
    quality_sync_credentials       = {}
    audit_writer_credentials       = null
    log_collector_credentials      = null
    files_credentials              = null
    alerts_credentials             = null
    alert_state_reader_credentials = null
  }

  assert {
    condition     = [for row in output.rows : row.name] == ["openlakeforge-platform"]
    error_message = "Without the optional inputs only the platform identity remains."
  }

  assert {
    condition = (
      output.stage_credentials == {} && output.log_reader_secret_name == null && output.quality_reader_secret_names == {}
      && output.quality_sync_secret_names == {} && output.audit_writer_secret_name == null
      && output.log_collector_secret_name == null && output.files_secret_name == null
      && output.alert_state_reader_secret_name == null && output.alerts_secret_name == null
    )
    error_message = "An absent input leaves its seam output empty or null."
  }
}

run "the_seam_outputs_name_each_identitys_secret" {
  command = plan

  assert {
    condition = output.stage_credentials == {
      dev = {
        credentials_secret_name = "dev-s3-creds"
        access_key_id_key       = "AWS_ACCESS_KEY_ID"
        secret_access_key_key   = "AWS_SECRET_ACCESS_KEY"
      }
    }
    error_message = "A stage binding names its Secret and the two key names."
  }

  assert {
    condition = (
      output.log_reader_secret_name == "log-reader-s3-creds"
      && output.quality_reader_secret_names == { dev = "quality-reader-dev" }
      && output.quality_sync_secret_names == { dev = "quality-sync-dev" }
      && output.audit_writer_secret_name == "audit-s3-creds"
      && output.log_collector_secret_name == "log-collector-s3-creds"
      && output.files_secret_name == "files-s3-creds"
      && output.alert_state_reader_secret_name == "alert-state-s3-creds"
      && output.alerts_secret_name == "alert-evaluator-s3-creds"
    )
    error_message = "Each seam output names the Secret of its input."
  }
}

run "a_prefix_that_could_widen_a_grant_is_refused" {
  command = plan

  variables {
    audit_writer_credentials = {
      namespace               = "olf-system"
      credentials_secret_name = "audit-s3-creds"
      ops_bucket_name         = "ops"
      prefix                  = "audit/platform-api"
    }
  }

  expect_failures = [var.audit_writer_credentials]
}

run "a_wildcard_in_a_grant_prefix_is_refused" {
  command = plan

  variables {
    audit_writer_credentials = {
      namespace               = "olf-system"
      credentials_secret_name = "audit-s3-creds"
      ops_bucket_name         = "ops"
      prefix                  = "audit/*/"
    }
  }

  expect_failures = [var.audit_writer_credentials]
}
