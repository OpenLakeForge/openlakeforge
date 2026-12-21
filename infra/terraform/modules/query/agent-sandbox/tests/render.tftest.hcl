# The release manifest, applied document by document: the namespace and CRDs first, the namespaced objects next and the
# controller last, with the catalog's digest in place of the manifest's tag. The fixture is a cut-down manifest.

mock_provider "kubernetes" {}

variables {
  manifest_path    = "tests/agent-sandbox-fixture.yaml"
  image            = "registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  namespace_labels = { "openlakeforge.io/scope" = "agent-sandbox" }
}

run "the_documents_are_split_by_what_must_exist_first" {
  command = plan

  assert {
    condition     = toset(keys(local.foundation)) == toset(["CustomResourceDefinition/sandboxes.agents.x-k8s.io", "Namespace/agent-sandbox-system"])
    error_message = "the namespace and the CRDs are applied first"
  }

  assert {
    condition     = toset(keys(local.supporting)) == toset(["ServiceAccount/agent-sandbox-controller"]) && toset(keys(local.controller)) == toset(["Deployment/agent-sandbox-controller"])
    error_message = "namespaced objects follow, and the Deployment is last"
  }
}

run "the_controller_runs_the_catalog_digest_and_the_namespace_carries_its_scope" {
  command = plan

  assert {
    condition     = kubernetes_manifest.controller["Deployment/agent-sandbox-controller"].manifest.spec.template.spec.containers[0].image == var.image
    error_message = "the manifest's tag must be replaced by the catalog's digest reference"
  }

  assert {
    condition     = local.foundation["Namespace/agent-sandbox-system"].metadata.labels["openlakeforge.io/scope"] == "agent-sandbox"
    error_message = "the network policy rows select the namespace by its scope label"
  }
}

run "an_image_without_a_digest_is_refused" {
  command = plan

  variables {
    image = "registry.k8s.io/agent-sandbox/agent-sandbox-controller:v1"
  }

  expect_failures = [var.image]
}
