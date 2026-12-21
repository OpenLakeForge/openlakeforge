# A free-plan cluster with one fixed, hourly-billed pool, and no credential in
# the contract. Providers are mocked, so nothing here reaches OVHcloud.

mock_provider "ovh" {
  mock_resource "ovh_cloud_project_kube" {
    defaults = {
      id           = "11111111-1111-4111-8111-111111111111"
      service_name = "22222222222222222222222222222222"
      region       = "GRA11"
      plan         = "free"
      kubeconfig   = <<-EOT
        apiVersion: v1
        kind: Config
        current-context: kubernetes-admin@openlakeforge-poc
        contexts:
        - name: kubernetes-admin@openlakeforge-poc
          context:
            cluster: openlakeforge-poc
            user: kubernetes-admin-openlakeforge-poc
        users:
        - name: kubernetes-admin-openlakeforge-poc
          user:
            client-key-data: bW9jay1rZXk=
      EOT
    }
  }
}

variables {
  service_name = "22222222222222222222222222222222"
  flavor_name  = "b3-8"
  node_count   = 3
}

run "the_cluster_uses_the_free_plan" {
  command = plan

  assert {
    condition     = ovh_cloud_project_kube.this.plan == "free"
    error_message = "the free plan bills no control plane; the standard plan needs a vRack and a gateway"
  }
}

run "one_fixed_hourly_pool_takes_flavor_and_count_from_variables" {
  command = plan

  variables {
    flavor_name = "r3-16"
    node_count  = 2
  }

  assert {
    condition     = ovh_cloud_project_kube_nodepool.this.flavor_name == "r3-16" && ovh_cloud_project_kube_nodepool.this.desired_nodes == 2
    error_message = "the pool must use the flavor_name and node_count variables"
  }

  assert {
    condition     = ovh_cloud_project_kube_nodepool.this.min_nodes == 2 && ovh_cloud_project_kube_nodepool.this.max_nodes == 2
    error_message = "the pool must not grow past node_count: the node count is the bill"
  }

  assert {
    condition     = ovh_cloud_project_kube_nodepool.this.monthly_billed == false
    error_message = "a monthly-billed node is charged for the whole month even after destroy"
  }
}

run "the_contract_names_the_kubeconfig_context_and_no_credential" {
  command = apply

  assert {
    condition     = output.foundation_contract.kube_context == "kubernetes-admin@openlakeforge-poc" && output.kube_context == output.foundation_contract.kube_context
    error_message = "the contract must name the context the issued kubeconfig selects"
  }

  assert {
    condition     = output.foundation_contract.region == "GRA11" && output.foundation_contract.project_id == ovh_cloud_project_kube.this.service_name
    error_message = "the contract must carry region and project"
  }

  assert {
    condition     = !strcontains(jsonencode(output.foundation_contract), "client-key") && !strcontains(jsonencode(output.foundation_contract), "token")
    error_message = "no credential may appear in the contract"
  }
}

run "a_node_count_below_one_is_rejected" {
  command = plan

  variables {
    node_count = 0
  }

  expect_failures = [var.node_count]
}

run "the_running_minor_version_is_an_output" {
  command = apply

  variables {
    kubernetes_version = "1.32"
  }

  assert {
    condition     = output.kubernetes_version == "1.32"
    error_message = "the output must hold the minor of the cluster's version, so olf can refuse a downgrade"
  }
}

run "no_api_access_cidrs_creates_no_restriction" {
  command = plan

  assert {
    condition     = length(ovh_cloud_project_kube_iprestrictions.this) == 0
    error_message = "without api_access_cidrs the API is left as OVHcloud has it, so no restriction is created"
  }
}

run "api_access_cidrs_become_the_restriction" {
  command = plan

  variables {
    api_access_cidrs = ["203.0.113.0/24", "198.51.100.7/32"]
  }

  assert {
    condition     = ovh_cloud_project_kube_iprestrictions.this[0].ips == toset(["203.0.113.0/24", "198.51.100.7/32"])
    error_message = "the restriction must allow exactly the listed ranges"
  }
}

run "an_open_range_is_refused" {
  command = plan

  variables {
    api_access_cidrs = ["0.0.0.0/0"]
  }

  expect_failures = [var.api_access_cidrs]
}
