# The module holds no key: it computes which Public Cloud user each identity row gets, the S3 policy imported for it
# and the Secret that receives its key (minted in the cluster, ADR 0014). These runs pin that data and the outputs
# the object-store seam reads (#1619).

mock_provider "kubernetes" {}

variables {
  namespace                   = "olf-system"
  job_namespace               = "olf-operator"
  service_name                = "0123456789abcdef0123456789abcdef"
  region                      = "gra"
  deployment_name             = "demo"
  api_credentials_secret_name = "ovh-api"
  bucket_names                = ["dev-bronze", "dev-silver", "dev-gold", "uat-bronze", "uat-silver", "uat-gold", "ops"]
  workload_namespaces         = ["olf-dev"]
  stage_credentials = {
    dev = {
      namespace               = "olf-dev"
      credentials_secret_name = "ovh-dev-s3-creds"
      bronze_bucket_name      = "dev-bronze"
      silver_bucket_name      = "dev-silver"
      gold_bucket_name        = "dev-gold"
      ops_bucket_name         = "ops"
    }
    uat = {
      namespace               = "olf-uat"
      credentials_secret_name = "ovh-uat-s3-creds"
      bronze_bucket_name      = "uat-bronze"
      silver_bucket_name      = "uat-silver"
      gold_bucket_name        = "uat-gold"
      ops_bucket_name         = "ops"
    }
  }
  log_reader_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "platform-api-log-reader-s3-creds"
    ops_bucket_name         = "ops"
    prefixes                = ["activations/dev/logs/k8s/", "platform/logs/v2/"]
  }
  quality_reader_credentials = {
    dev = { namespace = "olf-system", credentials_secret_name = "quality-reader-dev", ops_bucket_name = "ops" }
    uat = { namespace = "olf-system", credentials_secret_name = "quality-reader-uat", ops_bucket_name = "ops" }
  }
  quality_sync_credentials = {
    dev = { namespace = "olf-dev", credentials_secret_name = "quality-sync-dev", ops_bucket_name = "ops" }
  }
  audit_writer_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "platform-api-audit-writer-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "audit/platform-api/"
  }
  log_collector_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "log-collector-s3-creds"
    ops_bucket_name         = "ops"
    prefixes                = ["platform/logs/v2/"]
  }
  files_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "platform-api-files-s3-creds"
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
    credentials_secret_name = "platform-api-alert-state-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "alerts/state/"
  }
}

run "the_contract_is_keyed_https_for_the_region" {
  command = plan

  assert {
    condition     = output.contract.endpoint == "https://s3.gra.io.cloud.ovh.net" && output.contract.region == "gra"
    error_message = "the endpoint is the region's Object Storage endpoint"
  }

  assert {
    condition     = output.contract.path_style_access == true
    error_message = "path-style, as the Polaris bootstrap writes pathStyleAccess=true and OVHcloud Object Storage accepts it"
  }

  assert {
    condition     = length([for key in keys(output.contract) : key if startswith(key, "sts_")]) == 0
    error_message = "the store has no STS, so the contract names none and the stack runs keyed"
  }

  assert {
    condition     = length(setintersection(keys(output.contract), ["filer_endpoint", "master_endpoint", "s3_service_name", "filer_service_name", "master_service_name"])) == 0
    error_message = "the SeaweedFS-only keys do not belong to this store"
  }

  assert {
    condition = (
      output.contract.bucket_name == "dev-bronze"
      && output.contract.credentials_secret_name == "ovhcloud-s3-creds"
      && output.contract.access_key_id_key == "AWS_ACCESS_KEY_ID"
      && output.contract.secret_access_key_key == "AWS_SECRET_ACCESS_KEY"
    )
    error_message = "the contract names the first bucket and the platform Secret with the standard key names"
  }
}

run "the_ten_seam_outputs_name_each_identitys_secret" {
  command = plan

  assert {
    condition = (
      output.stage_credentials.dev.credentials_secret_name == "ovh-dev-s3-creds"
      && output.stage_credentials.uat.secret_access_key_key == "AWS_SECRET_ACCESS_KEY"
      && output.log_reader_secret_name == "platform-api-log-reader-s3-creds"
      && output.quality_reader_secret_names == { dev = "quality-reader-dev", uat = "quality-reader-uat" }
      && output.quality_sync_secret_names == { dev = "quality-sync-dev" }
      && output.audit_writer_secret_name == "platform-api-audit-writer-s3-creds"
      && output.log_collector_secret_name == "log-collector-s3-creds"
      && output.files_secret_name == "platform-api-files-s3-creds"
      && output.alert_state_reader_secret_name == "platform-api-alert-state-s3-creds"
      && output.alerts_secret_name == "alert-evaluator-s3-creds"
    )
    error_message = "every seam output carries its row's Secret name"
  }
}

run "every_identity_row_has_a_user_a_secret_and_a_policy" {
  command = plan

  assert {
    condition     = length(output.identities) == 12
    error_message = "platform, two stages, collector, log reader, two quality readers, one reconciler, audit, files, alerts and alert state"
  }

  assert {
    condition = alltrue([
      for identity in output.identities :
      identity.description == "openlakeforge:demo:${identity.name}"
      && identity.secret != ""
      && length(identity.namespaces) > 0
      && length(jsondecode(identity.policy).Statement) > 0
    ])
    error_message = "each identity has the exact description it is found by, a Secret and a policy with a statement"
  }

  assert {
    condition     = length(distinct([for identity in output.identities : identity.name])) == 12 && length(distinct([for identity in output.identities : identity.secret])) == 12
    error_message = "no two identities share a user or a Secret, or a grant would mix"
  }

  assert {
    condition     = alltrue([for identity in output.identities : !strcontains(identity.policy, "s3:*") && !contains(flatten([for s in jsondecode(identity.policy).Statement : s.Resource]), "*")])
    error_message = "no policy is a wildcard on actions or resources"
  }
}

run "a_stage_policy_names_only_its_buckets_and_its_ops_prefix" {
  command = plan

  assert {
    condition = (
      toset(flatten([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-dev"][0].policy).Statement : s.Resource]))
      == toset([
        "arn:aws:s3:::dev-bronze", "arn:aws:s3:::dev-bronze/*",
        "arn:aws:s3:::dev-silver", "arn:aws:s3:::dev-silver/*",
        "arn:aws:s3:::dev-gold", "arn:aws:s3:::dev-gold/*",
        "arn:aws:s3:::ops", "arn:aws:s3:::ops/activations/dev/*",
      ])
    )
    error_message = "the dev identity reaches its three buckets and ops/activations/dev/ only, never uat's or the rest of ops"
  }

  assert {
    condition = (
      toset(flatten([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-dev"][0].policy).Statement : s.Action]))
      == toset([
        "s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts",
        "s3:ListBucketMultipartUploads", "s3:ListBucket",
      ])
    )
    error_message = "Read, Write and List translate to the object, upload and listing actions, with no bucket administration"
  }

  assert {
    condition     = [for i in output.identities : i.secret if i.name == "openlakeforge-uat"] == ["ovh-uat-s3-creds"] && [for i in output.identities : i.namespaces if i.name == "openlakeforge-uat"] == [["olf-uat"]]
    error_message = "a stage's key lands in its own namespace only"
  }
}

run "a_write_only_identity_cannot_read_or_list_objects" {
  command = plan

  assert {
    condition = (
      toset(flatten([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-platform-api-audit"][0].policy).Statement : s.Action]))
      == toset(["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts", "s3:GetObject"])
      && toset(flatten([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-platform-api-audit"][0].policy).Statement : s.Action if s.Effect == "Allow"]))
      == toset(["s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"])
      && anytrue([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-platform-api-audit"][0].policy).Statement : s.Effect == "Deny" && s.Action == ["s3:GetObject"] && s.Resource == ["arn:aws:s3:::ops/audit/platform-api/*"]])
      && anytrue([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-log-collector"][0].policy).Statement : s.Effect == "Deny" && s.Action == ["s3:GetObject"]])
    )
    error_message = "a write-only key writes under its prefix, cannot list, and is explicitly denied reads of what it wrote"
  }

  assert {
    condition = (
      toset(flatten([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-platform-api-alerts"][0].policy).Statement : s.Action]))
      == toset(["s3:GetObject", "s3:ListBucket"])
      && !contains(flatten([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-platform-api-alerts"][0].policy).Statement : s.Resource]), "arn:aws:s3:::ops/*")
    )
    error_message = "the alert state reader reads and lists, only under its state prefix"
  }
}

run "the_platform_identity_covers_the_managed_buckets_and_is_materialized_in_each_workload_namespace" {
  command = plan

  assert {
    condition = (
      toset(flatten([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-platform"][0].policy).Statement : s.Resource]))
      == toset(flatten([for bucket in var.bucket_names : ["arn:aws:s3:::${bucket}", "arn:aws:s3:::${bucket}/*"]]))
    )
    error_message = "the platform identity is Admin on the module's buckets and nothing else in the project"
  }

  assert {
    condition = alltrue([
      for i in output.identities : contains(flatten([for s in jsondecode(i.policy).Statement : s.Action]), "s3:DeleteObjectVersion") == (i.name == "openlakeforge-platform")
    ])
    error_message = "only the platform identity may delete object versions, which destroy --empty-buckets needs"
  }

  assert {
    condition     = [for i in output.identities : i.namespaces if i.name == "openlakeforge-platform"][0] == tolist(["olf-system", "olf-dev"])
    error_message = "the platform Secret is in the platform namespace and each workload namespace"
  }
}

run "no_row_is_added_for_an_identity_the_deployment_does_not_need" {
  command = plan

  variables {
    log_reader_credentials         = null
    audit_writer_credentials       = null
    log_collector_credentials      = null
    files_credentials              = null
    alerts_credentials             = null
    alert_state_reader_credentials = null
    quality_reader_credentials     = {}
    quality_sync_credentials       = {}
    stage_credentials              = {}
  }

  assert {
    condition     = [for identity in output.identities : identity.name] == ["openlakeforge-platform"]
    error_message = "without consumers only the platform identity remains"
  }

  assert {
    condition = (
      output.log_reader_secret_name == null && output.audit_writer_secret_name == null && output.log_collector_secret_name == null
      && output.files_secret_name == null && output.alerts_secret_name == null && output.alert_state_reader_secret_name == null
      && output.quality_reader_secret_names == {} && output.quality_sync_secret_names == {} && output.stage_credentials == {}
    )
    error_message = "an absent identity is null or an empty map, as the SeaweedFS module does"
  }
}

run "a_prefix_that_could_widen_a_grant_is_refused" {
  command = plan

  variables {
    audit_writer_credentials = {
      namespace               = "olf-system"
      credentials_secret_name = "x"
      ops_bucket_name         = "ops"
      prefix                  = "audit/platform-api"
    }
  }

  expect_failures = [var.audit_writer_credentials]
}

run "a_deployment_name_that_breaks_the_user_lookup_is_refused" {
  command = plan

  variables {
    deployment_name = "Demo:1"
  }

  expect_failures = [var.deployment_name]
}

# Listing is a bucket-level action: a prefix grant must carry the prefix as a condition, or the key lists every key
# name in the shared ops bucket (another stage's included).
run "a_prefix_grant_lists_only_its_prefix" {
  command = plan

  assert {
    condition = (
      jsonencode([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-dev"][0].policy).Statement : s.Condition if contains(s.Action, "s3:ListBucket") && contains(s.Resource, "arn:aws:s3:::ops")])
      == jsonencode([{ StringLike = { "s3:prefix" = ["activations/dev/*"] } }])
    )
    error_message = "the dev stage lists ops/activations/dev/ only, so it cannot list uat's"
  }

  assert {
    condition = alltrue([
      for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-dev"][0].policy).Statement :
      !contains(keys(s), "Condition") if contains(s.Action, "s3:ListBucket") && !contains(s.Resource, "arn:aws:s3:::ops")
    ])
    error_message = "a whole-bucket List grant (the stage's own layer buckets) stays unconditioned"
  }

  assert {
    condition = alltrue(flatten([
      for i in output.identities : [
        for s in jsondecode(i.policy).Statement : contains(keys(s), "Condition")
        if contains(s.Action, "s3:ListBucket") && contains(s.Resource, "arn:aws:s3:::ops")
      ] if !contains(["openlakeforge-platform", "openlakeforge-platform-api-files"], i.name)
    ]))
    error_message = "no identity scoped to a prefix of the ops bucket lists the whole bucket"
  }

  assert {
    condition = alltrue(flatten([
      for i in output.identities : [
        for s in jsondecode(i.policy).Statement : !contains(s.Action, "s3:ListBucketMultipartUploads")
        if contains(s.Resource, "arn:aws:s3:::ops")
      ] if !contains(["openlakeforge-platform", "openlakeforge-platform-api-files"], i.name)
    ]))
    error_message = "no prefix-scoped writer lists the ops bucket's uploads in progress, which span every stage"
  }

  assert {
    condition     = jsonencode([for s in jsondecode([for i in output.identities : i if i.name == "openlakeforge-platform-api-logs"][0].policy).Statement : s.Condition if contains(s.Action, "s3:ListBucket")]) == jsonencode([{ StringLike = { "s3:prefix" = ["activations/dev/logs/k8s/*", "platform/logs/v2/*"] } }])
    error_message = "one ListBucket statement per bucket carries every prefix of the row"
  }
}
