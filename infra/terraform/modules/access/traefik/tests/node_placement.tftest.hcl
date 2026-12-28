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
