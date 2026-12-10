# The webserver and the daemon pass Pod Security `restricted` (#1727): the platform's base values give both pods, and
# the check-db-ready init container the chart derives from them, a non-root uid, RuntimeDefault seccomp and no
# privileges, with writable emptyDirs where the root-owned image would otherwise be written.

# `olf check` runs module tests on a copy under .tmp/, one level deeper than the tree, so look for the file at both depths.
mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace             = "olf-dev"
  stage                 = "dev"
  base_values_file      = fileexists("../../../../infra/helm/values/local/dagster.yaml") ? "../../../../infra/helm/values/local/dagster.yaml" : "../../../../helm/values/local/dagster.yaml"
  artifact_bucket_name  = "ops"
  artifact_base_uri     = "s3://ops/activations/dev"
  run_artifact_base_uri = "s3://ops/runs"
  log_base_uri          = "s3://ops/logs"
  catalog_contract      = {}
  governance_contract   = { enabled = false }
  query_contract        = { service_name = "trino", http_port = 8080, catalog_name = "iceberg" }
  postgresql_contract = {
    host                            = "postgresql"
    port                            = 5432
    dagster_db_name                 = "dagster"
    dagster_db_user                 = "dagster"
    dagster_credentials_secret_name = "dagster-db"
  }
  storage_contract = {
    endpoint    = "http://seaweedfs-s3.olf-system:8333"
    region      = "us-east-1"
    bucket_name = "ops"
  }
}

run "webserver_and_daemon_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for component in ["dagsterWebserver", "dagsterDaemon"] : (
        yamldecode(helm_release.dagster.values[0])[component].podSecurityContext.runAsNonRoot == true
        && yamldecode(helm_release.dagster.values[0])[component].podSecurityContext.seccompProfile.type == "RuntimeDefault"
        && yamldecode(helm_release.dagster.values[0])[component].securityContext.runAsNonRoot == true
        && yamldecode(helm_release.dagster.values[0])[component].securityContext.allowPrivilegeEscalation == false
        && yamldecode(helm_release.dagster.values[0])[component].securityContext.capabilities.drop == ["ALL"]
        && contains([for mount in yamldecode(helm_release.dagster.values[0])[component].volumeMounts : mount.mountPath], "/opt/dagster/dagster_home")
        && contains([for mount in yamldecode(helm_release.dagster.values[0])[component].volumeMounts : mount.mountPath], "/tmp")
      )
    ])
    error_message = "the Dagster webserver and daemon must run non-root with seccomp, no escalation and every capability dropped"
  }
}
