terraform {
  required_providers {
    kubernetes = {
      source = "hashicorp/kubernetes"
    }
  }
}

# A stage's DuckDB pods run here, not in the stage namespace (ADR 0026 D4): that namespace's policies would hand the
# pods the stage's egress and every stage pod's ingress. It carries no openlakeforge.io/stage label for the same reason,
# since the flow table's stage rows select every namespace that has one.
resource "kubernetes_namespace_v1" "query" {
  metadata {
    name = var.namespace
    labels = merge(var.pod_security_labels, {
      "openlakeforge.io/managed-by"  = "openlakeforge"
      "openlakeforge.io/profile"     = var.profile_name
      "openlakeforge.io/scope"       = "query"
      "openlakeforge.io/query-stage" = var.stage
    })
  }
}

# ADR 0026 D5 and D8: claims, sandboxes and pods carry each pod's Quack token in their env, so the gateway's
# ServiceAccount is the only subject this module grants anything on them, and only on claims. The agent-sandbox
# controller has its own ClusterRole from the release manifest.
resource "kubernetes_role_v1" "gateway" {
  metadata {
    name      = "olf-query-gateway"
    namespace = kubernetes_namespace_v1.query.metadata[0].name
  }
  rule {
    api_groups = ["extensions.agents.x-k8s.io"]
    resources  = ["sandboxclaims"]
    verbs      = ["get", "list", "create", "patch"]
  }
}

resource "kubernetes_role_binding_v1" "gateway" {
  metadata {
    name      = kubernetes_role_v1.gateway.metadata[0].name
    namespace = kubernetes_namespace_v1.query.metadata[0].name
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.gateway.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = var.gateway_service_account
    namespace = var.gateway_namespace
  }
}
