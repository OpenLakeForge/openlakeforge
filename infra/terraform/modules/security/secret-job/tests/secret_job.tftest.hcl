mock_provider "kubernetes" {}

variables {
  name           = "demo-credentials"
  namespace      = "olf-system"
  image          = "bootstrap:test"
  script         = "kubectl get secret demo"
  container_name = "credentials"
  job_label      = "demo-credentials"
  labels         = { "openlakeforge.io/component" = "demo" }
  roles          = { own = { namespace = "olf-system", secret_names = ["demo"] } }
}

# Pod Security `restricted` (#1727), for every Job this module makes.
run "job_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_job_v1.this.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
      && tonumber(kubernetes_job_v1.this.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
      && kubernetes_job_v1.this.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_job_v1.this.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_job_v1.this.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_job_v1.this.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      && [for env in kubernetes_job_v1.this.spec[0].template[0].spec[0].container[0].env : env.value if env.name == "HOME"] == ["/tmp"]
    )
    error_message = "the Job must run non-root with seccomp, no escalation, every capability dropped and a writable HOME"
  }
}

run "role_reads_only_the_named_secrets" {
  command = plan

  assert {
    condition = (
      length(kubernetes_role_v1.this["own"].rule) == 2
      && kubernetes_role_v1.this["own"].rule[0].verbs == toset(["create"])
      && kubernetes_role_v1.this["own"].rule[1].verbs == toset(["get"])
      && kubernetes_role_v1.this["own"].rule[1].resource_names == toset(["demo"])
    )
    error_message = "the Job may create Secrets and read only the ones it is given"
  }
}

run "a_new_image_replaces_the_job" {
  command = plan

  variables {
    image = "bootstrap:next"
  }

  assert {
    condition     = output.job.metadata[0].name == "demo-credentials-${substr(sha256("kubectl get secret demobootstrap:next"), 0, 10)}"
    error_message = "the Job's name must change with its image"
  }
}

run "a_role_without_secret_names_is_refused" {
  command = plan

  variables {
    roles = { own = { namespace = "olf-system", secret_names = [] } }
  }

  expect_failures = [var.roles]
}

run "a_hash_input_changes_the_jobs_name" {
  command = plan

  variables {
    name_hash_extra = "uid"
  }

  assert {
    condition     = output.job.metadata[0].name == "demo-credentials-${substr(sha256("kubectl get secret demobootstrap:testuid"), 0, 10)}"
    error_message = "the hash input must change the Job's name"
  }
}

run "further_rules_follow_the_read" {
  command = plan

  variables {
    roles = { own = { namespace = "olf-system", secret_names = ["demo"], extra_rules = [
      { api_groups = ["apps"], resources = ["deployments"], resource_names = ["web"], verbs = ["patch"] },
    ] } }
  }

  assert {
    condition = (
      length(kubernetes_role_v1.this["own"].rule) == 3
      && kubernetes_role_v1.this["own"].rule[1].verbs == toset(["get"])
      && kubernetes_role_v1.this["own"].rule[2].resources == toset(["deployments"])
      && kubernetes_role_v1.this["own"].rule[2].resource_names == toset(["web"])
      && kubernetes_role_v1.this["own"].rule[2].verbs == toset(["patch"])
    )
    error_message = "a further rule must reach the Role as given"
  }
}

run "a_further_rule_without_resource_names_is_refused" {
  command = plan

  variables {
    roles = { own = { namespace = "olf-system", secret_names = ["demo"], extra_rules = [
      { api_groups = [""], resources = ["secrets"], resource_names = [], verbs = ["patch"] },
    ] } }
  }

  expect_failures = [var.roles]
}
