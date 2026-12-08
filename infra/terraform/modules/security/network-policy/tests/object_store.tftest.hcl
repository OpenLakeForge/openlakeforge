# #1697: a customer's S3 store is outside the cluster, so the stage and shared consumers that reach SeaweedFS today
# reach it through an ip_block on its addresses, on the endpoint's port.

mock_provider "kubernetes" {}

variables {
  stage_namespaces        = { dev = "olf-dev" }
  shared_namespace        = "olf-system"
  log_collector_namespace = "olf-log-collector"
  workloads               = { polaris = { "app.kubernetes.io/name" = "polaris" } }
  apiserver_cidrs         = ["10.96.0.1/32"]
  node_cidrs              = ["172.18.0.2/32"]
  flows = [
    {
      id    = "F9"
      from  = { scope = "stage" }
      to    = { scope = "object_store" }
      ports = [9000]
      tag   = "T"
    },
    {
      id    = "F7"
      from  = { scope = "shared", pods = { "app.kubernetes.io/name" = "polaris" } }
      to    = { scope = "object_store" }
      ports = [9000]
      tag   = "T"
    },
  ]
}

run "the_store_addresses_are_reachable_from_stage_and_shared_consumers" {
  command = plan

  variables {
    object_store_cidrs = ["203.0.113.5/32"]
  }

  assert {
    condition = anytrue([
      for e in kubernetes_network_policy_v1.allow["dev"].spec[0].egress : anytrue([for t in e.to : try(t.ip_block[0].cidr, "") == "203.0.113.5/32"])
    ])
    error_message = "a stage must be allowed to reach the store's address"
  }

  assert {
    condition = anytrue([
      for e in kubernetes_network_policy_v1.workload["polaris"].spec[0].egress : anytrue([for t in e.to : try(t.ip_block[0].cidr, "") == "203.0.113.5/32"])
    ])
    error_message = "Polaris must be allowed to reach the store's address"
  }
}

run "an_empty_address_list_renders_no_store_egress_rule" {
  command = plan

  assert {
    condition = alltrue(concat(
      [for e in kubernetes_network_policy_v1.allow["dev"].spec[0].egress : length(e.to) > 0],
      [for e in kubernetes_network_policy_v1.workload["polaris"].spec[0].egress : length(e.to) > 0],
    ))
    error_message = "a store row without an address must render no rule: a rule without a destination matches every host"
  }
}

run "without_a_store_address_no_ip_block_is_rendered" {
  command = plan

  assert {
    condition = !anytrue([
      for e in kubernetes_network_policy_v1.allow["dev"].spec[0].egress : anytrue([for t in e.to : try(t.ip_block[0].cidr, "") == "203.0.113.5/32"])
    ])
    error_message = "no store address, no rule"
  }
}
