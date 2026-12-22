mock_provider "kubernetes" {}
mock_provider "helm" {}

variables {
  stage                   = "dev"
  namespace               = "olf-dev-query"
  profile_name            = "test"
  gateway_service_account = "query-gateway"
  gateway_namespace       = "olf-system"
  image                   = "duckdb-query:test"
  cluster_issuer_name     = "local-ca"
  allowed_directories     = ["s3://olf-dev-silver/", "http://polaris.olf-system:8181/api/catalog"]
}

run "only_the_gateway_manages_claims" {
  command = plan

  assert {
    condition = (
      length(kubernetes_role_v1.gateway.rule) == 1
      && kubernetes_role_v1.gateway.rule[0].resources == toset(["sandboxclaims"])
      && kubernetes_role_v1.gateway.rule[0].verbs == toset(["get", "list", "create", "patch"])
      && kubernetes_role_v1.gateway.metadata[0].namespace == "olf-dev-query"
    )
    error_message = "the gateway's Role covers sandboxclaims and nothing else: no pods, sandboxes, Secrets, delete or exec"
  }

  assert {
    condition = (
      length(kubernetes_role_binding_v1.gateway.subject) == 1
      && kubernetes_role_binding_v1.gateway.subject[0].kind == "ServiceAccount"
      && kubernetes_role_binding_v1.gateway.subject[0].name == "query-gateway"
      && kubernetes_role_binding_v1.gateway.subject[0].namespace == "olf-system"
    )
    error_message = "the Role is bound to the gateway's ServiceAccount alone"
  }
}

run "the_namespace_is_no_stage" {
  command = plan

  variables {
    pod_security_labels = { "pod-security.kubernetes.io/enforce" = "restricted" }
  }

  assert {
    condition = (
      !contains(keys(kubernetes_namespace_v1.query.metadata[0].labels), "openlakeforge.io/stage")
      && kubernetes_namespace_v1.query.metadata[0].labels["openlakeforge.io/scope"] == "query"
      && kubernetes_namespace_v1.query.metadata[0].labels["openlakeforge.io/query-stage"] == "dev"
      && kubernetes_namespace_v1.query.metadata[0].labels["pod-security.kubernetes.io/enforce"] == "restricted"
    )
    error_message = "a stage label would make the stage rows of the flow table select the namespace"
  }
}
