terraform {
  required_version = ">= 1.11.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }
}

provider "azurerm" {
  features {}
}

locals {
  repo_root               = abspath("${path.root}/../../../..")
  kubeconfig_path         = var.kubeconfig_path != null ? abspath(pathexpand(var.kubeconfig_path)) : "${local.repo_root}/.tmp/kubeconfigs/azure.yaml"
  acr_name                = lower("${var.acr_name_prefix}${random_string.acr_suffix.result}")
  resource_group_name     = var.create_resource_group ? azurerm_resource_group.this[0].name : data.azurerm_resource_group.this[0].name
  resource_group_location = var.create_resource_group ? azurerm_resource_group.this[0].location : data.azurerm_resource_group.this[0].location
}

resource "random_string" "acr_suffix" {
  length  = 6
  lower   = true
  numeric = true
  special = false
  upper   = false
}

resource "azurerm_resource_group" "this" {
  count = var.create_resource_group ? 1 : 0

  name     = var.resource_group_name
  location = var.location
  tags     = var.tags
}

data "azurerm_resource_group" "this" {
  count = var.create_resource_group ? 0 : 1

  name = var.resource_group_name
}

resource "azurerm_container_registry" "this" {
  name                = local.acr_name
  resource_group_name = local.resource_group_name
  location            = local.resource_group_location
  sku                 = var.acr_sku
  admin_enabled       = false
  tags                = var.tags
}

resource "azurerm_kubernetes_cluster" "this" {
  name                = var.cluster_name
  location            = local.resource_group_location
  resource_group_name = local.resource_group_name
  dns_prefix          = var.dns_prefix != null ? var.dns_prefix : var.cluster_name
  tags                = var.tags

  kubernetes_version                = var.kubernetes_version
  oidc_issuer_enabled               = true
  role_based_access_control_enabled = true
  workload_identity_enabled         = true

  default_node_pool {
    name            = "system"
    node_count      = var.node_count
    vm_size         = var.node_vm_size
    os_disk_size_gb = var.node_os_disk_size_gb
    # The provider refuses a VM size or OS disk change without it: it cycles the pool through a temporary one,
    # with no cordon or drain.
    temporary_name_for_rotation = "systemtmp"
    # Bound to the cluster, so a minor upgrade moves the pool too: the provider upgrades it only when this block changes.
    orchestrator_version = var.kubernetes_version
  }

  identity {
    type = "SystemAssigned"
  }

  # An empty range list is not sent to AKS, which leaves the API open; the
  # variable's validation refuses one.
  api_server_access_profile {
    authorized_ip_ranges = var.api_server_authorized_ip_ranges
  }

  # Without a policy engine AKS accepts NetworkPolicies and enforces none.
  # Calico is the engine AKS supports with kubenet.
  network_profile {
    network_plugin = "kubenet"
    network_policy = "calico"
  }

  # An existing resource group decides where the cluster lands, whatever
  # var.location says; the profile region must not be silently ignored.
  lifecycle {
    precondition {
      condition     = lower(replace(local.resource_group_location, " ", "")) == lower(replace(var.location, " ", ""))
      error_message = "The existing resource group ${var.resource_group_name} is in ${local.resource_group_location}, but the profile region is ${var.location}. Use a resource group in the profile region or change spec.provider.region."
    }
  }
}

resource "azurerm_role_assignment" "aks_acr_pull" {
  scope                = azurerm_container_registry.this.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_kubernetes_cluster.this.kubelet_identity[0].object_id
}
