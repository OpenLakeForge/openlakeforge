# dagster-floe 0.9 gives a `kubernetes_job` run with a profile file a Secret `<job>-profile` that the Job owns, so
# Kubernetes deletes it with the Job. The chart's Role has no Secret verb, and `create` is the only one it calls.
resource "kubernetes_role_v1" "floe_profile_secret" {
  metadata {
    name      = "${var.release_name}-floe-profile-secret"
    namespace = var.namespace
  }

  rule {
    api_groups = [""]
    resources  = ["secrets"]
    verbs      = ["create"]
  }
}

resource "kubernetes_role_binding_v1" "floe_profile_secret" {
  metadata {
    name      = "${var.release_name}-floe-profile-secret"
    namespace = var.namespace
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.floe_profile_secret.metadata[0].name
  }

  subject {
    kind      = "ServiceAccount"
    name      = "dagster"
    namespace = var.namespace
  }
}
