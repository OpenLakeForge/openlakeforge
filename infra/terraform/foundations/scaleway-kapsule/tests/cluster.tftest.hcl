# One node pool on a private network, and no credential in any output. Providers
# are mocked, so nothing here reaches Scaleway.

mock_provider "scaleway" {
  mock_data "scaleway_k8s_version" {
    defaults = { name = "1.32.3" }
  }
  # Scaleway rejects an ID that is not a UUID, which the mock would invent.
  mock_resource "scaleway_vpc_private_network" {
    defaults = { id = "fr-par/11111111-1111-4111-8111-111111111111" }
  }
  mock_resource "scaleway_k8s_cluster" {
    defaults = {
      id         = "fr-par/22222222-2222-4222-8222-222222222222"
      project_id = "33333333-3333-4333-8333-333333333333"
      region     = "fr-par"
    }
  }
}

variables {
  node_type  = "PRO2-S"
  node_count = 3
}

run "the_cluster_joins_the_private_network" {
  command = apply

  assert {
    condition     = scaleway_k8s_cluster.this.private_network_id == scaleway_vpc_private_network.this.id
    error_message = "the cluster must be attached to the private network"
  }

  assert {
    condition     = scaleway_k8s_cluster.this.cni == "cilium"
    error_message = "cilium enforces NetworkPolicies; the cluster needs it"
  }
}

run "one_pool_takes_node_type_and_count_from_variables" {
  command = plan

  variables {
    node_type  = "PRO2-M"
    node_count = 2
  }

  assert {
    condition     = scaleway_k8s_pool.this.node_type == "PRO2-M" && scaleway_k8s_pool.this.size == 2
    error_message = "the single pool must use the node_type and node_count variables"
  }
}

run "root_volume_size_reaches_the_pool" {
  command = plan

  variables {
    root_volume_size_gb = 150
  }

  assert {
    condition     = scaleway_k8s_pool.this.root_volume_size_in_gb == 150
    error_message = "the pool must use the root_volume_size_gb variable"
  }
}

run "outputs_carry_no_credential" {
  command = apply

  assert {
    condition     = output.foundation_contract.kube_context == "${scaleway_k8s_cluster.this.name}-22222222-2222-4222-8222-222222222222" && output.kube_context == output.foundation_contract.kube_context
    error_message = "the contract must name the context scw k8s kubeconfig install writes: <name>-<bare cluster UUID>"
  }

  assert {
    condition     = output.foundation_contract.region == var.region && output.foundation_contract.project_id == scaleway_k8s_cluster.this.project_id
    error_message = "the contract must carry region and project"
  }

  assert {
    condition     = !strcontains(jsonencode(output.foundation_contract), "kubeconfig_content") && !strcontains(jsonencode(output.foundation_contract), "token")
    error_message = "no credential may appear in the contract"
  }
}

run "the_pool_zone_follows_the_region" {
  command = plan

  variables {
    region = "nl-ams"
  }

  assert {
    condition     = scaleway_k8s_pool.this.zone == "nl-ams-1"
    error_message = "the pool must default to the region's first zone, not the provider's fr-par-1"
  }
}

run "latest_resolves_the_version_and_sets_no_auto_upgrade" {
  command = apply

  assert {
    condition     = length(data.scaleway_k8s_version.this) == 1
    error_message = "latest must resolve the full version through the data source"
  }

  assert {
    condition     = length(scaleway_k8s_cluster.this.auto_upgrade) == 0 || !scaleway_k8s_cluster.this.auto_upgrade[0].enable
    error_message = "latest must not enable auto upgrade"
  }
}

run "a_pinned_minor_goes_to_the_cluster_with_auto_upgrade" {
  command = apply

  variables {
    kubernetes_version = "1.32"
  }

  assert {
    condition     = length(data.scaleway_k8s_version.this) == 0
    error_message = "a minor must not go through the data source, which takes a full version"
  }

  assert {
    condition     = scaleway_k8s_cluster.this.version == "1.32" && output.kubernetes_version == "1.32"
    error_message = "the cluster must get the minor itself"
  }

  assert {
    condition     = scaleway_k8s_cluster.this.auto_upgrade[0].enable && scaleway_k8s_cluster.this.auto_upgrade[0].maintenance_window_start_hour == 3
    error_message = "Kapsule takes a minor only with auto upgrade, in the 03:00 window"
  }
}

run "the_running_minor_version_is_an_output" {
  command = apply

  variables {
    kubernetes_version = "1.32"
  }

  assert {
    condition     = output.kubernetes_version == "1.32"
    error_message = "the output must hold the minor of the cluster's version (1.32.3), so olf can refuse a downgrade"
  }
}


run "tags_reach_the_network_the_cluster_and_the_pool" {
  command = apply

  variables {
    tags = ["owner=data-platform"]
  }

  assert {
    condition = (
      contains(scaleway_vpc_private_network.this.tags, "owner=data-platform") &&
      contains(scaleway_k8s_cluster.this.tags, "owner=data-platform") &&
      contains(scaleway_k8s_pool.this.tags, "owner=data-platform")
    )
    error_message = "the private network, the cluster and the pool all carry the profile's tags"
  }
}

run "no_api_access_cidrs_creates_no_acl" {
  command = apply

  assert {
    condition     = length(scaleway_k8s_acl.this) == 0
    error_message = "without api_access_cidrs the cluster keeps Kapsule's default rule, so no ACL is created"
  }
}

run "api_access_cidrs_become_acl_rules" {
  command = apply

  variables {
    api_access_cidrs = ["203.0.113.0/24", "198.51.100.7/32"]
  }

  assert {
    condition     = toset([for rule in scaleway_k8s_acl.this[0].acl_rules : rule.ip]) == toset(["203.0.113.0/24", "198.51.100.7/32"])
    error_message = "the ACL must allow exactly the listed ranges"
  }
}

run "an_open_range_is_refused" {
  command = plan

  variables {
    api_access_cidrs = ["0.0.0.0/0"]
  }

  expect_failures = [var.api_access_cidrs]
}
