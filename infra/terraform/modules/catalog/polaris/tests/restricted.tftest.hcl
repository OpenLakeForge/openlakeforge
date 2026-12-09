# Polaris and its Jobs pass Pod Security `restricted` (#1727): the chart's default pod and container contexts must stay
# (the base values must not override them with a looser one), and the two Jobs this module writes run non-root with no
# privileges. The metastore Job runs as the admin tool image's user (uid 10000, gid 10001), the key Job as `nobody`.

# `olf check` runs module tests on a copy under .tmp/, one level deeper than the tree, so look for the file at both depths.
mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace        = "olf-system"
  base_values_file = fileexists("../../../../infra/helm/values/local/polaris.yaml") ? "../../../../infra/helm/values/local/polaris.yaml" : "../../../../helm/values/local/polaris.yaml"
  catalog_name     = "lakehouse"
  storage_contract = {
    endpoint                = "http://seaweedfs-s3.olf-system:8333"
    region                  = "us-east-1"
    bucket_name             = "lakehouse"
    path_style_access       = true
    credentials_secret_name = "seaweedfs-s3-credentials"
    access_key_id_key       = "access-key"
    secret_access_key_key   = "secret-key"
  }
  postgresql_contract = { polaris_credentials_secret_name = "postgresql-polaris-creds" }
}

run "jobs_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for job in [kubernetes_job_v1.metastore_bootstrap, kubernetes_job_v1.token_broker_key] : (
        job.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
        && tonumber(job.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
        && job.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
        && job.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
        && job.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
        && contains(job.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      )
    ])
    error_message = "the Polaris Jobs must run non-root with seccomp, no escalation and every capability dropped"
  }

  assert {
    condition     = kubernetes_job_v1.metastore_bootstrap.spec[0].template[0].spec[0].security_context[0].run_as_user == "10000"
    error_message = "the metastore Job runs as the admin tool image's numeric user"
  }

  assert {
    condition     = [for env in kubernetes_job_v1.token_broker_key.spec[0].template[0].spec[0].container[0].env : env.value if env.name == "HOME"] == ["/tmp"]
    error_message = "kubectl needs a writable HOME when the key Job is not root"
  }
}

run "chart_context_is_not_loosened" {
  command = plan

  assert {
    condition = (
      !contains(keys(yamldecode(helm_release.polaris.values[0])), "podSecurityContext")
      && !contains(keys(yamldecode(helm_release.polaris.values[0])), "containerSecurityContext")
    )
    error_message = "the base values must leave the chart's restricted pod and container contexts alone"
  }
}
