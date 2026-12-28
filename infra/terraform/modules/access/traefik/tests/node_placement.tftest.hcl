# Only kind labels a node ingress-ready. Without kind placement a trailing
# values document deletes the base file's nodeSelector and tolerations (null),
# so Traefik can schedule on any worker.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace        = "olf-system"
  base_values_file = "tests/base-values.yaml"
  route_tls        = false
  routes           = {}
}

run "clears_kind_placement" {
  command = plan

  variables {
    kind_node_placement = false
  }

  assert {
    condition = anytrue([
      for values in helm_release.traefik.values :
      try(yamldecode(values).nodeSelector == null && yamldecode(values).tolerations == null, false)
    ])
    error_message = "without kind placement the ingress-ready node selector must be removed"
  }
}

run "runs_only_on_the_named_nodes" {
  command = plan

  variables {
    kind_node_placement = false
    node_hostnames      = ["node-2"]
  }

  assert {
    condition = anytrue([
      for values in helm_release.traefik.values :
      try(yamldecode(values).affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms[0].matchExpressions[0] == { key = "kubernetes.io/hostname", operator = "In", values = ["node-2"] }, false)
    ])
    error_message = "Traefik must run on the node the base domain points at"
  }
}

run "a_named_node_keeps_traefik_while_it_is_cordoned" {
  command = plan

  variables {
    kind_node_placement = false
    node_hostnames      = ["node-2"]
  }

  # Merged in order, so the last document that sets tolerations wins over the null that clears kind's.
  assert {
    condition = [
      for values in helm_release.traefik.values : yamldecode(values).tolerations if can(yamldecode(values).tolerations)
    ][1][0].key == "node.kubernetes.io/unschedulable"
    error_message = "a deploy during maintenance must be able to restart Traefik on its cordoned node"
  }
}
