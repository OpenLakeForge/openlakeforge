# The perimeter proxies and the cookie-secret Job pass Pod Security `restricted` (#1727).

mock_provider "kubernetes" {}

variables {
  namespace     = "olf-system"
  base_domain   = "olf.localhost"
  callback_host = "oauth2.olf.localhost"
  portal_url    = "http://olf.localhost"
  identity_roles = {
    precedence = ["platform-admin", "data-engineer", "viewer"]
    grants     = { orchestration = { "platform-admin" = "a", "data-engineer" = "b" } }
  }
  role_mapping      = { "platform-admin" = ["g1"], "data-engineer" = ["g2"], viewer = ["g3"] }
  role_claim        = "groups"
  issuer_url        = "http://auth.olf.localhost"
  client_id         = "perimeter"
  cli_client_id     = "olf-cli"
  client_secret_ref = { name = "s", key = "k" }
  protected_refs    = ["shared/portal", "stage/dev/orchestration"]
}

run "cookie_secret_job_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_job_v1.cookie_secret.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
      && tonumber(kubernetes_job_v1.cookie_secret.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
      && kubernetes_job_v1.cookie_secret.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_job_v1.cookie_secret.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_job_v1.cookie_secret.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_job_v1.cookie_secret.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
    )
    error_message = "the cookie-secret Job must run non-root with seccomp, no escalation and every capability dropped"
  }
}

run "proxy_runs_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for floor, deployment in kubernetes_deployment_v1.proxy : (
        deployment.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
        && deployment.spec[0].template[0].spec[0].container[0].security_context[0].run_as_user > 0
        && deployment.spec[0].template[0].spec[0].container[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
        && deployment.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
        && contains(deployment.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      )
    ])
    error_message = "every proxy container must run non-root with seccomp, no escalation and every capability dropped"
  }
}
