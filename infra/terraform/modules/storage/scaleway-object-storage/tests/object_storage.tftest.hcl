# Buckets, one IAM application per identity and a bucket policy per bucket. Providers are mocked, so
# nothing here reaches Scaleway or a cluster.

mock_provider "scaleway" {
  # Scaleway rejects an ID that is not a UUID, which the mock would invent.
  mock_resource "scaleway_iam_application" {
    defaults = { id = "99999999-9999-4999-8999-999999999999" }
  }
}

mock_provider "kubernetes" {}

# Distinct IDs for the identities the grants below tell apart; the rest share the mock's.
override_resource {
  target = scaleway_iam_application.this["openlakeforge-platform"]
  values = { id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa" }
}

override_resource {
  target = scaleway_iam_application.this["openlakeforge-dev"]
  values = { id = "dddddddd-dddd-4ddd-8ddd-dddddddddddd" }
}

override_resource {
  target = scaleway_iam_application.this["openlakeforge-log-collector"]
  values = { id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc" }
}

override_resource {
  target = scaleway_iam_application.this["openlakeforge-quality-sync-dev"]
  values = { id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb" }
}

override_resource {
  target = scaleway_iam_application.this["openlakeforge-platform-api-files"]
  values = { id = "ffffffff-ffff-4fff-8fff-ffffffffffff" }
}

override_resource {
  target = scaleway_iam_application.this["openlakeforge-platform-api-logs"]
  values = { id = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee" }
}

variables {
  identities = run.identities

  deployment_name         = "acme"
  project_id              = "33333333-3333-4333-8333-333333333333"
  organization_id         = "44444444-4444-4444-8444-444444444444"
  region                  = "fr-par"
  admin_principal         = "user_id:11111111-1111-4111-8111-111111111111"
  operator_secret_name    = "scaleway-operator"
  namespace               = "olf-system"
  credentials_secret_name = "platform-s3-creds"
  bucket_names            = ["dev-bronze", "dev-silver", "dev-gold", "prod-bronze", "prod-silver", "prod-gold", "ops"]

  stage_credentials = {
    for stage in ["dev", "prod"] : stage => {
      namespace               = "olf-${stage}"
      credentials_secret_name = "${stage}-s3-creds"
      bronze_bucket_name      = "${stage}-bronze"
      silver_bucket_name      = "${stage}-silver"
      gold_bucket_name        = "${stage}-gold"
      ops_bucket_name         = "ops"
    }
  }
  log_reader_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "log-reader-s3-creds"
    ops_bucket_name         = "ops"
    prefixes                = ["activations/dev/logs/k8s/", "platform/logs/v2/"]
  }
  quality_reader_credentials = {
    for stage in ["dev", "prod"] : stage => {
      namespace               = "olf-system"
      credentials_secret_name = "quality-reader-${stage}-s3-creds"
      ops_bucket_name         = "ops"
    }
  }
  quality_sync_credentials = {
    dev = {
      namespace               = "olf-dev"
      credentials_secret_name = "quality-sync-dev-s3-creds"
      ops_bucket_name         = "ops"
    }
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
  # Two stages with alert receivers need more statements on ops than Scaleway accepts (#1947); a run below enables
  # them and expects the refusal.
  alerts_credentials             = null
  alert_state_reader_credentials = null
}

# The root hands the store what the identities module returns, so each file computes it the same way first.
run "identities" {
  command = plan

  module {
    source = "../identities"
  }
}

run "buckets_keep_their_data_on_destroy_by_default" {
  command = plan

  assert {
    condition     = alltrue([for bucket in scaleway_object_bucket.this : bucket.force_destroy == false])
    error_message = "force_destroy must default to false so teardown never deletes data"
  }
}

run "buckets_are_force_destroyed_when_the_operator_asks_for_it" {
  command = plan

  variables {
    force_destroy = true
  }

  assert {
    condition     = alltrue([for bucket in scaleway_object_bucket.this : bucket.force_destroy == true])
    error_message = "force_destroy must reach every bucket when set"
  }
}

run "every_identity_has_an_application_a_secret_and_a_grant" {
  command = apply

  assert {
    condition = toset(keys(scaleway_iam_application.this)) == toset([
      "openlakeforge-platform", "openlakeforge-dev", "openlakeforge-prod",
      "openlakeforge-platform-api-logs",
      "openlakeforge-platform-api-quality-dev", "openlakeforge-platform-api-quality-prod",
      "openlakeforge-quality-sync-dev",
      "openlakeforge-platform-api-audit", "openlakeforge-log-collector", "openlakeforge-platform-api-files",
    ])
    error_message = "one application per row of docs/reference/storage-identities.md that the variables enable"
  }

  assert {
    condition     = scaleway_iam_application.this["openlakeforge-dev"].name == "acme-openlakeforge-dev"
    error_message = "application names lead with the deployment name"
  }

  assert {
    condition = alltrue([
      for name, application in scaleway_iam_application.this : anytrue([
        for policy in values(scaleway_object_bucket_policy.this) : strcontains(policy.policy, "application_id:${application.id}")
      ])
    ])
    error_message = "every identity must be granted something in at least one bucket policy"
  }

  assert {
    condition = toset([
      output.identities.log_reader_secret_name, output.identities.audit_writer_secret_name, output.identities.log_collector_secret_name,
      output.identities.files_secret_name,
      output.identities.quality_reader_secret_names["dev"], output.identities.quality_reader_secret_names["prod"],
      output.identities.quality_sync_secret_names["dev"], output.identities.stage_credentials["dev"].credentials_secret_name,
      output.identities.stage_credentials["prod"].credentials_secret_name, output.contract.credentials_secret_name,
      ]) == toset([
      "log-reader-s3-creds", "audit-s3-creds", "log-collector-s3-creds", "files-s3-creds",
      "quality-reader-dev-s3-creds", "quality-reader-prod-s3-creds", "quality-sync-dev-s3-creds",
      "dev-s3-creds", "prod-s3-creds", "platform-s3-creds",
    ])
    error_message = "every identity's Secret name must reach its output"
  }
}

run "every_bucket_policy_grants_the_operator" {
  command = apply

  assert {
    condition     = toset(keys(scaleway_object_bucket_policy.this)) == toset(var.bucket_names)
    error_message = "one policy per bucket"
  }

  assert {
    condition = alltrue([
      for policy in values(scaleway_object_bucket_policy.this) :
      jsondecode(policy.policy).Statement[0].Principal.SCW == [var.admin_principal] && jsondecode(policy.policy).Statement[0].Action == ["s3:*"]
    ])
    error_message = "a bucket policy denies whoever it does not list, so each must grant admin_principal everything first"
  }
}

run "every_bucket_carries_a_policy_because_the_iam_policy_alone_is_project_wide" {
  command = apply

  assert {
    condition     = alltrue([for name in keys(scaleway_object_bucket.this) : contains(keys(scaleway_object_bucket_policy.this), name)])
    error_message = "a bucket with no policy is open to every application's permission sets, project-wide"
  }
}

run "each_application_has_a_project_scoped_iam_policy_sized_to_its_row" {
  command = apply

  assert {
    condition = alltrue([
      for policy in values(scaleway_iam_policy.this) : toset(policy.rule[0].project_ids) == toset([var.project_id])
    ])
    error_message = "an IAM policy is scoped to the project, never the organization"
  }

  assert {
    condition     = toset(scaleway_iam_policy.this["openlakeforge-platform-api-logs"].rule[0].permission_set_names) == toset(["ObjectStorageBucketsRead", "ObjectStorageObjectsRead"])
    error_message = "a read-only row gets read permission sets and no write or delete"
  }

  assert {
    condition     = toset(scaleway_iam_policy.this["openlakeforge-dev"].rule[0].permission_set_names) == toset(["ObjectStorageBucketsRead", "ObjectStorageObjectsRead", "ObjectStorageObjectsWrite", "ObjectStorageObjectsDelete"])
    error_message = "a row that writes also deletes"
  }

  assert {
    condition     = !contains(scaleway_iam_policy.this["openlakeforge-log-collector"].rule[0].permission_set_names, "ObjectStorageObjectsRead")
    error_message = "a write-only row gets no read permission set"
  }
}

run "a_stage_key_reaches_only_its_own_buckets_and_ops_prefix" {
  command = apply

  assert {
    condition = toset(flatten([
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : statement.Resource
      if contains(statement.Principal.SCW, "application_id:dddddddd-dddd-4ddd-8ddd-dddddddddddd")
    ])) == toset(["ops/activations/dev/*", "ops"])
    error_message = "the dev key may use only ops/activations/dev/ and list the ops bucket"
  }

  assert {
    condition     = !strcontains(scaleway_object_bucket_policy.this["prod-gold"].policy, "dddddddd-dddd-4ddd-8ddd-dddddddddddd")
    error_message = "the dev key must not appear in a prod bucket's policy"
  }

  assert {
    condition = toset(flatten([
      for statement in jsondecode(scaleway_object_bucket_policy.this["dev-gold"].policy).Statement : statement.Resource
      if contains(statement.Principal.SCW, "application_id:dddddddd-dddd-4ddd-8ddd-dddddddddddd")
    ])) == toset(["dev-gold/*", "dev-gold"])
    error_message = "the dev key has the whole dev-gold bucket"
  }
}

run "a_prefix_scoped_key_lists_only_its_prefixes_and_a_whole_bucket_key_lists_all" {
  command = apply

  assert {
    condition = [
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : statement.Condition.StringLike["s3:prefix"]
      if contains(statement.Principal.SCW, "application_id:dddddddd-dddd-4ddd-8ddd-dddddddddddd") && statement.Action == ["s3:ListBucket"]
    ] == [["activations/dev/*"]]
    error_message = "the dev key lists the ops bucket only under activations/dev/"
  }

  assert {
    condition = alltrue([
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement :
      !contains(keys(statement), "Condition")
      if contains(statement.Principal.SCW, "application_id:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") && contains(statement.Action, "s3:ListBucket")
    ])
    error_message = "a key granted the whole bucket lists it without a condition"
  }

  assert {
    condition = length([
      for statement in jsondecode(scaleway_object_bucket_policy.this["dev-gold"].policy).Statement : statement
      if contains(statement.Principal.SCW, "application_id:dddddddd-dddd-4ddd-8ddd-dddddddddddd") && contains(statement.Action, "s3:ListBucket") && !contains(keys(statement), "Condition")
    ]) == 1
    error_message = "the dev key lists its own dev-gold bucket without a condition"
  }
}

# #1947: the listing is the stage key's statement; what the reconciler reads and writes stays its own two prefixes.
run "the_quality_reconciler_shares_its_stage_listing_and_nothing_else" {
  command = apply

  assert {
    condition = [
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : statement
      if contains(statement.Principal.SCW, "application_id:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb") && contains(statement.Action, "s3:ListBucket")
      ] == [{
        Effect    = "Allow"
        Principal = { SCW = ["application_id:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "application_id:dddddddd-dddd-4ddd-8ddd-dddddddddddd"] }
        Action    = ["s3:ListBucket"]
        Resource  = ["ops"]
        Condition = { StringLike = { "s3:prefix" = ["activations/dev/*"] } }
    }]
    error_message = "the dev reconciler lists activations/dev/ through the dev key's one listing statement"
  }

  assert {
    condition = toset(flatten([
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : [
        for action in statement.Action : "${action} ${join(",", statement.Resource)}"
      ] if contains(statement.Principal.SCW, "application_id:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb") && !contains(statement.Action, "s3:ListBucket")
      ])) == toset(concat(
      ["s3:GetObject ops/activations/dev/run-artifacts/quality/*"],
      [for action in ["GetObject", "PutObject", "DeleteObject", "AbortMultipartUpload"] : "s3:${action} ops/activations/dev/quality-sync/*"],
    ))
    error_message = "the dev reconciler still reads only the quality evidence and writes only quality-sync/"
  }
}

run "a_write_only_key_can_neither_read_nor_list" {
  command = apply

  assert {
    condition = length([
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : statement
      if contains(statement.Principal.SCW, "application_id:cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    ]) == 1
    error_message = "the log collector has one statement for its v2 prefixes and no listing"
  }

  assert {
    condition = alltrue(flatten([
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : [
        for action in statement.Action : startswith(action, "s3:Put") || startswith(action, "s3:Delete") || startswith(action, "s3:Abort")
      ] if contains(statement.Principal.SCW, "application_id:cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    ]))
    error_message = "the log collector may only write"
  }
}

run "every_bucket_policy_fits_scaleways_limit" {
  command = apply

  assert {
    condition     = alltrue([for policy in values(scaleway_object_bucket_policy.this) : length(jsondecode(policy.policy).Statement) <= 10])
    error_message = "Scaleway refuses a bucket policy of more than 10 statements (#1947)"
  }

  assert {
    condition = length([
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : statement
      if contains(statement.Principal.SCW, "application_id:dddddddd-dddd-4ddd-8ddd-dddddddddddd")
    ]) == 2
    error_message = "the dev key's grants on ops are one statement for its objects and one for its listing"
  }
}

run "the_platform_api_keys_share_the_files_grant_only_where_they_have_a_grant" {
  command = apply

  assert {
    condition = length([
      for statement in jsondecode(scaleway_object_bucket_policy.this["ops"].policy).Statement : statement
      if contains(statement.Principal.SCW, "application_id:eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")
      && contains(statement.Principal.SCW, "application_id:ffffffff-ffff-4fff-8fff-ffffffffffff")
    ]) == 1
    error_message = "the log reader shares the files key's ops statement: one pod holds both keys"
  }

  assert {
    condition     = !strcontains(scaleway_object_bucket_policy.this["dev-bronze"].policy, "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")
    error_message = "the log reader has no grant on dev-bronze, so the files key's grant there must not carry it"
  }

  assert {
    condition     = toset(scaleway_iam_policy.this["openlakeforge-platform-api-logs"].rule[0].permission_set_names) == toset(["ObjectStorageBucketsRead", "ObjectStorageObjectsRead"])
    error_message = "the log reader's IAM permission sets still keep it read-only"
  }
}

run "identities_with_alerts" {
  command = plan

  module {
    source = "../identities"
  }

  variables {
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
}

run "alert_receivers_on_two_stages_exceed_scaleways_limit" {
  command = plan

  variables {
    identities = run.identities_with_alerts
  }

  expect_failures = [scaleway_object_bucket_policy.this]
}

run "the_platform_key_cannot_rewrite_a_bucket_policy" {
  command = apply

  assert {
    condition = alltrue(flatten([
      for policy in values(scaleway_object_bucket_policy.this) : [
        for statement in jsondecode(policy.policy).Statement : [
          for action in statement.Action : !strcontains(action, "Policy") && action != "s3:*"
        ] if contains(statement.Principal.SCW, "application_id:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
      ]
    ]))
    error_message = "Polaris's key holds object access, not the right to widen its own grant"
  }
}

run "a_grant_on_a_bucket_nobody_creates_is_refused" {
  command = plan

  variables {
    bucket_names = ["dev-bronze"]
  }

  expect_failures = [scaleway_object_bucket_policy.this]
}

run "no_key_value_exists_in_terraform" {
  command = apply

  assert {
    condition     = module.key_job.job.spec[0].template[0].spec[0].container[0].env[0].value_from[0].secret_key_ref[0].name == "scaleway-operator"
    error_message = "the operator's key reaches the Job as a Secret reference"
  }

  assert {
    condition     = try(module.key_job.job.spec[0].template[0].spec[0].container[0].env[0].value, null) == null
    error_message = "the operator's key must never be a value in the Job"
  }

  assert {
    condition     = !strcontains(jsonencode(output.contract), "secret_key") && !strcontains(jsonencode(output.identities.stage_credentials), "secret_key")
    error_message = "the contract names Secrets and keys of Secrets, never a key"
  }

  assert {
    condition     = !can(output.contract.sts_endpoint) && output.contract.path_style_access && output.contract.endpoint == "https://s3.fr-par.scw.cloud"
    error_message = "Scaleway has no STS and is addressed path-style at its regional endpoint"
  }
}

run "identities_with_a_shared_engine" {
  command = plan

  module {
    source = "../identities"
  }

  variables {
    stage_credentials = {
      dev = {
        namespace               = "olf-dev"
        extra_namespaces        = ["olf-system", "olf-dev"]
        credentials_secret_name = "dev-s3-creds"
        bronze_bucket_name      = "dev-bronze"
        silver_bucket_name      = "dev-silver"
        gold_bucket_name        = "dev-gold"
        ops_bucket_name         = "ops"
      }
    }
    quality_reader_credentials = {}
    quality_sync_credentials   = {}
    log_reader_credentials     = null
    audit_writer_credentials   = null
    log_collector_credentials  = null
    alerts_credentials         = null
    files_credentials          = null
  }
}

run "a_stage_secret_is_also_written_where_a_shared_engine_reads_it" {
  command = apply

  variables {
    identities = run.identities_with_a_shared_engine
  }

  assert {
    condition     = toset(keys(module.key_job.roles)) == toset(["olf-system", "olf-dev"])
    error_message = "the Job may write the stage's Secret in its own namespace and in each extra one, once"
  }
}

run "the_job_runs_where_the_operator_secret_is" {
  command = apply

  variables {
    operator_secret_namespace = "olf-operator"
  }

  assert {
    condition     = module.key_job.job.metadata[0].namespace == "olf-operator" && module.key_job.service_account.metadata[0].namespace == "olf-operator"
    error_message = "a pod reads only Secrets of its own namespace"
  }

  assert {
    condition     = alltrue([for binding in values(module.key_job.role_bindings) : binding.subject[0].namespace == "olf-operator"])
    error_message = "each namespace's Role is bound to the Job's ServiceAccount"
  }
}

run "the_operator_principal_is_validated" {
  command = plan

  variables {
    admin_principal = "the operator"
  }

  expect_failures = [var.admin_principal]
}

run "tags_reach_the_buckets_as_a_map_and_the_applications_as_key_value_strings" {
  command = plan

  variables {
    tags = { owner = "data-platform" }
  }

  assert {
    condition     = scaleway_object_bucket.this["dev-bronze"].tags == tomap({ owner = "data-platform" })
    error_message = "a bucket takes the tags as a map"
  }

  assert {
    condition     = contains(scaleway_iam_application.this["openlakeforge-platform"].tags, "owner=data-platform")
    error_message = "an IAM application takes each tag as key=value"
  }
}

run "unfinished_uploads_are_aborted_everywhere_and_only_the_named_ops_prefixes_expire" {
  command = plan

  variables {
    object_retention = {
      bucket         = "ops"
      days_by_prefix = { "activations/dev/logs/v2/" = 90, "platform/logs/v2/" = 90, "alerts/history/" = 30 }
    }
  }

  assert {
    condition = alltrue([
      for bucket in scaleway_object_bucket.this : length([
        for rule in bucket.lifecycle_rule : rule
        if rule.enabled && rule.abort_incomplete_multipart_upload_days == 7 && try(coalesce(rule.prefix), "") == "" && length(rule.expiration) == 0
      ]) == 1
    ])
    error_message = "every bucket aborts uploads left unfinished for 7 days, and that rule expires no object"
  }

  assert {
    condition = { for rule in scaleway_object_bucket.this["ops"].lifecycle_rule : rule.prefix => rule.expiration[0].days if length(rule.expiration) > 0 } == {
      "activations/dev/logs/v2/" = 90
      "platform/logs/v2/"        = 90
      "alerts/history/"          = 30
    }
    error_message = "the ops bucket expires exactly the prefixes it is given"
  }

  assert {
    condition     = alltrue([for name, bucket in scaleway_object_bucket.this : length(bucket.lifecycle_rule) == 1 if name != "ops"])
    error_message = "no medallion bucket expires an object"
  }

  # A rule reaches alerts/state/ when either prefix starts the other; no prefix is the whole bucket.
  assert {
    condition = alltrue(flatten([
      for bucket in scaleway_object_bucket.this : [
        for rule in bucket.lifecycle_rule :
        !startswith("alerts/state/", try(coalesce(rule.prefix), "")) && !startswith(try(coalesce(rule.prefix), ""), "alerts/state/")
        if length(rule.expiration) > 0
      ]
    ]))
    error_message = "no rule may expire alerts/state/, which holds the open incidents"
  }
}

run "a_prefix_that_is_not_a_directory_is_refused" {
  command = plan

  variables {
    object_retention = { bucket = "ops", days_by_prefix = { "alerts/" = 30, "" = 30 } }
  }

  expect_failures = [var.object_retention]
}
