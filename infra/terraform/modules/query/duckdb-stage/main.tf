terraform {
  required_providers {
    helm = {
      source = "hashicorp/helm"
    }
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

# ADR 0026 D5 and D8: claims, sandboxes and pods carry each pod's Quack token in their env, so this module grants
# rights on them to two subjects only: the stage's gateway ServiceAccount, in this namespace and on claims alone, and the
# agent-sandbox controller, which makes the sandboxes and pods.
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
    name      = kubernetes_service_account_v1.gateway.metadata[0].name
    namespace = kubernetes_service_account_v1.gateway.metadata[0].namespace
  }
}

# ADR 0017 E7: the controller makes the pods, so it gets the release manifest's ClusterRoles, in this namespace alone.
resource "kubernetes_role_binding_v1" "agent_sandbox" {
  for_each = toset(var.agent_sandbox.cluster_roles)

  metadata {
    name      = each.value
    namespace = kubernetes_namespace_v1.query.metadata[0].name
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = each.value
  }
  subject {
    kind      = "ServiceAccount"
    name      = var.agent_sandbox.service_account.name
    namespace = var.agent_sandbox.service_account.namespace
  }
}

# SandboxTemplate, SandboxWarmPool and Certificate are CRD kinds that exist only once agent-sandbox and cert-manager are
# installed, which the apply that creates this namespace does too, so they are a release (as the local CA's issuers are):
# Terraform cannot plan a kubernetes_manifest of a kind the cluster does not know yet.
resource "helm_release" "pod" {
  name      = "duckdb-stage"
  chart     = "${path.module}/chart"
  namespace = kubernetes_namespace_v1.query.metadata[0].name

  values = [yamlencode({
    image              = var.image
    clusterIssuer      = var.cluster_issuer_name
    allowedDirectories = var.allowed_directories
    cpuRequest         = var.cpu_request
    memoryRequest      = var.memory_request
    memoryLimit        = var.memory_limit
    tmpSize            = var.tmp_size
  })]

  depends_on = [kubernetes_role_binding_v1.gateway, kubernetes_role_binding_v1.agent_sandbox]
}
