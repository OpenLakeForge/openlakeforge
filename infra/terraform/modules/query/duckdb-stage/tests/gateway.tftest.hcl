mock_provider "kubernetes" {}
mock_provider "helm" {}

variables {
  stage               = "dev"
  namespace           = "olf-dev-query"
  profile_name        = "test"
  shared_namespace    = "olf-system"
  image               = "duckdb-query:test"
  gateway_image       = "query-gateway:test"
  bootstrap_job_image = "alpine/k8s:test"
  catalog_url         = "http://polaris.olf-system:8181/api/catalog"
  catalog_name        = "lakehouse_dev"
  ca_configmap_name   = "olf-local-ca"
  issuer_url          = "https://auth.example.test"
  jwks_url            = "http://dex.olf-system:5556/keys"
  audiences           = ["olf-cli"]
  cluster_issuer_name = "local-ca"
  allowed_directories = ["s3://olf-dev-silver/", "http://polaris.olf-system:8181/api/catalog"]
  agent_sandbox = {
    service_account = { name = "agent-sandbox-controller", namespace = "agent-sandbox-system" }
    cluster_roles   = ["agent-sandbox-controller", "agent-sandbox-controller-extensions"]
  }
}

run "the_gateway_serves_this_namespace_and_warehouse_with_the_label_the_flows_select" {
  command = plan

  assert {
    condition = (
      kubernetes_deployment_v1.gateway.metadata[0].namespace == "olf-dev-query"
      && kubernetes_deployment_v1.gateway.spec[0].replicas == "1"
      && kubernetes_deployment_v1.gateway.spec[0].template[0].metadata[0].labels["app.kubernetes.io/name"] == "query-gateway"
      && kubernetes_deployment_v1.gateway.spec[0].template[0].spec[0].service_account_name == "query-gateway"
      && kubernetes_service_v1.gateway.spec[0].selector["app.kubernetes.io/name"] == "query-gateway"
    )
    error_message = "one gateway replica per stage, labelled and named as release/network-flows.yaml and the Role expect"
  }

  assert {
    condition = (
      { for e in kubernetes_deployment_v1.gateway.spec[0].template[0].spec[0].container[0].env : e.name => e.value } == {
        OPENLAKEFORGE_QUERY_GATEWAY_NAMESPACE    = "olf-dev-query"
        OPENLAKEFORGE_QUERY_GATEWAY_POOL         = "duckdb-query"
        OPENLAKEFORGE_QUERY_GATEWAY_CATALOG_URL  = "http://polaris.olf-system:8181/api/catalog"
        OPENLAKEFORGE_QUERY_GATEWAY_CATALOG_NAME = "lakehouse_dev"
        OPENLAKEFORGE_QUERY_GATEWAY_CA_FILE      = "/ca/ca.crt"
        OPENLAKEFORGE_QUERY_GATEWAY_ISSUER_URL   = "https://auth.example.test"
        OPENLAKEFORGE_QUERY_GATEWAY_JWKS_URL     = "http://dex.olf-system:5556/keys"
        OPENLAKEFORGE_QUERY_GATEWAY_AUDIENCES    = "olf-cli"
        OPENLAKEFORGE_QUERY_GATEWAY_KEY_FILE     = "/key/key"
      }
    )
    error_message = "the gateway is configured for this stage's namespace, warehouse, issuer and key"
  }
}

run "the_gateway_runs_restricted_with_a_read_only_root" {
  command = plan

  assert {
    condition = (
      kubernetes_deployment_v1.gateway.spec[0].template[0].spec[0].container[0].security_context[0].read_only_root_filesystem == true
      && kubernetes_deployment_v1.gateway.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_deployment_v1.gateway.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop == tolist(["ALL"])
    )
    error_message = "the gateway holds the only Kubernetes right of the namespace, so it runs restricted"
  }
}

run "the_key_secret_is_minted_once_and_copied_to_the_shared_namespace_for_the_platform_api" {
  command = plan

  assert {
    condition = (
      kubernetes_job_v1.gateway_key.metadata[0].namespace == "olf-system"
      && output.gateway_key_secret_name == "olf-query-gateway-key-dev"
      && strcontains(kubernetes_job_v1.gateway_key.spec[0].template[0].spec[0].container[0].args[0], "kubectl create secret generic \"query-gateway-key\" -n \"olf-dev-query\"")
      && strcontains(kubernetes_job_v1.gateway_key.spec[0].template[0].spec[0].container[0].args[0], "exists; keeping it")
    )
    error_message = "the Job runs where the API server is reachable, keeps an existing key and writes both copies"
  }

  assert {
    condition = (
      kubernetes_role_v1.gateway_key_query.rule[1].resource_names == toset(["query-gateway-key"])
      && kubernetes_role_v1.gateway_key_shared.rule[1].resource_names == toset(["olf-query-gateway-key-dev"])
      && kubernetes_role_v1.gateway_key_query.rule[1].verbs == toset(["get"])
    )
    error_message = "the Job reads only the two Secrets it makes"
  }
}

run "the_issuer_is_required" {
  command = plan

  variables {
    issuer_url = null
  }

  expect_failures = [var.issuer_url]
}

run "a_recreated_query_namespace_gets_a_new_key_job" {
  command = apply

  override_resource {
    target = kubernetes_namespace_v1.query
    values = {
      metadata = { uid = "uid-two" }
    }
  }

  assert {
    condition = (
      kubernetes_job_v1.gateway_key.metadata[0].name == "${local.gateway_key_name}-${substr(sha256("${local.gateway_key_script}${var.bootstrap_job_image}uid-two"), 0, 10)}"
      && kubernetes_job_v1.gateway_key.metadata[0].name != "${local.gateway_key_name}-${substr(sha256("${local.gateway_key_script}${var.bootstrap_job_image}uid-one"), 0, 10)}"
    )
    error_message = "the Job name follows the query namespace's UID, so a recreated namespace gets its key published again"
  }
}
