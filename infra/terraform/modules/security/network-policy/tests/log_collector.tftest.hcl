# ADR 0022: the node log collector runs in a namespace of its own, so its policy is rendered there and its rows name
# the log-collector scope. Rows are F37 and F42 of release/network-flows.yaml, spelled out because a module test is
# copied away from the repository tree.

mock_provider "kubernetes" {}

variables {
  stage_namespaces        = { dev = "olf-dev" }
  shared_namespace        = "olf-system"
  log_collector_namespace = "olf-log-collector"
  apiserver_cidrs         = ["10.96.0.1/32"]
  node_cidrs              = ["172.18.0.2/32"]
  workloads = {
    log-collector = { "app.kubernetes.io/name" = "log-collector" }
    platform-api  = { "app.kubernetes.io/name" = "platform-api" }
    seaweedfs     = { "app.kubernetes.io/name" = "seaweedfs", "app.kubernetes.io/instance" = "seaweedfs" }
  }
  flows = [
    {
      id    = "F37"
      from  = { scope = "log-collector", pods = { "app.kubernetes.io/name" = "log-collector" } }
      to    = { scope = "shared", pods = { "app.kubernetes.io/name" = "seaweedfs", "app.kubernetes.io/instance" = "seaweedfs" } }
      ports = [8333]
      tag   = "T"
    },
    {
      id    = "F37"
      from  = { scope = "log-collector", pods = { "app.kubernetes.io/name" = "log-collector" } }
      to    = { scope = "apiserver" }
      ports = [443, 6443]
      tag   = "T"
    },
    {
      id    = "F42"
      from  = { scope = "shared", pods = { "app.kubernetes.io/name" = "platform-api" } }
      to    = { scope = "log-collector", pods = { "app.kubernetes.io/name" = "log-collector" } }
      ports = [2021]
      tag   = "T"
    },
  ]
}

run "the_collector_policy_lives_in_its_namespace_with_the_same_flows" {
  command = plan

  assert {
    condition = (
      kubernetes_network_policy_v1.workload["log-collector"].metadata[0].namespace == "olf-log-collector"
      && kubernetes_network_policy_v1.workload["platform-api"].metadata[0].namespace == "olf-system"
      && kubernetes_network_policy_v1.workload["seaweedfs"].metadata[0].namespace == "olf-system"
    )
    error_message = "only the collector's policy is in its own namespace"
  }

  assert {
    condition = (
      length(kubernetes_network_policy_v1.workload["log-collector"].spec[0].egress) == 3
      && kubernetes_network_policy_v1.workload["log-collector"].spec[0].egress[1].ports[0].port == "8333"
      && kubernetes_network_policy_v1.workload["log-collector"].spec[0].egress[1].to[0].namespace_selector[0].match_labels["openlakeforge.io/scope"] == "shared"
      && kubernetes_network_policy_v1.workload["log-collector"].spec[0].egress[1].to[0].pod_selector[0].match_labels["app.kubernetes.io/name"] == "seaweedfs"
      && length(kubernetes_network_policy_v1.workload["log-collector"].spec[0].ingress) == 1
      && kubernetes_network_policy_v1.workload["log-collector"].spec[0].ingress[0].ports[0].port == "2021"
      && kubernetes_network_policy_v1.workload["log-collector"].spec[0].ingress[0].from[0].namespace_selector[0].match_labels["openlakeforge.io/scope"] == "shared"
    )
    error_message = "the collector reaches DNS, the API server and SeaweedFS S3 (across namespaces), and only the platform API reaches its probe"
  }

  assert {
    condition = anytrue([
      for egress in kubernetes_network_policy_v1.workload["platform-api"].spec[0].egress :
      length(egress.to) == 1 && egress.ports[0].port == "2021"
      && egress.to[0].namespace_selector[0].match_labels["openlakeforge.io/scope"] == "log-collector"
    ])
    error_message = "the platform API reaches the collector's probe through the log-collector namespace selector"
  }

  assert {
    condition = anytrue([
      for ingress in kubernetes_network_policy_v1.workload["seaweedfs"].spec[0].ingress :
      ingress.from[0].namespace_selector[0].match_labels["openlakeforge.io/scope"] == "log-collector" && ingress.ports[0].port == "8333"
    ])
    error_message = "SeaweedFS admits the collector's namespace on 8333"
  }
}
