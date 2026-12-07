# The Job that makes the buckets and the keys (ADR 0014): Terraform hands it names, policies and a reference to the
# operator's API Secret, never a value. Its script is tested against fakes in tools/olf/tests/infra/test_ovhcloud_credentials_job.py.

mock_provider "kubernetes" {}

variables {
  namespace                   = "olf-system"
  job_namespace               = "olf-operator"
  service_name                = "0123456789abcdef0123456789abcdef"
  region                      = "gra"
  deployment_name             = "demo"
  api_credentials_secret_name = "ovh-api"
  bucket_names                = ["dev-bronze", "ops"]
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

run "the_job_reads_the_operator_secret_by_reference_and_holds_no_value" {
  command = plan

  assert {
    condition = (
      [for env in kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].env : env.name]
      == ["OVH_CLIENT_ID", "OVH_CLIENT_SECRET"]
      && alltrue([
        for env in kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].env :
        env.value == null && env.value_from[0].secret_key_ref[0].name == "ovh-api" && env.value_from[0].secret_key_ref[0].key == env.name
      ])
    )
    error_message = "the API credentials reach the pod as secret_key_ref to the operator's Secret, never as a literal"
  }

  assert {
    condition     = strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].image, "@sha256:")
    error_message = "the Job image is pinned by digest"
  }
}

run "the_script_carries_every_identity_with_its_policy_platform_first" {
  command = plan

  assert {
    condition = (
      jsonencode(jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0])) == jsonencode(output.identities)
      && output.identities[0].name == "openlakeforge-platform"
      && length(output.identities) == 3
    )
    error_message = "the Job gets exactly the identities the module outputs, and the platform key (which makes the buckets) is the first"
  }

  assert {
    condition     = strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "https://s3.gra.io.cloud.ovh.net") && strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "dev-bronze ops")
    error_message = "the buckets and the endpoint are the module's inputs, never derived in the script"
  }
}

run "the_job_and_its_service_account_run_in_the_job_namespace_not_the_platform_one" {
  command = plan

  assert {
    condition = (
      kubernetes_job_v1.credentials.metadata[0].namespace == "olf-operator"
      && kubernetes_service_account_v1.credentials.metadata[0].namespace == "olf-operator"
      && alltrue([for binding in values(kubernetes_role_binding_v1.credentials) : binding.subject[0].namespace == "olf-operator"])
    )
    error_message = "the Job, its ServiceAccount and the role subjects sit in job_namespace, which the platform root never creates"
  }
}

run "the_job_may_create_secrets_and_read_only_its_own" {
  command = plan

  assert {
    condition     = keys(kubernetes_role_v1.credentials) == ["olf-dev", "olf-system"]
    error_message = "one Role per namespace that receives a Secret"
  }

  assert {
    condition = (
      anytrue([for rule in kubernetes_role_v1.credentials["olf-system"].rule : contains(rule.verbs, "create")])
      && jsonencode([for rule in kubernetes_role_v1.credentials["olf-system"].rule : sort(rule.resource_names) if contains(rule.verbs, "get")][0])
      == jsonencode(["ovhcloud-s3-creds", "platform-api-audit-writer-s3-creds"])
    )
    error_message = "get is limited to the Secrets this Job owns in the namespace"
  }

  assert {
    condition     = !anytrue(flatten([for role in values(kubernetes_role_v1.credentials) : [for rule in role.rule : contains(rule.verbs, "list") || contains(rule.verbs, "delete")]]))
    error_message = "the Job never lists or deletes a Secret"
  }
}

run "an_apostrophe_in_the_identities_is_refused_before_the_job" {
  command = plan

  variables {
    audit_writer_credentials = {
      namespace               = "olf-system"
      credentials_secret_name = "platform-api-audit-writer-s3-creds"
      ops_bucket_name         = "ops"
      prefix                  = "audit/team's/"
    }
  }

  expect_failures = [kubernetes_job_v1.credentials]
}
