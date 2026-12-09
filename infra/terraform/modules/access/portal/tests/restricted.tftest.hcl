# The portal passes Pod Security `restricted` (#1727): it already ran non-root, and now sets seccomp too.

mock_provider "kubernetes" {}

variables {
  namespace = "olf-system"
  links     = {}
}

run "portal_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_deployment_v1.portal.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_deployment_v1.portal.spec[0].template[0].spec[0].container[0].security_context[0].run_as_user > 0
      && kubernetes_deployment_v1.portal.spec[0].template[0].spec[0].container[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_deployment_v1.portal.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_deployment_v1.portal.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
    )
    error_message = "the portal must run non-root with seccomp, no escalation and every capability dropped"
  }
}
