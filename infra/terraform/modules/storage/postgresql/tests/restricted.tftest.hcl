# PostgreSQL and its Jobs pass Pod Security `restricted` (#1727). The image starts as root and drops to `postgres`
# (uid/gid 70); run as that user from the start, with fsGroup on the data volume and PGDATA inside the mount.

mock_provider "kubernetes" {}

variables {
  namespace = "olf-system"
}

run "workload_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_stateful_set_v1.postgresql.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
      && kubernetes_stateful_set_v1.postgresql.spec[0].template[0].spec[0].security_context[0].run_as_user == "70"
      && kubernetes_stateful_set_v1.postgresql.spec[0].template[0].spec[0].security_context[0].fs_group == "70"
      && kubernetes_stateful_set_v1.postgresql.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_stateful_set_v1.postgresql.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && kubernetes_stateful_set_v1.postgresql.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && contains(kubernetes_stateful_set_v1.postgresql.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
    )
    error_message = "the PostgreSQL pod must run as uid 70 with seccomp, no escalation and every capability dropped"
  }
}

run "jobs_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for job in [kubernetes_job_v1.bootstrap, kubernetes_job_v1.credentials] : (
        job.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
        && tonumber(job.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
        && job.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
        && job.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
        && job.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
        && contains(job.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      )
    ])
    error_message = "the PostgreSQL Jobs must run non-root with seccomp, no escalation and every capability dropped"
  }
}
