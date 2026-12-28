# The API's CSRF origin and the per-person query switch reach its settings.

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

  bootstrap_job_image = "bootstrap:test"
  query_endpoints = {
    dev = { statement_url = "https://trino.olf-system.svc.cluster.local:8443/v1/statement", catalog = "lakehouse_dev" }
  }
}

run "defaults_refuse_cross_origin_writes_and_queries" {
  command = plan

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).person_query == false
    error_message = "person_query must default to false"
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).public_origin == null
    error_message = "public_origin must default to unset"
  }
}

run "origin_and_query_switch_are_rendered" {
  command = plan

  variables {
    public_origin = "http://olf.localhost"
    person_query  = true
  }

  assert {
    condition = (
      jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).public_origin == "http://olf.localhost"
      && jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).person_query == true
    )
    error_message = "public_origin and person_query must reach settings.json"
  }
}

# The query endpoints and the signing key follow person_query alone.
run "query_endpoints_and_signing_key_are_absent_without_person_query" {
  command = plan

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).query_endpoints == {}
    error_message = "query_endpoints must not be rendered while person_query is false"
  }

  assert {
    condition     = length(kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].container[0].env) == 0
    error_message = "no signing key may be mounted while person_query is false"
  }

  assert {
    condition     = length(module.query_signing_key) == 0
    error_message = "no signing key may be minted while person_query is false"
  }
}

run "query_endpoints_and_signing_key_are_wired_with_person_query" {
  command = plan

  variables {
    public_origin = "http://olf.localhost"
    person_query  = true
  }

  assert {
    condition = (
      jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).query_endpoints.dev.catalog == "lakehouse_dev"
      && startswith(jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).query_endpoints.dev.statement_url, "https://trino.")
    )
    error_message = "each stage's statement URL and catalog must reach settings.json"
  }

  assert {
    condition = [
      for env in kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].container[0].env :
      env.value_from[0].secret_key_ref[0].name if env.name == "OPENLAKEFORGE_QUERY_SIGNING_KEY"
    ] == ["platform-api-query-signing-key"]
    error_message = "the signing key must be mounted once, from the Secret the Job mints"
  }

  # The value is minted in-cluster; neither the settings, which land in a
  # ConfigMap, nor the module's outputs may name it.
  assert {
    condition     = !strcontains(kubernetes_config_map_v1.settings.data["settings.json"], "signing")
    error_message = "the settings file must not mention the signing key"
  }

  assert {
    condition     = !strcontains(jsonencode([output.service_name, output.service_port, output.path]), "signing")
    error_message = "no output may carry the signing key"
  }
}

# Keys come from the issuer's Service when one is given.
run "internal_issuer_url_sets_the_jwks_url" {
  command = plan

  variables {
    internal_issuer_url = "http://dex.olf-system.svc.cluster.local:5556"
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).jwks_url == "http://dex.olf-system.svc.cluster.local:5556/keys"
    error_message = "jwks_url must be the internal URL's /keys"
  }
}

run "no_internal_issuer_url_keeps_discovery" {
  command = plan

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).jwks_url == null
    error_message = "jwks_url must be unset without an internal issuer URL"
  }
}

# Each stage's quality key is mounted under its own names, and the
# settings carry the prefix it reads.
run "quality_keys_are_mounted_per_stage" {
  command = plan

  variables {
    quality_manifests           = { dev = "s3://ops/activations/dev/" }
    quality_reader_secret_names = { dev = "platform-api-quality-reader-dev-s3-creds" }
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).quality_manifests == { dev = "s3://ops/activations/dev/" }
    error_message = "the stage's quality prefix must reach settings.json"
  }

  assert {
    condition = (
      { for env in kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].container[0].env : env.name => env.value_from[0].secret_key_ref[0].name }
      == {
        OPENLAKEFORGE_QUALITY_ACCESS_KEY_ID_DEV     = "platform-api-quality-reader-dev-s3-creds"
        OPENLAKEFORGE_QUALITY_SECRET_ACCESS_KEY_DEV = "platform-api-quality-reader-dev-s3-creds"
      }
    )
    error_message = "the quality key must be mounted under the stage's own variable names"
  }
}

run "the_alert_state_and_its_key_reach_the_api" {
  command = plan

  variables {
    alerts_state_base_uri          = "s3://ops/alerts/"
    alert_state_reader_secret_name = "platform-api-alert-state-s3-creds"
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).alerts_state_base_uri == "s3://ops/alerts/"
    error_message = "the evaluator's base must reach settings.json"
  }

  assert {
    condition = (
      { for env in kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].container[0].env : env.name => env.value_from[0].secret_key_ref[0].name }
      == {
        OPENLAKEFORGE_ALERTS_ACCESS_KEY_ID     = "platform-api-alert-state-s3-creds"
        OPENLAKEFORGE_ALERTS_SECRET_ACCESS_KEY = "platform-api-alert-state-s3-creds"
      }
    )
    error_message = "the alert state key must be mounted under its own variable names, never boto3's"
  }
}

run "no_alert_state_by_default" {
  command = plan

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).alerts_state_base_uri == null
    error_message = "without an evaluator the route has no state to read"
  }
}

run "the_collector_probe_url_reaches_the_settings" {
  command = plan

  variables {
    log_collector_probe_url = "http://log-collector-probe.olf-system.svc:2021"
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).log_collector_probe_url == "http://log-collector-probe.olf-system.svc:2021"
    error_message = "the spool probe URL must reach settings.json"
  }
}

run "the_platform_log_archive_reaches_the_settings" {
  command = plan

  variables {
    platform_log_archive = { base_uri = "s3://ops/platform/logs", namespace = "olf-system" }
  }

  assert {
    condition = (
      jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).platform_log_archive.base_uri == "s3://ops/platform/logs"
      && jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).platform_log_archive.namespace == "olf-system"
    )
    error_message = "the platform log archive must reach settings.json"
  }
}

run "the_polaris_health_url_reaches_the_settings" {
  command = plan

  variables {
    polaris_health_url = "http://polaris-mgmt.olf-system.svc:8182"
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).polaris_health_url == "http://polaris-mgmt.olf-system.svc:8182"
    error_message = "the Polaris readiness URL must reach settings.json"
  }
}

run "metrics_default_to_disabled" {
  command = plan

  assert {
    condition = (
      jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).metrics_enabled == false
      && jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).metrics_url == null
    )
    error_message = "a deployment that passes no metrics must render them disabled, with no URL"
  }
}

run "the_metrics_backend_reaches_the_settings" {
  command = plan

  variables {
    metrics = { enabled = true, query_url = "http://prometheus.olf-system.svc:9090", retention_days = 3 }
  }

  assert {
    condition = (
      jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).metrics_url == "http://prometheus.olf-system.svc:9090"
      && jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).metrics_retention_days == 3
    )
    error_message = "the metrics query URL and retention must reach settings.json"
  }
}

run "a_metrics_url_without_metrics_enabled_is_refused" {
  command = plan

  variables {
    metrics = { enabled = false, query_url = "http://prometheus.olf-system.svc:9090" }
  }

  expect_failures = [var.metrics]
}

# The log archive's retention is stated only where the provider applies one.
run "no_log_retention_by_default" {
  command = plan

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).log_archive_retention_days == null
    error_message = "a deployment that passes no retention must state none"
  }
}

run "the_log_retention_reaches_the_settings" {
  command = plan

  variables {
    log_archive_retention_days = 30
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).log_archive_retention_days == 30
    error_message = "the log archive's retention must reach settings.json"
  }
}

run "a_fractional_log_retention_is_refused" {
  command = plan

  variables {
    log_archive_retention_days = 0.5
  }

  expect_failures = [var.log_archive_retention_days]
}

# The run quality answer's runbook link.
run "the_runbook_base_reaches_the_settings" {
  command = plan

  variables {
    runbook_base_url = "https://docs.example.test/alerts.md"
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).runbook_base_url == "https://docs.example.test/alerts.md"
    error_message = "the runbook page must reach settings.json"
  }
}

run "a_runbook_base_with_a_fragment_is_refused" {
  command = plan

  variables {
    runbook_base_url = "https://docs.example.test/alerts.md#quality"
  }

  expect_failures = [var.runbook_base_url]
}

# The read-only root filesystem leaves the governed-context reads a scratch directory, and only that one.
run "the_object_store_reaches_the_settings" {
  command = plan

  variables {
    object_store = "scaleway"
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).object_store == "scaleway"
    error_message = "object_store must reach settings.json"
  }
}

run "an_unknown_object_store_is_refused" {
  command = plan

  variables {
    object_store = "floppy"
  }

  expect_failures = [var.object_store]
}

run "the_read_only_pod_has_a_bounded_writable_tmp" {
  command = plan

  assert {
    condition = (
      kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].container[0].security_context[0].read_only_root_filesystem == true
      && one([for m in kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].container[0].volume_mount : m.mount_path if m.name == "scratch"]) == "/tmp"
      && one([for v in kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].volume : v.empty_dir[0].size_limit if v.name == "scratch"]) == "64Mi"
    )
    error_message = "the pod must keep a read-only root filesystem and mount a 64Mi emptyDir at /tmp"
  }
}

# The API builds the FQNs of a stage's tables from its catalog database as OpenMetadata names it.
run "openmetadata_databases_reach_settings" {
  command = plan

  variables {
    openmetadata_databases = { dev = "polaris.lakehouse_dev" }
  }

  assert {
    condition     = jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).openmetadata_databases == { dev = "polaris.lakehouse_dev" }
    error_message = "openmetadata_databases must reach settings.json"
  }
}

run "another_stages_database_is_refused" {
  command = plan

  variables {
    openmetadata_databases = { dev = "polaris.lakehouse_prod" }
  }

  expect_failures = [var.openmetadata_databases]
}

run "duckdb_gateways_reach_the_settings_and_their_keys_the_environment" {
  command = plan

  variables {
    public_origin = "http://olf.localhost"
    person_query  = true
    query_engine  = "duckdb"
    query_gateways = {
      dev = {
        url             = "http://gateway.olf-dev-query.svc.cluster.local:8080"
        catalog_url     = "http://polaris.olf-system:8181/api/catalog"
        catalog         = "lakehouse_dev"
        key_secret_name = "olf-query-gateway-key-dev"
      }
    }
  }

  assert {
    condition = (
      jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).query_engine == "duckdb"
      && jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).query_gateways.dev.url == "http://gateway.olf-dev-query.svc.cluster.local:8080"
      && jsondecode(kubernetes_config_map_v1.settings.data["settings.json"]).query_gateways.dev.catalog == "lakehouse_dev"
    )
    error_message = "the engine and each gateway's URL, catalog URL and catalog must reach settings.json"
  }

  assert {
    condition = [
      for env in kubernetes_deployment_v1.platform_api.spec[0].template[0].spec[0].container[0].env :
      env.value_from[0].secret_key_ref[0].name if env.name == "OPENLAKEFORGE_QUERY_GATEWAY_KEY_DEV"
    ] == ["olf-query-gateway-key-dev"]
    error_message = "the gateway key must be mounted from its Secret"
  }

  assert {
    condition     = !strcontains(kubernetes_config_map_v1.settings.data["settings.json"], "olf-query-gateway-key")
    error_message = "the settings file must not name the key Secret"
  }
}
