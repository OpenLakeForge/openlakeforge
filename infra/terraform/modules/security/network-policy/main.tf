terraform {
  required_providers {
    kubernetes = {
      source = "hashicorp/kubernetes"
    }
  }
}

locals {
  # A row may list several sources under `from`; each becomes its own row.
  # A row to a customer's store without an address is dropped: a rule with no `to` would match every destination.
  rows    = flatten([for f in var.flows : [for s in flatten([f.from]) : merge(f, { from = s })] if f.to.scope != "object_store" || length(var.object_store_cidrs) > 0])
  egress  = [for f in local.rows : f if f.from.scope == "stage" && length(try(f.from.pods, {})) == 0]
  ingress = [for f in local.rows : f if f.to.scope == "stage"]

  # A stage row that names pods narrows a grant the namespace-wide policy
  # would otherwise give every pod (F34), so it gets a policy of its own in
  # each stage its `stages` list names (all of them when absent). Labels in a
  # stage namespace are set by user code (ADR 0017 D10): this narrows, it does
  # not isolate.
  stage_pod_egress = merge([
    for index, f in local.rows : {
      for stage, namespace in var.stage_namespaces : "${stage}/${lower(f.id)}-${index}" => {
        name      = "olf-flows-${lower(f.id)}"
        namespace = namespace
        flow      = f
      } if contains(try(f.stages, keys(var.stage_namespaces)), stage)
    } if f.from.scope == "stage" && length(try(f.from.pods, {})) > 0
  ]...)

  # Peers a namespace selector cannot name are addresses. `any` stops short of
  # the pod and Service ranges so it cannot reach a pod by IP.
  cidrs = { apiserver = var.apiserver_cidrs, node = var.node_cidrs, any = ["0.0.0.0/0"], object_store = var.object_store_cidrs }

  # Namespaces are matched by label, never by name. kube-system gets the
  # automatic name label because the cluster, not OLF, creates it.
  scope_labels = {
    shared        = { "openlakeforge.io/scope" = "shared" }
    log-collector = { "openlakeforge.io/scope" = "log-collector" }
    agent-sandbox = { "openlakeforge.io/scope" = "agent-sandbox" }
    query         = { "openlakeforge.io/scope" = "query" }
    "kube-system" = { "kubernetes.io/metadata.name" = "kube-system" }
  }

  # The collector's and the agent-sandbox controller's pods run in namespaces of their own, so their rows name those
  # scopes rather than shared. A DuckDB pod and its stage's gateway run in the stage's query namespace.
  workload_scope = { for name in keys(var.workloads) : name => lookup({ "log-collector" = "log-collector", "agent-sandbox-controller" = "agent-sandbox", "duckdb-query" = "query", "query-gateway" = "query" }, name, "shared") }
  workload_namespace = {
    shared        = var.shared_namespace
    log-collector = var.log_collector_namespace
    agent-sandbox = var.agent_sandbox_namespace
  }

  # One policy per workload, except that a query workload gets one in each stage's query namespace. The key stays the
  # workload's name otherwise, so an existing policy keeps its address.
  query_workloads = [for name in keys(var.workloads) : name if local.workload_scope[name] == "query"]
  workload_policies = merge(
    { for name in keys(var.workloads) : name => { workload = name, namespace = local.workload_namespace[local.workload_scope[name]] } if local.workload_scope[name] != "query" },
    { for pair in setproduct(local.query_workloads, keys(var.query_namespaces)) : "${pair[0]}/${pair[1]}" => { workload = pair[0], namespace = var.query_namespaces[pair[1]] } },
  )

  # A row gives a workload a rule when its pods include every label of the
  # workload, so a Job that shares only the name label never matches.
  workload_ingress = { for name, labels in var.workloads : name => [
    for f in local.rows : f if f.to.scope == local.workload_scope[name] && alltrue([for k, v in labels : try(f.to.pods[k], null) == v])
  ] }
  workload_egress = { for name, labels in var.workloads : name => [
    for f in local.rows : f if f.from.scope == local.workload_scope[name] && alltrue([for k, v in labels : try(f.from.pods[k], null) == v])
  ] }
}

# Pods in a namespace with no policy are not isolated, so the deny selects
# every pod and the allow policy below adds back only what the table lists.
resource "kubernetes_network_policy_v1" "default_deny" {
  for_each = var.stage_namespaces

  metadata {
    name      = "olf-default-deny"
    namespace = each.value
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

# The agent-sandbox namespace is no stage, so it gets only this deny; the controller's allow rows are its workload policy.
resource "kubernetes_network_policy_v1" "agent_sandbox_default_deny" {
  count = var.agent_sandbox_namespace == null ? 0 : 1

  metadata {
    name      = "olf-default-deny"
    namespace = var.agent_sandbox_namespace
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

# A stage's query namespace runs a person's SQL, so it is denied both ways and the DuckDB pods' workload policy adds
# back the gateway, Polaris, the object store and DNS.
resource "kubernetes_network_policy_v1" "query_default_deny" {
  for_each = var.query_namespaces

  metadata {
    name      = "olf-default-deny"
    namespace = each.value
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

resource "kubernetes_network_policy_v1" "allow" {
  for_each = var.stage_namespaces

  metadata {
    name      = "olf-flows"
    namespace = each.value
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]

    # A stage namespace is one trust domain: run pods and Floe Jobs carry
    # labels user code controls, so no rule inside it keys on a label.
    ingress {
      from {
        pod_selector {}
      }
    }
    egress {
      to {
        pod_selector {}
      }
    }

    dynamic "ingress" {
      for_each = local.ingress
      iterator = flow
      content {
        from {
          namespace_selector {
            match_labels = local.scope_labels[flow.value.from.scope]
          }
          dynamic "pod_selector" {
            for_each = length(try(flow.value.from.pods, {})) > 0 ? [flow.value.from.pods] : []
            content {
              match_labels = pod_selector.value
            }
          }
        }
        dynamic "ports" {
          for_each = setproduct(flow.value.ports, try(flow.value.protocols, ["TCP"]))
          content {
            port     = tostring(ports.value[0])
            protocol = ports.value[1]
          }
        }
      }
    }

    dynamic "egress" {
      for_each = local.egress
      iterator = flow
      content {
        dynamic "to" {
          for_each = contains(keys(local.cidrs), flow.value.to.scope) ? [] : [flow.value.to]
          content {
            namespace_selector {
              match_labels = local.scope_labels[to.value.scope]
            }
            dynamic "pod_selector" {
              for_each = length(try(to.value.pods, {})) > 0 ? [to.value.pods] : []
              content {
                match_labels = pod_selector.value
              }
            }
          }
        }
        dynamic "to" {
          for_each = try(local.cidrs[flow.value.to.scope], [])
          content {
            ip_block {
              cidr   = to.value
              except = flow.value.to.scope == "any" ? var.internal_cidrs : null
            }
          }
        }
        dynamic "ports" {
          for_each = setproduct(flow.value.ports, try(flow.value.protocols, ["TCP"]))
          content {
            port     = tostring(ports.value[0])
            protocol = ports.value[1]
          }
        }
      }
    }
  }

  depends_on = [kubernetes_network_policy_v1.default_deny]
}

resource "kubernetes_network_policy_v1" "stage_pods" {
  for_each = local.stage_pod_egress

  metadata {
    name      = each.value.name
    namespace = each.value.namespace
  }
  spec {
    pod_selector {
      match_labels = each.value.flow.from.pods
    }
    policy_types = ["Egress"]

    egress {
      # A namespace's pods (F31: the stage's Trino coordinator to Dex), or addresses.
      dynamic "to" {
        for_each = contains(keys(local.cidrs), each.value.flow.to.scope) ? [] : [each.value.flow.to]
        content {
          namespace_selector {
            match_labels = local.scope_labels[to.value.scope]
          }
          dynamic "pod_selector" {
            for_each = length(try(to.value.pods, {})) > 0 ? [to.value.pods] : []
            content {
              match_labels = pod_selector.value
            }
          }
        }
      }
      dynamic "to" {
        for_each = try(local.cidrs[each.value.flow.to.scope], [])
        content {
          ip_block {
            cidr   = to.value
            except = each.value.flow.to.scope == "any" ? var.internal_cidrs : null
          }
        }
      }
      dynamic "ports" {
        for_each = setproduct(each.value.flow.ports, try(each.value.flow.protocols, ["TCP"]))
        content {
          port     = tostring(ports.value[0])
          protocol = ports.value[1]
        }
      }
    }
  }

  depends_on = [kubernetes_network_policy_v1.default_deny]
}

# Only the pods named in `workloads` are selected; the rest of olf-system
# stays unisolated. A policy that selects both directions denies every flow it
# does not list, so there is no separate deny object. DNS is the baseline of
# ADR 0017 decision 2, so every workload gets it here rather than as a row.
resource "kubernetes_network_policy_v1" "workload" {
  for_each = local.workload_policies

  metadata {
    name      = "olf-flows-${each.value.workload}"
    namespace = each.value.namespace
  }
  spec {
    pod_selector {
      match_labels = var.workloads[each.value.workload]
    }
    policy_types = ["Ingress", "Egress"]

    dynamic "ingress" {
      for_each = local.workload_ingress[each.value.workload]
      iterator = flow
      content {
        dynamic "from" {
          for_each = contains(keys(local.cidrs), flow.value.from.scope) ? local.cidrs[flow.value.from.scope] : []
          content {
            ip_block {
              cidr   = from.value
              except = flow.value.from.scope == "any" ? var.internal_cidrs : null
            }
          }
        }
        dynamic "from" {
          for_each = contains(keys(local.cidrs), flow.value.from.scope) ? [] : [flow.value.from]
          content {
            # A query workload's query peer is in its own namespace (ADR 0026 D4: a stage's pods accept only that stage's
            # gateway), so there is no namespace selector and the policy's namespace applies.
            dynamic "namespace_selector" {
              for_each = from.value.scope == "query" && local.workload_scope[each.value.workload] == "query" ? [] : [1]
              content {
                match_labels = from.value.scope == "stage" ? null : local.scope_labels[from.value.scope]
                dynamic "match_expressions" {
                  for_each = from.value.scope == "stage" ? [1] : []
                  content {
                    key      = "openlakeforge.io/stage"
                    operator = "Exists"
                  }
                }
              }
            }
            dynamic "pod_selector" {
              for_each = length(try(from.value.pods, {})) > 0 ? [from.value.pods] : []
              content {
                match_labels = pod_selector.value
              }
            }
          }
        }
        dynamic "ports" {
          for_each = setproduct(flow.value.ports, try(flow.value.protocols, ["TCP"]))
          content {
            port     = tostring(ports.value[0])
            protocol = ports.value[1]
          }
        }
      }
    }

    egress {
      to {
        namespace_selector {
          match_labels = local.scope_labels["kube-system"]
        }
        pod_selector {
          match_labels = { "k8s-app" = "kube-dns" }
        }
      }
      ports {
        port     = "53"
        protocol = "UDP"
      }
      ports {
        port     = "53"
        protocol = "TCP"
      }
    }

    dynamic "egress" {
      for_each = local.workload_egress[each.value.workload]
      iterator = flow
      content {
        dynamic "to" {
          for_each = contains(keys(local.cidrs), flow.value.to.scope) ? local.cidrs[flow.value.to.scope] : []
          content {
            ip_block {
              cidr   = to.value
              except = flow.value.to.scope == "any" ? var.internal_cidrs : null
            }
          }
        }
        dynamic "to" {
          for_each = contains(keys(local.cidrs), flow.value.to.scope) ? [] : [flow.value.to]
          content {
            # As the ingress peer: a query peer of a query workload is the policy's own namespace.
            dynamic "namespace_selector" {
              for_each = to.value.scope == "query" && local.workload_scope[each.value.workload] == "query" ? [] : [1]
              content {
                match_labels = to.value.scope == "stage" ? null : local.scope_labels[to.value.scope]
                dynamic "match_expressions" {
                  for_each = to.value.scope == "stage" ? [1] : []
                  content {
                    key      = "openlakeforge.io/stage"
                    operator = "Exists"
                  }
                }
              }
            }
            dynamic "pod_selector" {
              for_each = length(try(to.value.pods, {})) > 0 ? [to.value.pods] : []
              content {
                match_labels = pod_selector.value
              }
            }
          }
        }
        dynamic "ports" {
          for_each = setproduct(flow.value.ports, try(flow.value.protocols, ["TCP"]))
          content {
            port     = tostring(ports.value[0])
            protocol = ports.value[1]
          }
        }
      }
    }
  }
}
