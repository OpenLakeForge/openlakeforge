# ADR 0026 D4: each stage's DuckDB pods run in a query namespace of their own, denied both ways, reached only by the
# query gateway and reaching only Polaris, the object store and DNS. Rows are F57 and F58 of release/network-flows.yaml,
# spelled out because a module test is copied away from the repository tree.

mock_provider "kubernetes" {}

variables {
  stage_namespaces        = { dev = "olf-dev", prod = "olf-prod" }
  query_namespaces        = { dev = "olf-dev-query", prod = "olf-prod-query" }
  shared_namespace        = "olf-system"
  log_collector_namespace = "olf-log-collector"
  apiserver_cidrs         = ["10.96.0.1/32"]
  node_cidrs              = ["172.18.0.2/32"]
  workloads = {
    duckdb-query  = { app = "duckdb-query" }
    query-gateway = { "app.kubernetes.io/name" = "query-gateway" }
    platform-api  = { "app.kubernetes.io/name" = "platform-api" }
    polaris       = { "app.kubernetes.io/name" = "polaris", "app.kubernetes.io/instance" = "polaris" }
  }
  flows = [
    {
      id    = "F57"
      from  = { scope = "query", pods = { "app.kubernetes.io/name" = "query-gateway" } }
      to    = { scope = "query", pods = { app = "duckdb-query" } }
      ports = [9495]
      tag   = "T"
    },
    {
      id    = "F59"
      from  = { scope = "shared", pods = { "app.kubernetes.io/name" = "platform-api" } }
      to    = { scope = "query", pods = { "app.kubernetes.io/name" = "query-gateway" } }
      ports = [8080]
      tag   = "T"
    },
    {
      id    = "F20"
      from  = { scope = "query", pods = { "app.kubernetes.io/name" = "query-gateway" } }
      to    = { scope = "apiserver" }
      ports = [443, 6443]
      tag   = "T"
    },
    {
      id    = "F58"
      from  = { scope = "query", pods = { app = "duckdb-query" } }
      to    = { scope = "shared", pods = { "app.kubernetes.io/name" = "polaris", "app.kubernetes.io/instance" = "polaris" } }
      ports = [8181]
      tag   = "T"
    },
  ]
}

run "each_query_namespace_is_denied_and_its_pods_reach_only_polaris_and_dns" {
  command = plan

  assert {
    condition = (
      toset(keys(kubernetes_network_policy_v1.query_default_deny)) == toset(["dev", "prod"])
      && kubernetes_network_policy_v1.query_default_deny["prod"].metadata[0].namespace == "olf-prod-query"
      && kubernetes_network_policy_v1.query_default_deny["prod"].spec[0].pod_selector[0].match_labels == null
      && length(kubernetes_network_policy_v1.query_default_deny["prod"].spec[0].ingress) == 0
      && length(kubernetes_network_policy_v1.query_default_deny["prod"].spec[0].egress) == 0
    )
    error_message = "every query namespace is denied both ways for every pod"
  }

  assert {
    condition = (
      toset(keys(kubernetes_network_policy_v1.workload)) == toset(["duckdb-query/dev", "duckdb-query/prod", "query-gateway/dev", "query-gateway/prod", "platform-api", "polaris"])
      && kubernetes_network_policy_v1.workload["duckdb-query/prod"].metadata[0].namespace == "olf-prod-query"
    )
    error_message = "the DuckDB pods get a policy in each query namespace, and the other workloads keep theirs"
  }

  assert {
    condition = (
      length(kubernetes_network_policy_v1.workload["duckdb-query/dev"].spec[0].ingress) == 1
      && kubernetes_network_policy_v1.workload["duckdb-query/dev"].spec[0].ingress[0].ports[0].port == "9495"
      && kubernetes_network_policy_v1.workload["duckdb-query/dev"].spec[0].ingress[0].from[0].pod_selector[0].match_labels == tomap({ "app.kubernetes.io/name" = "query-gateway" })
      && length(kubernetes_network_policy_v1.workload["duckdb-query/dev"].spec[0].ingress[0].from[0].namespace_selector) == 0
    )
    error_message = "the DuckDB pods accept only the gateway of their own namespace (no namespace selector), on the sidecar's port"
  }

  assert {
    condition = (
      length(kubernetes_network_policy_v1.workload["duckdb-query/dev"].spec[0].egress) == 2
      && kubernetes_network_policy_v1.workload["duckdb-query/dev"].spec[0].egress[1].ports[0].port == "8181"
    )
    error_message = "the DuckDB pods reach DNS and Polaris, and nothing else"
  }

  assert {
    condition = (
      length(kubernetes_network_policy_v1.workload["polaris"].spec[0].ingress) == 1
      && kubernetes_network_policy_v1.workload["polaris"].spec[0].ingress[0].from[0].namespace_selector[0].match_labels == tomap({ "openlakeforge.io/scope" = "query" })
      && kubernetes_network_policy_v1.workload["polaris"].spec[0].ingress[0].from[0].pod_selector[0].match_labels == tomap({ app = "duckdb-query" })
    )
    error_message = "Polaris accepts the DuckDB pods of every query namespace and no other query pod"
  }
}

run "each_stage_gateway_accepts_only_the_platform_api_and_reaches_the_api_server_and_the_pods" {
  command = plan

  assert {
    condition = (
      length(kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].ingress) == 1
      && kubernetes_network_policy_v1.workload["query-gateway/dev"].metadata[0].namespace == "olf-dev-query"
      && kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].ingress[0].ports[0].port == "8080"
      && kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].ingress[0].from[0].pod_selector[0].match_labels == tomap({ "app.kubernetes.io/name" = "platform-api" })
      && kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].ingress[0].from[0].namespace_selector[0].match_labels == tomap({ "openlakeforge.io/scope" = "shared" })
    )
    error_message = "the gateway accepts the platform API on 8080 and no one else"
  }

  assert {
    condition = (
      length(kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].egress) == 3
      && kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].egress[1].ports[0].port == "9495"
      && length(kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].egress[1].to[0].namespace_selector) == 0
      && kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].egress[1].to[0].pod_selector[0].match_labels == tomap({ app = "duckdb-query" })
      && kubernetes_network_policy_v1.workload["query-gateway/dev"].spec[0].egress[2].ports[0].port == "443"
    )
    error_message = "the gateway reaches DNS, the DuckDB pods of its own namespace and the API server"
  }
}

run "stage_rows_do_not_reach_the_query_namespace" {
  command = plan

  assert {
    condition     = length(kubernetes_network_policy_v1.allow["dev"].spec[0].ingress) == 1 && length(kubernetes_network_policy_v1.allow["dev"].spec[0].egress) == 1
    error_message = "a query row adds nothing to the stage namespaces' policy"
  }
}

run "no_query_namespace_renders_nothing" {
  command = plan

  variables {
    query_namespaces = {}
  }

  assert {
    condition     = length(kubernetes_network_policy_v1.query_default_deny) == 0 && toset(keys(kubernetes_network_policy_v1.workload)) == toset(["platform-api", "polaris"])
    error_message = "a stack without the DuckDB engine renders no query policy"
  }
}
