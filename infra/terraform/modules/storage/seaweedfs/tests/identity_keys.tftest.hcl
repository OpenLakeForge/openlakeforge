# The keys the platform API, the alert evaluator and the quality reconcilers get: each reaches its own prefix of the ops
# bucket only, and the credentials Job both mints its Secret and may read it. The alert state key (#1258) may Read and
# List the evaluator's state prefix; the evaluator's key (ADR 0023, decision 3) exists only with a receiver; a quality
# reader (#1186) reads its own stage's quality manifests; a reconciler (ADR 0007) also writes its own `quality-sync/`.

mock_provider "kubernetes" {}
mock_provider "helm" {}

variables {
  identities = run.identities

  namespace               = "olf-system"
  base_values_file        = "tests/fixtures/values.yaml"
  storage_sizes_file      = "tests/fixtures/sizes.yaml"
  bucket_names            = ["ops"]
  region                  = "us-east-1"
  credentials_secret_name = "seaweedfs-s3-creds"
  alert_state_reader_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "platform-api-alert-state-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "alerts/state/"
  }
  alerts_credentials = {
    namespace               = "olf-system"
    credentials_secret_name = "alert-evaluator-s3-creds"
    ops_bucket_name         = "ops"
    prefix                  = "alerts/"
    quality_prefixes        = ["activations/dev/run-artifacts/quality/"]
    policy_stages           = ["dev"]
  }
  quality_reader_credentials = {
    dev = {
      namespace               = "olf-system"
      credentials_secret_name = "platform-api-quality-reader-dev-s3-creds"
      ops_bucket_name         = "ops"
    }
    prod = {
      namespace               = "olf-system"
      credentials_secret_name = "platform-api-quality-reader-prod-s3-creds"
      ops_bucket_name         = "ops"
    }
  }
  quality_sync_credentials = {
    dev = {
      namespace               = "olf-system"
      credentials_secret_name = "quality-reconciler-dev-s3-creds"
      ops_bucket_name         = "ops"
    }
    prod = {
      namespace               = "olf-system"
      credentials_secret_name = "quality-reconciler-prod-s3-creds"
      ops_bucket_name         = "ops"
    }
  }
}

# The root hands the store what the identities module returns, so each file computes it the same way first.
run "identities" {
  command = plan

  module {
    source = "../identities"
  }
}

run "the_key_reads_and_lists_only_the_state_prefix" {
  command = plan

  assert {
    condition = (
      { for i in jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0]) : i.name => i.actions if i.name == "openlakeforge-platform-api-alerts" }
      == { "openlakeforge-platform-api-alerts" = ["Read:ops/alerts/state/*", "List:ops/alerts/state/*"] }
    )
    error_message = "the alert state key must hold Read and List on the state prefix only, never Write"
  }

  assert {
    condition     = strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "platform-api-alert-state-s3-creds=olf-system")
    error_message = "the Job mints the alert state Secret"
  }

  assert {
    condition     = anytrue([for rule in kubernetes_role_v1.credentials["olf-system"].rule : contains(coalesce(rule.resource_names, []), "platform-api-alert-state-s3-creds") && contains(rule.verbs, "get")])
    error_message = "the Job may read the alert state Secret"
  }

  assert {
    condition     = output.identities.alert_state_reader_secret_name == "platform-api-alert-state-s3-creds"
    error_message = "the platform API reads the Secret name through the output"
  }
}

run "a_receiver_gets_a_minted_and_readable_key" {
  command = plan

  variables {
    base_values_file   = "tests/values.yaml"
    storage_sizes_file = "tests/sizes.yaml"
  }

  assert {
    condition     = strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "alert-evaluator-s3-creds=olf-system")
    error_message = "the Job mints the alerts Secret"
  }

  assert {
    condition     = anytrue([for rule in kubernetes_role_v1.credentials["olf-system"].rule : contains(coalesce(rule.resource_names, []), "alert-evaluator-s3-creds") && contains(rule.verbs, "get")])
    error_message = "the Job may read the alerts Secret"
  }

  assert {
    condition = (
      strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "Write:ops/alerts/*")
      && contains(one([for i in jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0]) : i.actions if i.name == "openlakeforge-alerts"]), "Read:ops/activations/dev/run-artifacts/quality/*")
      && !strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "Write:ops/activations/dev/run-artifacts/quality/*")
    )
    error_message = "read-write on its own prefix, read-only on the quality manifests"
  }

  # ADR 0023, decision 10: the alert policy is read from the active revision, read-only and without List.
  assert {
    condition = (
      strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "Read:ops/activations/dev/ACTIVE.json*")
      && strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "Read:ops/activations/dev/revisions/*")
      && strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "Read:ops/project/revisions/*")
    )
    error_message = "the evaluator reads each stage's pointer and activations and the frozen revisions"
  }

  assert {
    condition = (
      !strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "Write:ops/project")
      && !strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "List:ops/project")
      && !strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "Write:ops/activations/dev/ACTIVE.json")
      && !strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "List:ops/activations/dev/revisions")
    )
    error_message = "the policy grant is Read only: no Write, no List"
  }

  assert {
    condition     = output.identities.alerts_secret_name == "alert-evaluator-s3-creds"
    error_message = "the consumer reads the Secret name through the output"
  }
}

run "each_stage_reads_and_lists_only_its_own_quality_prefix" {
  command = plan

  assert {
    condition = (
      { for i in jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0]) : i.name => i.actions if startswith(i.name, "openlakeforge-platform-api-quality-") }
      == {
        "openlakeforge-platform-api-quality-dev" = [
          "Read:ops/activations/dev/run-artifacts/quality/*",
          "List:ops/activations/dev/run-artifacts/quality/*",
        ]
        "openlakeforge-platform-api-quality-prod" = [
          "Read:ops/activations/prod/run-artifacts/quality/*",
          "List:ops/activations/prod/run-artifacts/quality/*",
        ]
      }
    )
    error_message = "a quality reader must hold Read and List on its own stage's quality prefix only, never Write"
  }

  assert {
    condition     = output.identities.quality_reader_secret_names == tomap({ dev = "platform-api-quality-reader-dev-s3-creds", prod = "platform-api-quality-reader-prod-s3-creds" })
    error_message = "the platform API needs each stage's Secret name"
  }
}

run "each_stage_writes_only_its_own_quality_sync_prefix" {
  command = plan

  assert {
    condition = (
      { for i in jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0]) : i.name => i.actions if startswith(i.name, "openlakeforge-quality-sync-") }
      == {
        "openlakeforge-quality-sync-dev" = [
          "Read:ops/activations/dev/run-artifacts/quality/*",
          "List:ops/activations/dev/run-artifacts/quality/*",
          "Read:ops/activations/dev/quality-sync/*",
          "Write:ops/activations/dev/quality-sync/*",
          "List:ops/activations/dev/quality-sync/*",
        ]
        "openlakeforge-quality-sync-prod" = [
          "Read:ops/activations/prod/run-artifacts/quality/*",
          "List:ops/activations/prod/run-artifacts/quality/*",
          "Read:ops/activations/prod/quality-sync/*",
          "Write:ops/activations/prod/quality-sync/*",
          "List:ops/activations/prod/quality-sync/*",
        ]
      }
    )
    error_message = "a reconciler key reads its stage's manifests and writes only its stage's quality-sync prefix, never the manifests"
  }

  assert {
    condition = alltrue([
      for i in jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0]) :
      !anytrue([for action in i.actions : startswith(action, "Write:") && !strcontains(action, "/quality-sync/")])
      if startswith(i.name, "openlakeforge-quality-sync-")
    ])
    error_message = "a reconciler key must hold Write on its quality-sync prefix alone"
  }

  assert {
    condition     = output.identities.quality_sync_secret_names == tomap({ dev = "quality-reconciler-dev-s3-creds", prod = "quality-reconciler-prod-s3-creds" })
    error_message = "the reconciler needs each stage's Secret name"
  }
}

run "the_job_mints_each_stage_secret_in_the_namespace_that_reads_it" {
  command = plan

  assert {
    condition     = strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "quality-reconciler-dev-s3-creds=olf-system")
    error_message = "the credentials Job must create the reconciler's Secret in its own namespace"
  }
}

run "identities_without_consumers" {
  command = plan

  module {
    source = "../identities"
  }

  variables {
    alert_state_reader_credentials = null
    alerts_credentials             = null
    quality_reader_credentials     = {}
    quality_sync_credentials       = {}
  }
}

run "no_key_is_minted_unless_asked_for" {
  command = plan

  variables {
    identities = run.identities_without_consumers
  }

  assert {
    condition     = [for i in jsondecode(regex("identities='(.*)'", kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0])[0]) : i.name] == ["openlakeforge-platform"]
    error_message = "without the consumers the Job mints the platform identity alone"
  }

  # RBAC cannot scope `create` by name, so that rule sets no resource_names, and
  # from hashicorp/kubernetes 3.x an unset resource_names is unknown at plan:
  # left in, it makes the whole condition unknown. Every other rule is checked.
  assert {
    condition = (
      keys(kubernetes_role_v1.credentials) == ["olf-system"]
      && toset(flatten([
        for rule in kubernetes_role_v1.credentials["olf-system"].rule : coalesce(rule.resource_names, [])
        if contains(rule.resources, "secrets") && !(length(rule.verbs) == 1 && contains(rule.verbs, "create"))
      ])) == toset(["seaweedfs-s3-creds", "seaweedfs-s3-auth"])
    )
    error_message = "without the consumers the Job may read the platform Secret and the auth config alone"
  }
}
