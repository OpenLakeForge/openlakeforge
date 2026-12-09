# Dex and its credentials Job pass Pod Security `restricted` (#1727). The Dex image's USER is the name `dex`
# (uid/gid 1001), which the kubelet cannot prove is not root, so the pod names the number.

mock_provider "kubernetes" {}

variables {
  namespace = "olf-system"
  hostname  = "auth.olf.localhost"
  github = {
    organization         = "acme"
    teams                = { viewer = ["viewers"] }
    oauth_app_secret_ref = { name = "gh", client_id_key = "id", client_secret_key = "secret" }
  }
  clients = {
    perimeter = { redirect_uris = ["http://oauth2.olf.localhost/oauth2/callback"] }
    superset  = { redirect_uris = [] }
  }
  public_clients = ["olf-cli"]
  postgresql_contract = {
    host      = "pg"
    port      = 5432
    databases = { dex = { db_name = "dex", db_user = "dex", credentials_secret_name = "dex-db" } }
  }
}

run "dex_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_deployment_v1.dex.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
      && kubernetes_deployment_v1.dex.spec[0].template[0].spec[0].security_context[0].run_as_user == "1001"
      && kubernetes_deployment_v1.dex.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_deployment_v1.dex.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_deployment_v1.dex.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_deployment_v1.dex.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
    )
    error_message = "Dex must run as uid 1001 with seccomp, no escalation and every capability dropped"
  }
}

run "credentials_job_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_job_v1.credentials.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
      && tonumber(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
      && kubernetes_job_v1.credentials.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      && [for env in kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].env : env.value if env.name == "HOME"] == ["/tmp"]
    )
    error_message = "the Dex credentials Job must run non-root with seccomp, no escalation, every capability dropped and a writable HOME"
  }
}
