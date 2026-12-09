# The platform API's Jobs pass Pod Security `restricted` (#1727); its Deployment already sets the full context.

mock_provider "kubernetes" {}

variables {
  namespace    = "olf-system"
  image        = "platform-api:test"
  issuer_url   = "http://auth.olf.localhost"
  audiences    = ["olf-cli"]
  role_claim   = "groups"
  role_mapping = { viewer = ["g"] }
  precedence   = ["viewer"]
  stages       = ["dev"]

  bootstrap_job_image    = "bootstrap:test"
  person_query           = true
  superset_service_users = { dev = "olf-dev" }
  query_endpoints = {
    dev = { statement_url = "https://trino.olf-system.svc.cluster.local:8443/v1/statement", catalog = "lakehouse_dev" }
  }
}

run "jobs_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for job in [kubernetes_job_v1.query_signing_key[0], kubernetes_job_v1.superset_users[0]] : (
        job.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
        && tonumber(job.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
        && job.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
        && job.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
        && job.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
        && contains(job.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
        && [for env in job.spec[0].template[0].spec[0].container[0].env : env.value if env.name == "HOME"] == ["/tmp"]
      )
    ])
    error_message = "the platform API Jobs must run non-root with seccomp, no escalation, every capability dropped and a writable HOME"
  }
}
