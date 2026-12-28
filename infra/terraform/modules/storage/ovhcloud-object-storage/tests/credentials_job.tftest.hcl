# The Job that makes the buckets and the keys (ADR 0014): Terraform hands it names, policies and a reference to the
# operator's API Secret, never a value. Its script is tested against fakes in tools/olf/tests/infra/test_ovhcloud_credentials_job.py.

mock_provider "kubernetes" {}

variables {
  identities = run.identities

  namespace                   = "olf-system"
  job_namespace               = "olf-operator"
  service_name                = "0123456789abcdef0123456789abcdef"
  region                      = "gra"
  deployment_name             = "demo"
  api_credentials_secret_name = "ovh-api"
  bucket_names                = ["dev-bronze", "ops"]
  credentials_secret_name     = "ovhcloud-s3-creds"
  stage_credentials = {
    dev = {
      namespace               = "olf-dev"
      credentials_secret_name = "ovh-dev-s3-creds"
      bronze_bucket_name      = "dev-bronze"
      silver_bucket_name      = "dev-bronze"
      gold_bucket_name        = "dev-bronze"
      ops_bucket_name         = "ops"
    }
  }
  audit_writer_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "platform-api-audit-writer-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "audit/platform-api/"
  }
}

# The root hands the store what the identities module returns, so each file computes it the same way first.
run "identities" {
  command = plan

  module {
    source = "../identities"
  }
}

run "the_job_reads_the_operator_secret_by_reference_and_holds_no_value" {
  command = plan

  assert {
    condition = (
      [for env in module.key_job.job.spec[0].template[0].spec[0].container[0].env : env.name]
      == ["OVH_CLIENT_ID", "OVH_CLIENT_SECRET"]
      && alltrue([
        for env in module.key_job.job.spec[0].template[0].spec[0].container[0].env :
        env.value == null && env.value_from[0].secret_key_ref[0].name == "ovh-api" && env.value_from[0].secret_key_ref[0].key == env.name
      ])
    )
    error_message = "the API credentials reach the pod as secret_key_ref to the operator's Secret, never as a literal"
  }

  assert {
    condition     = strcontains(module.key_job.job.spec[0].template[0].spec[0].container[0].image, "@sha256:")
    error_message = "the Job image is pinned by digest"
  }
}

run "the_script_carries_every_identity_platform_first_and_every_policy" {
  command = plan

  assert {
    condition = (
      [for identity in jsondecode(regex("identities='(.*)'", module.key_job.job.spec[0].template[0].spec[0].container[0].args[0])[0]) : [identity.name, identity.owner, identity.secret]]
      == [for identity in local.identities : [identity.name, identity.description, identity.secret]]
      && local.identities[0].name == "openlakeforge-platform"
      && length(local.identities) == 3
    )
    error_message = "the Job gets exactly the identities the module outputs (its owner is the user's description until the Job finds the user), and the platform key (which makes the buckets) is the first"
  }

  assert {
    condition = (
      jsondecode(regex("(?s)<<'POLICIES'\\n(.*?)\\nPOLICIES", module.key_job.job.spec[0].template[0].spec[0].container[0].args[0])[0])
      == { for identity in local.identities : identity.name => identity.policy }
    )
    error_message = "the Job gets the policy of every identity, by name"
  }

  assert {
    condition     = strcontains(module.key_job.job.spec[0].template[0].spec[0].container[0].args[0], "https://s3.gra.io.cloud.ovh.net") && strcontains(module.key_job.job.spec[0].template[0].spec[0].container[0].args[0], "dev-bronze ops")
    error_message = "the buckets and the endpoint are the module's inputs, never derived in the script"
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
    condition = (
      jsondecode(regex("(?s)<<'LIFECYCLES'\\n(.*?)\\nLIFECYCLES", module.key_job.job.spec[0].template[0].spec[0].container[0].args[0])[0])
      == jsondecode(jsonencode(local.lifecycle_configurations))
    )
    error_message = "the Job gets the lifecycle configuration of every bucket, by name"
  }

  assert {
    condition = alltrue([
      for bucket in ["dev-bronze", "ops"] : length([
        for rule in local.lifecycle_configurations[bucket].Rules : rule
        if rule.Status == "Enabled" && rule.Filter.Prefix == "" && try(rule.AbortIncompleteMultipartUpload.DaysAfterInitiation, 0) == 7 && !can(rule.Expiration)
      ]) == 1
    ])
    error_message = "every bucket aborts uploads left unfinished for 7 days, and that rule expires no object"
  }

  # Exactly these prefixes, so never alerts/state/, which holds the open incidents.
  assert {
    condition = { for rule in local.lifecycle_configurations["ops"].Rules : rule.Filter.Prefix => rule.Expiration.Days if can(rule.Expiration) } == {
      "activations/dev/logs/v2/" = 90
      "platform/logs/v2/"        = 90
      "alerts/history/"          = 30
    }
    error_message = "the ops bucket expires exactly the prefixes it is given"
  }

  assert {
    condition     = length(local.lifecycle_configurations["dev-bronze"].Rules) == 1
    error_message = "no medallion bucket expires an object"
  }
}

run "a_prefix_that_is_not_a_directory_is_refused" {
  command = plan

  variables {
    object_retention = { bucket = "ops", days_by_prefix = { "alerts/" = 30, "" = 30 } }
  }

  expect_failures = [var.object_retention]
}

run "the_job_and_its_service_account_run_in_the_job_namespace_not_the_platform_one" {
  command = plan

  assert {
    condition = (
      module.key_job.job.metadata[0].namespace == "olf-operator"
      && module.key_job.service_account.metadata[0].namespace == "olf-operator"
      && alltrue([for binding in values(module.key_job.role_bindings) : binding.subject[0].namespace == "olf-operator"])
    )
    error_message = "the Job, its ServiceAccount and the role subjects sit in job_namespace, which the platform root never creates"
  }
}

run "the_job_may_create_secrets_and_read_or_delete_only_its_own" {
  command = plan

  assert {
    condition     = keys(module.key_job.roles) == ["olf-dev", "olf-system"]
    error_message = "one Role per namespace that receives a Secret"
  }

  assert {
    condition = (
      anytrue([for rule in module.key_job.roles["olf-system"].rule : contains(rule.verbs, "create")])
      && jsonencode([for rule in module.key_job.roles["olf-system"].rule : sort(rule.resource_names) if contains(rule.verbs, "get") && contains(rule.verbs, "delete")][0])
      == jsonencode(["ovhcloud-s3-creds", "platform-api-audit-writer-s3-creds"])
    )
    error_message = "get and delete are limited to the Secrets this Job owns in the namespace"
  }

  assert {
    condition     = !anytrue(flatten([for role in values(module.key_job.roles) : [for rule in role.rule : contains(rule.verbs, "list")]]))
    error_message = "the Job never lists Secrets"
  }
}
