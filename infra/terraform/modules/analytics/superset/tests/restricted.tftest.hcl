# Every Superset pod passes Pod Security `restricted`: the platform's base values give the web, worker and init
# pods, their wait-for-postgres init containers and Redis a non-root uid, RuntimeDefault seccomp and no privileges, and
# the OIDC copy Job runs as nobody with a writable HOME.

# `olf check` runs module tests on a copy under .tmp/, one level deeper than the tree, so look for the file at both depths.
mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace           = "olf-dev"
  base_values_file    = fileexists("../../../../infra/helm/values/local/superset.yaml") ? "../../../../infra/helm/values/local/superset.yaml" : "../../../../helm/values/local/superset.yaml"
  bootstrap_job_image = "alpine/k8s:test"
  postgresql_contract = {
    host                             = "postgresql.olf-system"
    port                             = 5432
    superset_db_name                 = "superset_dev"
    superset_db_user                 = "superset_dev"
    superset_credentials_secret_name = "postgresql-superset-dev-creds"
  }
  oidc = {
    issuer_url            = "https://auth.data.example.com"
    role_claim            = "groups"
    role_mapping          = { data_engineer = ["acme:eng"] }
    grants                = {}
    sign_out_url          = "https://oauth2.data.example.com/oauth2/sign_out"
    scope                 = "openid email profile"
    client_id             = "superset"
    secret_ref            = { name = "oidc-client-superset", key = "client-secret" }
    secret_namespace      = "olf-system"
    database_redirect_uri = "https://superset-dev.data.example.com/api/v1/database/oauth2/"
    people_catalog        = "lakehouse_dev"
  }
}

run "chart_pods_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for component in ["supersetNode", "supersetWorker", "init"] : (
        yamldecode(helm_release.superset.values[0])[component].podSecurityContext.runAsNonRoot == true
        && yamldecode(helm_release.superset.values[0])[component].podSecurityContext.seccompProfile.type == "RuntimeDefault"
        && yamldecode(helm_release.superset.values[0])[component].containerSecurityContext.allowPrivilegeEscalation == false
        && yamldecode(helm_release.superset.values[0])[component].containerSecurityContext.capabilities.drop == ["ALL"]
        && alltrue([
          for init in yamldecode(helm_release.superset.values[0])[component].initContainers :
          init.securityContext.allowPrivilegeEscalation == false && init.securityContext.capabilities.drop == ["ALL"]
        ])
      )
    ]) && yamldecode(helm_release.superset.values[0]).runAsUser == 1000
    error_message = "the Superset web, worker, init Job and their init containers must run as uid 1000 with seccomp, no escalation and every capability dropped"
  }

  assert {
    condition = (
      yamldecode(helm_release.superset.values[0]).redis.master.containerSecurityContext.runAsNonRoot == true
      && yamldecode(helm_release.superset.values[0]).redis.master.containerSecurityContext.allowPrivilegeEscalation == false
      && yamldecode(helm_release.superset.values[0]).redis.master.containerSecurityContext.capabilities.drop == ["ALL"]
      && yamldecode(helm_release.superset.values[0]).redis.master.podSecurityContext.seccompProfile.type == "RuntimeDefault"
    )
    error_message = "Redis must run non-root with seccomp, no escalation and every capability dropped"
  }
}

run "no_celery_worker_runs" {
  command = plan

  assert {
    condition     = yamldecode(helm_release.superset.values[0]).supersetWorker.replicas.replicaCount == 0
    error_message = "nothing gives a Superset Celery worker work, so the chart must run none"
  }
}

run "oidc_copy_job_runs_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for spec in [kubernetes_job_v1.oidc_secret[0].spec[0].template[0].spec[0]] : (
        spec.container[0].security_context[0].run_as_non_root == true
        && spec.container[0].security_context[0].run_as_user != 0
        && spec.container[0].security_context[0].allow_privilege_escalation == false
        && toset(spec.container[0].security_context[0].capabilities[0].drop) == toset(["ALL"])
        && spec.container[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
        && contains([for mount in spec.container[0].volume_mount : mount.mount_path], "/tmp")
        && one([for env in spec.container[0].env : env.value if env.name == "HOME"]) == "/tmp"
      )
    ])
    error_message = "the OIDC copy Job must run non-root with seccomp, no privileges and a writable HOME"
  }
}

# A mocked plan cannot show the provider planning the installed release's version, so assert that it cannot.
run "a_chart_archive_still_configures_the_release_version" {
  command = plan

  variables {
    chart_package_path = "/charts/superset.tgz"
    chart_version      = "9.9.9"
  }

  assert {
    condition     = helm_release.superset.version == "9.9.9"
    error_message = "a release with upgrade_install must configure its version, or a chart upgrade fails to apply"
  }
}
