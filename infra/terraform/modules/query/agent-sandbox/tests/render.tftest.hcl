# The release manifest, applied document by document: the namespace and CRDs first, the namespaced objects next and the
# controller last, with the catalog's digest in place of the manifest's tag and a restricted securityContext. The
# fixture is a cut-down manifest.

mock_provider "kubernetes" {}

variables {
  manifest_path    = "tests/agent-sandbox-fixture.yaml"
  image            = "registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  namespace_labels = { "openlakeforge.io/scope" = "agent-sandbox" }
  watch_namespaces = ["olf-dev-query", "olf-prod-query"]
}

run "the_documents_are_applied_as_their_own_resources_in_order" {
  command = plan

  assert {
    condition = (
      length(kubernetes_manifest.foundation) == 2
      && kubernetes_manifest.foundation["Namespace/agent-sandbox-system"].manifest.kind == "Namespace"
      && kubernetes_manifest.foundation["CustomResourceDefinition/sandboxes.agents.x-k8s.io"].manifest.kind == "CustomResourceDefinition"
    )
    error_message = "the namespace and the CRDs are applied first"
  }

  assert {
    condition = (
      length(kubernetes_manifest.supporting) == 3
      && kubernetes_manifest.supporting["ServiceAccount/agent-sandbox-controller"].manifest.metadata.namespace == "agent-sandbox-system"
      && length(kubernetes_manifest.controller) == 1
      && kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.metadata.namespace == "agent-sandbox-system"
    )
    error_message = "namespaced objects follow in the manifest's namespace, and the Deployment is last"
  }

  assert {
    condition     = kubernetes_manifest.foundation["Namespace/agent-sandbox-system"].manifest.metadata.labels["openlakeforge.io/scope"] == "agent-sandbox"
    error_message = "the network policy rows select the namespace by its scope label"
  }
}

run "the_controller_runs_the_catalog_digest_restricted" {
  command = plan

  assert {
    condition     = kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.containers[0].image == var.image
    error_message = "the manifest's tag must be replaced by the catalog's digest reference"
  }

  assert {
    condition = (
      kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.securityContext.runAsNonRoot == true
      && kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.securityContext.seccompProfile.type == "RuntimeDefault"
    )
    error_message = "the pod must run as non-root under the runtime's default seccomp profile"
  }

  assert {
    condition = (
      kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.containers[0].securityContext.allowPrivilegeEscalation == false
      && kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.containers[0].securityContext.readOnlyRootFilesystem == true
      && kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.containers[0].securityContext.capabilities.drop == ["ALL"]
    )
    error_message = "the container must drop every capability, refuse privilege escalation and keep its root filesystem read-only"
  }
}

run "an_image_without_a_digest_is_refused" {
  command = plan

  variables {
    image = "registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1"
  }

  expect_failures = [var.image]
}

run "the_controller_gets_no_cluster_wide_binding" {
  command = plan

  assert {
    condition     = length([for key, resource in kubernetes_manifest.supporting : key if endswith(resource.manifest.kind, "RoleBinding")]) == 0
    error_message = "the manifest's ClusterRoleBindings must be left out"
  }

  assert {
    condition = (
      output.controller.service_account == { name = "agent-sandbox-controller", namespace = "agent-sandbox-system" }
      && toset(output.controller.cluster_roles) == toset(["agent-sandbox-controller", "agent-sandbox-controller-extensions"])
    )
    error_message = "the query namespaces bind the roles those ClusterRoleBindings named, to the same ServiceAccount"
  }

  assert {
    condition     = toset(flatten([for rule in kubernetes_role_v1.leader_election.rule : rule.resources])) == toset(["leases", "events"])
    error_message = "in its own namespace the controller may touch leases and events only"
  }
}

run "the_controller_watches_only_the_query_namespaces" {
  command = plan

  assert {
    condition = kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.containers[0].args == [
      "--leader-elect=true", "--extensions", "--namespace=olf-dev-query,olf-prod-query",
    ]
    error_message = "the manifest's arguments are kept and the watched namespaces added"
  }
}

run "watching_no_namespace_is_refused" {
  command = plan

  variables {
    watch_namespaces = []
  }

  expect_failures = [var.watch_namespaces]
}
