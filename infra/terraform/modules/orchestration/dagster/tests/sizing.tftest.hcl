# A larger cluster raises the run limit and each Floe Job's resources and timeout; without them the base values and
# floe_profile.py's own defaults stay in force.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace             = "olf-dev"
  stage                 = "dev"
  base_values_file      = "tests/base-values.yaml"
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
    endpoint    = "https://s3.gra.io.cloud.ovh.net"
    region      = "gra"
    bucket_name = "ops"
  }
}

run "without_sizing_the_defaults_stay" {
  command = plan

  assert {
    condition     = length([for item in local.runtime_env : item if startswith(item.name, "OPENLAKEFORGE_FLOE_JOB_")]) == 0
    error_message = "no Floe Job size may reach the pods unless one is given"
  }

  assert {
    condition     = !contains(keys(yamldecode(helm_release.dagster.values[1]).dagsterDaemon), "runMonitoring")
    error_message = "the base values file's run limit must stay when none is given"
  }
}

run "a_size_reaches_the_floe_job_and_the_run_limit" {
  command = plan

  variables {
    max_run_seconds = 86400
    floe_job_sizing = {
      cpu_request       = "4"
      memory_request_mb = 16384
      memory_limit_mb   = 32768
      timeout_seconds   = 43200
    }
  }

  assert {
    condition = { for item in local.runtime_env : item.name => item.value if startswith(item.name, "OPENLAKEFORGE_FLOE_JOB_") } == {
      OPENLAKEFORGE_FLOE_JOB_CPU_REQUEST       = "4"
      OPENLAKEFORGE_FLOE_JOB_MEMORY_REQUEST_MB = "16384"
      OPENLAKEFORGE_FLOE_JOB_MEMORY_LIMIT_MB   = "32768"
      OPENLAKEFORGE_FLOE_JOB_TIMEOUT_SECONDS   = "43200"
    }
    error_message = "each Floe Job size field must reach the run pods as its OPENLAKEFORGE_FLOE_JOB_* variable"
  }

  assert {
    condition     = yamldecode(helm_release.dagster.values[1]).dagsterDaemon.runMonitoring.maxRuntimeSeconds == 86400
    error_message = "max_run_seconds must set the daemon's maxRuntimeSeconds"
  }
}

run "without_trino_the_run_pods_get_no_trino_environment" {
  command = plan

  variables {
    trino_enabled = false
  }

  assert {
    condition     = length([for item in local.runtime_env : item if strcontains(item.name, "TRINO")]) == 0
    error_message = "a stage without Trino must not carry a Trino host, port, catalog or dbt user"
  }
}

run "with_trino_the_run_pods_get_its_environment" {
  command = plan

  assert {
    condition = toset([for item in local.runtime_env : item.name if strcontains(item.name, "TRINO")]) == toset([
      "OPENLAKEFORGE_QUERY_TRINO_HOST", "OPENLAKEFORGE_QUERY_TRINO_PORT", "OPENLAKEFORGE_QUERY_TRINO_CATALOG", "OPENLAKEFORGE_DBT_TRINO_USER",
    ])
    error_message = "a stage with Trino keeps its host, port, catalog and dbt user"
  }
}
