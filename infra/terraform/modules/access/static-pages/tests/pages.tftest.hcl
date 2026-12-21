# The portal-off pages are bare HTML served by a locked-down httpd.

mock_provider "kubernetes" {}

variables {
  namespace = "olf-system"
}

run "serves_the_two_bare_pages" {
  command = plan

  assert {
    condition = (
      kubernetes_config_map_v1.pages.data["index.html"] == "<html>OpenLakeForge</html>\n"
      && kubernetes_config_map_v1.pages.data["signed-out.html"] == "<html>Signed out</html>\n"
    )
    error_message = "the base domain root and signed-out.html must be the bare one-line pages"
  }
}

run "runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_deployment_v1.static_pages.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_deployment_v1.static_pages.spec[0].template[0].spec[0].container[0].security_context[0].read_only_root_filesystem == true
      && kubernetes_deployment_v1.static_pages.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_deployment_v1.static_pages.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      && can(regex("@sha256:[0-9a-f]{64}$", kubernetes_deployment_v1.static_pages.spec[0].template[0].spec[0].container[0].image))
    )
    error_message = "the static pages must run non-root, read-only, with every capability dropped and a digest-pinned image"
  }
}
