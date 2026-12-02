# How the AKS API server and pod traffic are protected, asserted on the planned
# cluster. Providers are mocked, so nothing here reaches Azure.

mock_provider "azurerm" {
  override_during = plan
}
mock_provider "random" {}

variables {
  node_vm_size                    = "Standard_D4s_v5"
  api_server_authorized_ip_ranges = ["203.0.113.0/24"]
}

run "network_policies_are_enforced" {
  command = plan

  # The ACR pull role assignment indexes the kubelet identity, which a mocked
  # plan leaves empty; the cluster alone is what these runs assert on.
  plan_options {
    target = [azurerm_kubernetes_cluster.this]
  }

  assert {
    condition     = azurerm_kubernetes_cluster.this.network_profile[0].network_policy == "calico"
    error_message = "the cluster needs a policy engine, or NetworkPolicies are accepted and never enforced"
  }
}

run "the_api_server_accepts_only_the_listed_ranges" {
  command = plan

  # The ACR pull role assignment indexes the kubelet identity, which a mocked
  # plan leaves empty; the cluster alone is what these runs assert on.
  plan_options {
    target = [azurerm_kubernetes_cluster.this]
  }

  assert {
    condition     = azurerm_kubernetes_cluster.this.api_server_access_profile[0].authorized_ip_ranges == toset(["203.0.113.0/24"])
    error_message = "the API server must accept only the configured ranges"
  }
}

run "an_empty_range_list_is_refused" {
  command = plan

  # The ACR pull role assignment indexes the kubelet identity, which a mocked
  # plan leaves empty; the cluster alone is what these runs assert on.
  plan_options {
    target = [azurerm_kubernetes_cluster.this]
  }

  variables {
    api_server_authorized_ip_ranges = []
  }

  expect_failures = [var.api_server_authorized_ip_ranges]
}
