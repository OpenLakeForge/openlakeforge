terraform {
  required_providers {
    kubernetes = {
      source = "hashicorp/kubernetes"
    }
  }
}

# agent-sandbox's Helm chart is not published, and Helm never deletes CRDs, so the release manifest is applied
# document by document: the CRDs, the namespace and the controller are Terraform state, and destroy removes them.
locals {
  documents = [for document in split("\n---\n", file(var.manifest_path)) : yamldecode(document)]
  keyed     = { for document in local.documents : "${document.kind}/${document.metadata.name}" => document }
  # What the manifest's ClusterRoleBindings name: their roles, and the one ServiceAccount they are for.
  cluster_bindings = [for document in local.documents : document if document.kind == "ClusterRoleBinding"]
  service_account  = one(distinct(flatten([for binding in local.cluster_bindings : [for subject in binding.subjects : { name = subject.name, namespace = subject.namespace }]])))

  # Terraform cannot order one for_each instance after another, so the namespace and the CRDs, the namespaced
  # objects and the controller are three resources.
  foundation = merge(
    { for key, document in local.keyed : key => document if document.kind == "CustomResourceDefinition" },
    { for key, document in local.keyed : key => merge(document, { metadata = merge(document.metadata, { labels = var.namespace_labels }) }) if document.kind == "Namespace" },
  )
  # ADR 0017 E7: the manifest binds its ClusterRoles in every namespace. Those bindings are left out, and each query
  # namespace binds the same roles for itself (modules/query/duckdb-stage).
  supporting = { for key, document in local.keyed : key => document if !contains(["Namespace", "CustomResourceDefinition", "Deployment", "ClusterRoleBinding"], document.kind) }
  controller = {
    for key, document in local.keyed : key => merge(document, {
      spec = merge(document.spec, {
        template = merge(document.spec.template, {
          spec = merge(document.spec.template.spec, {
            securityContext = { runAsNonRoot = true, seccompProfile = { type = "RuntimeDefault" } }
            containers = [for container in document.spec.template.spec.containers : merge(container, {
              image = var.image
              args  = concat(try(container.args, []), ["--namespace=${join(",", var.watch_namespaces)}"])
              securityContext = {
                allowPrivilegeEscalation = false
                readOnlyRootFilesystem   = true
                capabilities             = { drop = ["ALL"] }
              }
            })]
          })
        })
      })
    }) if document.kind == "Deployment"
  }
}

resource "kubernetes_manifest" "foundation" {
  for_each = local.foundation
  manifest = each.value
}

resource "kubernetes_manifest" "supporting" {
  for_each = local.supporting
  manifest = each.value

  depends_on = [kubernetes_manifest.foundation]
}

# In its own namespace the controller gets only what leader election needs: binding the manifest's ClusterRole here would
# also let it run pods beside itself.
resource "kubernetes_role_v1" "leader_election" {
  metadata {
    name      = "agent-sandbox-leader-election"
    namespace = local.service_account.namespace
  }
  rule {
    api_groups = ["coordination.k8s.io"]
    resources  = ["leases"]
    verbs      = ["get", "create", "update"]
  }
  rule {
    api_groups = ["", "events.k8s.io"]
    resources  = ["events"]
    verbs      = ["create", "patch"]
  }

  depends_on = [kubernetes_manifest.foundation]
}

resource "kubernetes_role_binding_v1" "leader_election" {
  metadata {
    name      = kubernetes_role_v1.leader_election.metadata[0].name
    namespace = kubernetes_role_v1.leader_election.metadata[0].namespace
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.leader_election.metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = local.service_account.name
    namespace = local.service_account.namespace
  }
}

resource "kubernetes_manifest" "controller" {
  for_each = local.controller
  manifest = each.value

  wait {
    rollout = true
  }

  depends_on = [kubernetes_manifest.supporting, kubernetes_role_binding_v1.leader_election]
}
