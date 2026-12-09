# The Kubernetes side of the key Job: what the Job may touch and how the operator's key reaches it.
# The provider is mocked, so nothing here reaches a cluster.

mock_provider "kubernetes" {}

variables {
  release_name  = "acme"
  job_namespace = "olf-operator"
  image         = "registry.example/tools:1"
  job_label     = "test-credentials"
  timeout       = "5m"
  env           = [{ name = "PROVIDER_KEY", secret_name = "operator", secret_key = "key" }]
  resources = {
    requests = { cpu = "10m", memory = "32Mi" }
    limits   = { memory = "128Mi" }
  }
  identities = [
    { name = "platform", owner = "owner-a", secret = "platform-s3-creds", namespaces = ["olf-system", "olf-extra"] },
    { name = "dev", owner = "owner-b", secret = "dev-s3-creds", namespaces = ["olf-dev", "olf-system"] },
  ]
  provider_script = "mint() { :; }"
}

run "each_namespace_gets_a_role_that_reads_and_deletes_only_its_own_secrets" {
  command = apply

  assert {
    condition     = toset(keys(kubernetes_role_v1.credentials)) == toset(["olf-system", "olf-extra", "olf-dev"])
    error_message = "one Role per namespace that receives a Secret"
  }

  assert {
    condition     = kubernetes_role_v1.credentials["olf-system"].rule[0].verbs == toset(["create"]) && kubernetes_role_v1.credentials["olf-system"].rule[1].verbs == toset(["get", "delete"])
    error_message = "create is unscoped, get and delete are limited to resource_names"
  }

  assert {
    condition     = kubernetes_role_v1.credentials["olf-system"].rule[1].resource_names == toset(["platform-s3-creds", "dev-s3-creds"]) && kubernetes_role_v1.credentials["olf-extra"].rule[1].resource_names == toset(["platform-s3-creds"])
    error_message = "a Role names only the Secrets written in its namespace"
  }
}

run "the_job_reads_its_environment_by_secret_reference_only" {
  command = apply

  assert {
    condition     = kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].env[0].value_from[0].secret_key_ref[0].name == "operator"
    error_message = "the environment reaches the Job as a Secret reference"
  }

  assert {
    condition     = try(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].env[0].value, null) == null
    error_message = "no environment value may be a Terraform value"
  }

  assert {
    condition     = kubernetes_job_v1.credentials.metadata[0].namespace == "olf-operator" && kubernetes_job_v1.credentials.spec[0].template[0].metadata[0].labels["openlakeforge.io/job"] == "test-credentials"
    error_message = "the Job runs in job_namespace with the job label"
  }
}

run "an_apostrophe_in_an_identity_is_refused" {
  command = plan

  variables {
    identities = [
      { name = "plat'form", owner = "owner-a", secret = "platform-s3-creds", namespaces = ["olf-system"] },
    ]
  }

  expect_failures = [kubernetes_job_v1.credentials]
}

run "an_apostrophe_in_an_owner_is_refused" {
  command = plan

  variables {
    identities = [
      { name = "platform", owner = "openlakeforge:team's:platform", secret = "platform-s3-creds", namespaces = ["olf-system"] },
    ]
  }

  expect_failures = [kubernetes_job_v1.credentials]
}
