# The CA-publishing Job passes Pod Security `restricted` (#1727): the kubectl image runs as root, so it runs as `nobody`.

mock_provider "kubernetes" {}

variables {
  namespace           = "olf-system"
  base_domain         = "olf.localhost"
  trust_namespaces    = ["olf-dev"]
  bootstrap_job_image = "alpine/k8s:1.31.13"
}

run "publish_ca_job_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_job_v1.publish_ca.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
      && tonumber(kubernetes_job_v1.publish_ca.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
      && kubernetes_job_v1.publish_ca.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_job_v1.publish_ca.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_job_v1.publish_ca.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_job_v1.publish_ca.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
    )
    error_message = "the publish-CA Job must run non-root with seccomp, no escalation and every capability dropped"
  }

  assert {
    condition     = [for env in kubernetes_job_v1.publish_ca.spec[0].template[0].spec[0].container[0].env : env.value if env.name == "HOME"] == ["/tmp"]
    error_message = "kubectl needs a writable HOME when the Job is not root"
  }
}
