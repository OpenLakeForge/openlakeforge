# The agent-sandbox controller (spec.query.engine duckdb) runs in a namespace of its own: the namespace is denied both
# ways and the controller's policy, with its API server row (F56 of release/network-flows.yaml, spelled out because a
# module test is copied away from the repository tree), lives there.

mock_provider "kubernetes" {}

variables {
  stage_namespaces        = { dev = "olf-dev" }
  shared_namespace        = "olf-system"
  log_collector_namespace = "olf-log-collector"
  agent_sandbox_namespace = "agent-sandbox-system"
  apiserver_cidrs         = ["10.96.0.1/32"]
  node_cidrs              = ["172.18.0.2/32"]
  workloads = {
    agent-sandbox-controller = { app = "agent-sandbox-controller" }
  }
  flows = [
    {
      id    = "F56"
      from  = { scope = "agent-sandbox", pods = { app = "agent-sandbox-controller" } }
      to    = { scope = "apiserver" }
      ports = [443, 6443]
      tag   = "T"
    },
  ]
}

run "the_controller_is_denied_except_dns_and_the_api_server" {
  command = plan

  assert {
    condition = (
      length(kubernetes_network_policy_v1.agent_sandbox_default_deny) == 1
      && kubernetes_network_policy_v1.agent_sandbox_default_deny[0].metadata[0].namespace == "agent-sandbox-system"
      && kubernetes_network_policy_v1.agent_sandbox_default_deny[0].spec[0].pod_selector[0].match_labels == null
      && length(kubernetes_network_policy_v1.agent_sandbox_default_deny[0].spec[0].ingress) == 0
      && length(kubernetes_network_policy_v1.agent_sandbox_default_deny[0].spec[0].egress) == 0
    )
    error_message = "the namespace's deny selects every pod and allows nothing"
  }

  assert {
    condition = (
      kubernetes_network_policy_v1.workload["agent-sandbox-controller"].metadata[0].namespace == "agent-sandbox-system"
      && length(kubernetes_network_policy_v1.workload["agent-sandbox-controller"].spec[0].ingress) == 0
      && length(kubernetes_network_policy_v1.workload["agent-sandbox-controller"].spec[0].egress) == 2
      && kubernetes_network_policy_v1.workload["agent-sandbox-controller"].spec[0].egress[1].ports[0].port == "443"
    )
    error_message = "the controller takes no ingress and reaches only DNS and the API server"
  }
}

run "no_namespace_renders_no_deny" {
  command = plan

  variables {
    agent_sandbox_namespace = null
    workloads               = {}
    flows                   = []
  }

  assert {
    condition     = length(kubernetes_network_policy_v1.agent_sandbox_default_deny) == 0
    error_message = "a stack without the DuckDB engine renders no agent-sandbox policy"
  }
}
