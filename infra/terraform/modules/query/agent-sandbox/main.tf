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

  # Terraform cannot order one for_each instance after another, so the namespace and the CRDs, the namespaced
  # objects and the controller are three resources.
  foundation = merge(
    { for key, document in local.keyed : key => document if document.kind == "CustomResourceDefinition" },
    { for key, document in local.keyed : key => merge(document, { metadata = merge(document.metadata, { labels = var.namespace_labels }) }) if document.kind == "Namespace" },
  )
  supporting = { for key, document in local.keyed : key => document if !contains(["Namespace", "CustomResourceDefinition", "Deployment"], document.kind) }
  controller = {
    for key, document in local.keyed : key => merge(document, {
      spec = merge(document.spec, {
        template = merge(document.spec.template, {
          spec = merge(document.spec.template.spec, {
            securityContext = { runAsNonRoot = true, seccompProfile = { type = "RuntimeDefault" } }
            containers = [for container in document.spec.template.spec.containers : merge(container, {
              image = var.image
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

resource "kubernetes_manifest" "controller" {
  for_each = local.controller
  manifest = each.value

  wait {
    rollout = true
  }

  depends_on = [kubernetes_manifest.supporting]
}
