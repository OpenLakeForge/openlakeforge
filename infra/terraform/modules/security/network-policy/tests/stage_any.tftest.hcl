# A row from a whole stage namespace to `any` (the managed object store, #1627) reaches every address outside the
# cluster's own pod and Service ranges, and no pod by its IP.

mock_provider "kubernetes" {}

variables {
  stage_namespaces        = { dev = "olf-dev" }
  shared_namespace        = "olf-system"
  log_collector_namespace = "olf-log-collector"
  workloads               = {}
  apiserver_cidrs         = ["10.96.0.1/32"]
  node_cidrs              = ["172.18.0.2/32"]
  internal_cidrs          = ["100.64.0.0/15", "10.32.0.0/20"]
  flows = [
    {
      id    = "F9"
      from  = { scope = "stage" }
      to    = { scope = "any" }
      ports = [443]
      tag   = "T"
    },
  ]
}

run "a_stage_wide_row_to_any_excludes_the_internal_ranges" {
  command = plan

  assert {
    condition = anytrue([
      for e in kubernetes_network_policy_v1.allow["dev"].spec[0].egress : anytrue([
        for t in e.to : try(t.ip_block[0].cidr, "") == "0.0.0.0/0" && toset(try(t.ip_block[0].except, [])) == toset(["100.64.0.0/15", "10.32.0.0/20"])
      ]) && anytrue([for p in e.ports : p.port == "443"])
    ])
    error_message = "any address on 443, except the pod and Service ranges"
  }
}
