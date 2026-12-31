# How the AKS API server and pod traffic are protected, asserted on the planned
# cluster. Providers are mocked, so nothing here reaches Azure.

mock_provider "azurerm" {
  override_during = plan
}
mock_provider "random" {}

variables {
  location                        = "northeurope"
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

run "an_existing_resource_group_in_another_region_is_refused" {
  command = plan

  plan_options {
    target = [azurerm_kubernetes_cluster.this]
  }

  override_data {
    target = data.azurerm_resource_group.this[0]
    values = {
      name     = "rg-existing"
      location = "westeurope"
    }
  }

  variables {
    create_resource_group = false
    resource_group_name   = "rg-existing"
  }

  expect_failures = [azurerm_kubernetes_cluster.this]
}

run "the_default_pool_follows_the_cluster_version" {
  command = plan

  variables {
    kubernetes_version = "1.32"
  }

  plan_options {
    target = [azurerm_kubernetes_cluster.this]
  }

  assert {
    condition     = azurerm_kubernetes_cluster.this.default_node_pool[0].orchestrator_version == "1.32"
    error_message = "the default pool must carry the cluster's version, or an upgrade leaves it behind"
  }
}


run "tags_reach_the_group_the_registry_and_the_cluster" {
  command = plan

  variables {
    tags = { owner = "data-platform" }
  }

  plan_options {
    target = [azurerm_resource_group.this, azurerm_container_registry.this, azurerm_kubernetes_cluster.this]
  }

  assert {
    condition = (
      azurerm_resource_group.this[0].tags == tomap({ owner = "data-platform" }) &&
      azurerm_container_registry.this.tags == tomap({ owner = "data-platform" }) &&
      azurerm_kubernetes_cluster.this.tags == tomap({ owner = "data-platform" })
    )
    error_message = "the resource group, the registry and the cluster all carry the profile's tags"
  }
}

run "the_default_pool_can_be_rotated_for_a_new_size" {
  command = plan

  plan_options {
    target = [azurerm_kubernetes_cluster.this]
  }

  assert {
    condition     = azurerm_kubernetes_cluster.this.default_node_pool[0].temporary_name_for_rotation == "systemtmp"
    error_message = "without a temporary pool name the provider refuses a VM size or disk change"
  }
}
