# How the local root wires identity and per-person queries, asserted on the
# planned values the modules receive rather than on the root's source. Nothing
# here needs a cluster: providers are mocked and the three cluster lookups and the
# foundation state are overridden.

mock_provider "kubernetes" {}
mock_provider "helm" {}
mock_provider "random" {}

override_data {
  target = data.terraform_remote_state.local_foundation[0]
  values = {
    outputs = {
      foundation_contract = {
        provider            = "local"
        implementation      = "kind"
        cluster_name        = "test"
        kube_context        = "kind-test"
        kubeconfig_path     = "/nonexistent/kubeconfig"
        cluster_config_path = "/nonexistent/kind.yaml"
      }
    }
  }
}

override_data {
  target = data.kubernetes_service_v1.apiserver
  values = { spec = [{ cluster_ip = "10.96.0.1" }] }
}

override_data {
  target = data.kubernetes_endpoints_v1.apiserver
  values = { subset = [{ address = [{ ip = "172.18.0.2" }] }] }
}

override_data {
  target = data.kubernetes_nodes.all
  values = { nodes = [{ status = [{ addresses = [{ type = "InternalIP", address = "172.18.0.2" }] }] }] }
}

variables {
  stages = {
    dev  = { enabled = true, analytics = true, governance = false }
    prod = { enabled = true, analytics = true, governance = false }
  }
  bucket_names = {
    dev  = { bronze = "olf-dev-bronze", silver = "olf-dev-silver", gold = "olf-dev-gold" }
    prod = { bronze = "olf-prod-bronze", silver = "olf-prod-silver", gold = "olf-prod-gold" }
  }
  access_base_domain = "olf.localhost"
  platform_api_image = "platform-api:test"
  ops_bucket_name    = "olf-ops"
  identity_issuer    = "github"
  identity_github = {
    organization = "acme"
    teams        = { platform-admin = ["admins"], data-engineer = ["eng"], analyst = ["an"], viewer = ["all"] }
    oauth_app_secret_ref = {
      name              = "github-oauth"
      client_id_key     = "id"
      client_secret_key = "secret"
    }
  }
}

run "dex_serves_person_queries" {
  command = plan

  variables {
    access_tls = "local-ca"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).person_query == true
    error_message = "person_query must be on with Dex"
  }

  assert {
    condition     = keys(jsondecode(module.platform_api[0].settings_json).query_endpoints) == ["dev", "prod"]
    error_message = "query_endpoints must name exactly the stages with a person query route"
  }

  assert {
    condition = alltrue([
      for stage, endpoint in jsondecode(module.platform_api[0].settings_json).query_endpoints :
      endpoint.catalog == "lakehouse_${stage}" && endpoint.statement_url == "http://trino.olf-${stage}.svc.cluster.local:8080/v1/statement"
    ])
    error_message = "each endpoint names its stage's lakehouse_<stage> catalog and its own coordinator's plain HTTP URL: Trino has no authentication of its own"
  }

  assert {
    condition     = keys(module.trino) == ["dev", "prod"]
    error_message = "one Trino coordinator per enabled stage"
  }

  assert {
    condition = alltrue([
      for stage in ["dev", "prod"] :
      local.provider_contracts.stages[stage].query.service_ref == "stage/${stage}/query" && local.provider_contracts.stages[stage].query.endpoint == "http://trino.olf-${stage}:8080"
    ])
    error_message = "each stage's query binding names its own coordinator in its own namespace"
  }

  assert {
    condition     = [for ref in keys(output.route_groups) : ref if endswith(ref, "/query") || endswith(ref, "/query_api")] == ["stage/dev/query", "stage/dev/query_api", "stage/prod/query", "stage/prod/query_api"]
    error_message = "Trino is routed per stage, both the host and its /v1 path"
  }

  assert {
    condition     = [for ref, route in local.ingress_routes : ref if try(route.buffered, false)] == ["stage/dev/query", "stage/dev/query_api", "stage/prod/query", "stage/prod/query_api"]
    error_message = "Traefik buffers Trino's routes and no other: the rest may stream"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).public_origin == "https://olf.localhost"
    error_message = "public_origin must carry the route scheme and the base domain"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).audiences == ["olf-cli"]
    error_message = "the API accepts olf-cli's audience alone, never the perimeter's"
  }

  assert {
    condition     = module.perimeter[0].login_audience == "olf-cli"
    error_message = "the perimeter requests olf-cli's audience with Dex"
  }

  assert {
    condition     = jsonencode(module.dex[0].public_client_trusted_peers) == jsonencode({ "olf-cli" = ["perimeter", "superset"] })
    error_message = "Dex lets the perimeter and Superset obtain tokens for olf-cli"
  }

  assert {
    condition = alltrue([for stage in keys(var.stages) :
      contains(module.dex[0].client_redirect_uris["superset"], "https://superset-${stage}.olf.localhost/api/v1/database/oauth2/")
    ])
    error_message = "Dex must accept Superset's database OAuth2 redirect on every analytics stage"
  }

  assert {
    condition     = [for ref, group in output.route_groups : ref if group == module.perimeter[0].api_group] == ["platform-api"]
    error_message = "only the platform-api route uses the API middleware group"
  }
}

run "external_issuer_leaves_person_queries_off" {
  command = plan

  variables {
    identity_issuer = "external"
    identity_external = {
      issuer_url   = "https://issuer.example.com"
      role_claim   = "groups"
      role_mapping = { platform-admin = ["admins"], data-engineer = ["eng"], analyst = ["an"], viewer = ["all"] }
    }
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).person_query == false
    error_message = "person_query must be off without Dex"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).query_endpoints == {}
    error_message = "no query endpoints without person queries"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).audiences == ["olf-cli"]
    error_message = "the API accepts olf-cli's audience alone"
  }

  assert {
    condition     = module.perimeter[0].login_audience == null
    error_message = "no login audience without Dex"
  }

  assert {
    condition     = length(module.dex) == 0
    error_message = "an external issuer deploys no Dex"
  }

  assert {
    condition     = [for ref, group in output.route_groups : ref if group == module.perimeter[0].api_group] == ["platform-api"]
    error_message = "only the platform-api route uses the API middleware group"
  }
}

# ADR 0021, decision 8: without identity the API serves every caller anonymously, behind no perimeter.
run "plain_http_without_identity_serves_the_api_anonymously" {
  command = plan

  variables {
    identity_issuer = null
    access_tls      = "none"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).object_store == "seaweedfs"
    error_message = "the portal names the in-cluster SeaweedFS"
  }

  assert {
    condition     = length(module.platform_api) == 1 && length(module.perimeter) == 0
    error_message = "no identity deploys the API and no perimeter"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).anonymous_role == "platform-admin"
      && jsondecode(module.platform_api[0].settings_json).issuer_url == null
      && jsondecode(module.platform_api[0].settings_json).openmetadata_url == null
      && jsondecode(module.platform_api[0].settings_json).public_origin == "http://olf.localhost"
      && jsondecode(module.platform_api[0].settings_json).person_query == true
      && length(jsondecode(module.platform_api[0].settings_json).query_endpoints) > 0
    )
    error_message = "the anonymous API has the highest role, no issuer, no OpenMetadata, the plain-HTTP origin and queries"
  }

  assert {
    condition     = output.route_groups["platform-api"] == ""
    error_message = "the anonymous API's route sits behind no perimeter group"
  }
}

run "portal_image_override_reaches_the_portal" {
  command = plan

  variables {
    portal_image = "ghcr.io/openlakeforge/openlakeforge-portal:pr-1@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  }

  assert {
    condition     = module.portal[0].image == var.portal_image
    error_message = "portal_image must reach the portal module"
  }
}

run "portal_keeps_its_pin_when_no_image_is_given" {
  command = plan

  assert {
    condition     = can(regex("^ghcr.io/openlakeforge/openlakeforge-portal:[^@]+@sha256:[0-9a-f]{64}$", module.portal[0].image))
    error_message = "an unset portal_image must leave the module's digest-pinned default"
  }
}

run "portal_image_must_be_pinned_by_digest" {
  command = plan

  variables {
    portal_image = "ghcr.io/openlakeforge/openlakeforge-portal:pr-1"
  }

  expect_failures = [var.portal_image]
}

run "no_stage_pod_is_sent_to_the_e2e_edge" {
  command = plan

  variables {
    access_tls             = "external"
    access_test_edge       = true
    access_trusted_proxies = ["10.244.0.0/16"]
  }

  assert {
    condition = !anytrue([
      for f in local.policy_flows : anytrue([for s in flatten([f.from]) : s.scope == "stage"])
      if try(f.to.pods, {}) == local.test_edge_pods || try(f.to.pods["app.kubernetes.io/name"], "") == "traefik"
    ])
    error_message = "the edge and the ingress forward to the Dex route too, and no stage pod calls a public route"
  }

  assert {
    condition     = alltrue([for stage in ["dev", "prod"] : anytrue([for key in keys(module.network_policy.stage_pod_policy_names) : startswith(key, "${stage}/f31-")])])
    error_message = "F31 renders as a pod-narrowed policy in every stage: Superset's web pods reach Dex's Service"
  }
}

run "the_node_scope_holds_each_nodes_pod_network_gateway" {
  command = plan

  override_data {
    target = data.kubernetes_nodes.all
    values = {
      nodes = [
        { spec = [{ pod_cidr = "10.42.1.0/24" }], status = [{ addresses = [{ type = "InternalIP", address = "172.18.0.2" }] }] },
        { spec = [{ pod_cidr = "" }], status = [{ addresses = [{ type = "InternalIP", address = "172.18.0.3" }] }] },
      ]
    }
  }

  assert {
    condition     = toset(local.node_cidrs) == toset(["172.18.0.2/32", "172.18.0.3/32", "10.42.1.0/32"])
    error_message = "F21's node scope holds each node's address and the first address of its pod range, and a node without a range adds none"
  }
}

run "the_default_issuer_serves_plain_http" {
  command = plan

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).public_origin == "http://olf.localhost"
    error_message = "the default issuer is none: routes, and the origin the portal reports, are plain HTTP"
  }

  # olf port-forwards a plain-HTTP route unless the contract says kind's port mapping reaches it (olf.infra.access).
  assert {
    condition     = output.provider_contracts.shared.access.local_only == true
    error_message = "the local access contract carries local_only"
  }
}

run "a_single_stage_deployment_renders_exactly_one_coordinator" {
  command = plan

  variables {
    stages = {
      dev = { enabled = true, analytics = true, governance = false }
    }
    bucket_names = {
      dev = { bronze = "olf-dev-bronze", silver = "olf-dev-silver", gold = "olf-dev-gold" }
    }
  }

  assert {
    condition     = keys(module.trino) == ["dev"]
    error_message = "Slim deploys one coordinator, in olf-dev"
  }
}

# The probe grant and its caller are wired together, from the namespace
# resources. probe_namespaces is built from the resources' own attributes (the
# reference the network policy and the Superset service users use too), so
# Terraform creates each Role after its namespace.
run "service_probes_are_wired_to_each_stage_namespace" {
  command = plan

  variables {
    access_tls = "local-ca"
  }

  assert {
    condition = jsondecode(module.platform_api[0].settings_json).stage_namespaces == {
      dev  = "olf-dev"
      prod = "olf-prod"
    }
    error_message = "the API's settings must name each enabled stage's namespace"
  }

  assert {
    condition = jsondecode(module.platform_api[0].settings_json).trino_urls == {
      dev  = "http://trino.olf-dev.svc.cluster.local:8080"
      prod = "http://trino.olf-prod.svc.cluster.local:8080"
    }
    error_message = "the probe needs each coordinator's base URL, not its statement URL"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).polaris_health_url == "http://polaris-mgmt.olf-system.svc:8182"
    error_message = "the probe reads Polaris's management port, not the catalog's REST port"
  }

  assert {
    condition     = length(terraform_data.platform_api_probe_grant) == 1
    error_message = "the F20 egress is static, so the root must check the probe grant accompanies the platform API"
  }
}

# ADR 0007: Slim is a strict no-op for quality publication. No CronJob, key,
# Secret or policy exists unless a stage has governance.
run "slim_renders_no_quality_reconciler" {
  command = plan

  assert {
    condition     = length(module.quality_reconciler.cron_job_names) == 0 && module.quality_reconciler.service_account_name == null
    error_message = "a deployment without governance must render no reconciler CronJob or ServiceAccount"
  }

  assert {
    condition     = length(module.seaweedfs[0].identities.quality_sync_secret_names) == 0
    error_message = "a deployment without governance must mint no quality sync key"
  }

  assert {
    condition     = !contains(keys(module.network_policy.workload_policy_names), "quality-reconciler")
    error_message = "a deployment without governance must render no reconciler NetworkPolicy"
  }
}

# Each governed stage gets its own pass, key and prefix, so the DEV reconciler
# holds nothing that reaches PROD evidence or PROD tables.
run "a_governed_stage_gets_a_reconciler_pinned_to_it" {
  command = plan

  variables {
    stages = {
      dev  = { enabled = true, analytics = true, governance = true }
      prod = { enabled = true, analytics = true, governance = false }
    }
  }

  assert {
    condition     = module.quality_reconciler.cron_job_names == { dev = "quality-reconciler-dev" }
    error_message = "only the governed stage has a reconciler"
  }

  assert {
    condition     = module.seaweedfs[0].identities.quality_sync_secret_names == tomap({ dev = "quality-reconciler-dev-s3-creds" })
    error_message = "the reconciler's key is the stage's own"
  }

  assert {
    condition     = contains(keys(module.network_policy.workload_policy_names), "quality-reconciler")
    error_message = "the reconciler's pods are isolated by a NetworkPolicy of their own"
  }
}

# ADR 0024: without metrics there is no Prometheus or kube-state-metrics, no
# endpoint in the contract and no flow row for either on either side.
run "a_profile_without_metrics_renders_no_prometheus" {
  command = plan

  assert {
    condition = length(module.metrics) == 0 && length(setintersection(
      toset(keys(module.network_policy.workload_policy_names)), toset(["prometheus", "kube-state-metrics"])
    )) == 0
    error_message = "metrics off must render no Prometheus or kube-state-metrics resource or policy"
  }

  assert {
    condition     = length([for f in local.policy_flows : f.id if contains(["F45", "F46", "F47", "F48", "F49", "F50", "F51"], f.id)]) == 0
    error_message = "metrics off must leave no metrics row, including the stage ingress (F48) and the API's egress (F45)"
  }

  assert {
    condition = (
      output.provider_contracts.shared.observability.metrics.supported
      && output.provider_contracts.shared.observability.metrics.query_api == null
      && output.provider_contracts.shared.observability.metrics.query_url == null
    )
    error_message = "the local provider supports metrics, but publishes no endpoint for a backend it did not deploy"
  }
}

run "a_profile_with_metrics_deploys_prometheus_and_publishes_it" {
  command = plan

  variables {
    observability = { metrics_enabled = true, metrics_retention_days = 14 }
  }

  assert {
    condition = length(module.metrics) == 1 && length(setintersection(
      toset(keys(module.network_policy.workload_policy_names)), toset(["prometheus", "kube-state-metrics"])
    )) == 2
    error_message = "metrics on deploys Prometheus and kube-state-metrics, each with a NetworkPolicy of its own"
  }

  assert {
    condition     = toset([for f in local.policy_flows : f.id if contains(["F45", "F46", "F47", "F48", "F49", "F50", "F51"], f.id)]) == toset(["F45", "F46", "F47", "F48", "F49", "F50", "F51"])
    error_message = "metrics on renders F45 to F51"
  }

  assert {
    condition     = module.metrics[0].kube_state_metrics_role_namespaces == sort(concat(["olf-system", "olf-log-collector"], [for name, namespace in kubernetes_namespace_v1.stage : namespace.metadata[0].name]))
    error_message = "kube-state-metrics holds a Role in olf-system, olf-log-collector and in each enabled stage namespace, and in no other"
  }

  assert {
    condition = (
      output.provider_contracts.shared.observability.metrics.query_api == "prometheus-http-v1"
      && output.provider_contracts.shared.observability.metrics.query_url == "http://prometheus.olf-system.svc:9090"
      && output.provider_contracts.shared.observability.metrics.retention_supported
    )
    error_message = "the contract names the Prometheus Service, and retention is enforced"
  }
}

# The API states the archive retention the contract reports as applied.
run "the_log_archive_retention_reaches_the_api" {
  command = plan

  variables {
    observability = { archive_retention_days = 14 }
  }

  assert {
    condition = (
      output.provider_contracts.shared.observability.logs.archive.retention_supported
      && jsondecode(module.platform_api[0].settings_json).log_archive_retention_days == 14
    )
    error_message = "the platform API must state the archive retention the local provider applies"
  }
}

# Notifications and the run quality answer link the alerts guide on main unless overridden.
run "the_runbook_defaults_to_the_alerts_guide_on_main" {
  command = plan

  variables {
    observability          = { alert_receivers = [{ name = "on-call", type = "webhook" }] }
    alert_receiver_secrets = { on-call = { secret_name = "alert-webhooks", key = "webhook-url" } }
  }

  assert {
    condition = (
      jsondecode(module.alerts.settings_json).links.runbook_base_url == "https://github.com/OpenLakeForge/openlakeforge/blob/main/docs/guides/operations/alerts.md"
      && jsondecode(module.platform_api[0].settings_json).runbook_base_url == jsondecode(module.alerts.settings_json).links.runbook_base_url
    )
    error_message = "the evaluator and the API must link the alerts guide on main"
  }
}

run "an_overridden_runbook_reaches_the_evaluator_and_the_api" {
  command = plan

  variables {
    observability          = { alert_receivers = [{ name = "on-call", type = "webhook" }] }
    alert_receiver_secrets = { on-call = { secret_name = "alert-webhooks", key = "webhook-url" } }
    runbook_base_url       = "https://docs.example.test/runbooks/alerts"
  }

  assert {
    condition = (
      jsondecode(module.alerts.settings_json).links.runbook_base_url == "https://docs.example.test/runbooks/alerts"
      && jsondecode(module.platform_api[0].settings_json).runbook_base_url == "https://docs.example.test/runbooks/alerts"
    )
    error_message = "an overridden runbook page must reach the evaluator and the API"
  }
}

run "a_runbook_override_with_a_fragment_is_refused" {
  command = plan

  variables {
    runbook_base_url = "https://docs.example.test/alerts.md#quality"
  }

  expect_failures = [var.runbook_base_url]
}

# ADR 0023, Retention: alert history is kept 30 days whatever the log archive's retention, and the evaluator's state
# (open incidents, outbox, policy cache) is never expired.
run "alert_history_expires_after_30_days_and_state_never" {
  command = plan

  variables {
    observability = { archive_retention_days = 90 }
  }

  assert {
    condition     = local.object_retention.days_by_prefix["alerts/history/"] == 30
    error_message = "alert history gets a 30-day TTL of its own"
  }

  assert {
    condition = (
      local.object_retention.days_by_prefix["activations/dev/logs/v2/"] == 90
      && local.object_retention.days_by_prefix["activations/prod/logs/v2/"] == 90
    )
    error_message = "the log archive keeps the profile's retention beside alert history's"
  }

  assert {
    condition = (
      contains(local.log_reader_prefixes, local.log_collector_routes.platform.key_prefix)
      && contains(local.log_reader_prefixes, "activations/dev/logs/v2/")
      && !contains(local.log_reader_prefixes, "platform/")
    )
    error_message = "the platform API's log key reads what the collector writes for the platform, and no wider prefix"
  }

  assert {
    condition = length([
      for prefix in keys(local.object_retention.days_by_prefix) : prefix
      if startswith("alerts/state/", prefix) || startswith(prefix, "alerts/state/")
    ]) == 0
    error_message = "no rule reaches alerts/state/: neither alerts/ itself, alerts/state/, nor a prefix under it"
  }
}

# A github-discussions receiver reaches the evaluator with the App Secret by reference and its destination.
run "a_github_discussions_receiver_reaches_the_evaluator" {
  command = plan

  variables {
    observability = { alert_receivers = [{ name = "team", type = "github-discussions" }] }
    alert_receiver_secrets = {
      team = {
        secret_name = "github-app"
        repository  = "my-org/olf-alerts"
        category    = "Alerts"
        api_url     = "https://api.github.com"
      }
    }
  }

  assert {
    condition = (
      jsondecode(module.alerts.settings_json).receivers[0].type == "github-discussions"
      && jsondecode(module.alerts.settings_json).receivers[0].repository == "my-org/olf-alerts"
      && jsondecode(module.alerts.settings_json).receivers[0].category == "Alerts"
      && jsondecode(module.alerts.settings_json).receivers[0].api_url == "https://api.github.com"
    )
    error_message = "the receiver's type and destination must reach the evaluator's settings"
  }
}

# The generic S3 adapter is conformed against SeaweedFS's own S3 port, so
# selecting it must relabel the contract and nothing else: same endpoint, same
# Secret references, and the STS role the catalog assumes.
run "the_generic_s3_adapter_keeps_the_seaweedfs_endpoint_and_secrets" {
  command = plan

  variables {
    storage_adapter = "s3_compatible"
  }

  assert {
    condition     = output.provider_contracts.stages.dev.storage.implementation == "storage.s3_compatible.generic"
    error_message = "storage_adapter = s3_compatible must emit the generic implementation"
  }

  assert {
    condition = (
      output.provider_contracts.stages.dev.storage.endpoint == local.storage_contract.endpoint
      && output.provider_contracts.stages.dev.storage.sts_role_arn == local.storage_contract.sts_role_arn
      && output.provider_contracts.stages.dev.storage.credentials_secret_name == "seaweedfs-dev-s3-creds"
    )
    error_message = "the generic adapter must name the in-cluster endpoint, the STS role and the stage's own Secret"
  }
}

# ADR 0019 D4, keyed mode: the generic adapter without STS is a store like Scaleway or OVHcloud. The contract
# names no STS (the mode is that absence), the stage's own Secret by reference, and carries no key value.
run "the_generic_s3_adapter_without_sts_runs_keyed_mode" {
  command = plan

  variables {
    storage_adapter = "s3_compatible"
    storage_sts     = false
  }

  assert {
    condition = (
      output.provider_contracts.stages.dev.storage.implementation == "storage.s3_compatible.generic"
      && !contains(keys(output.provider_contracts.stages.dev.storage), "sts_endpoint")
      && !contains(keys(output.provider_contracts.stages.dev.storage), "sts_role_arn")
      && !contains(keys(output.provider_contracts.stages.prod.storage), "sts_endpoint")
      && !contains(keys(local.storage_contract), "sts_endpoint")
      && !contains(keys(local.storage_contract), "sts_role_arn")
    )
    error_message = "keyed mode names no STS in any storage contract"
  }

  assert {
    condition = (
      output.provider_contracts.stages.dev.storage.endpoint == local.storage_contract.endpoint
      && output.provider_contracts.stages.dev.storage.credentials_secret_name == "seaweedfs-dev-s3-creds"
      && output.provider_contracts.stages.prod.storage.credentials_secret_name == "seaweedfs-prod-s3-creds"
    )
    error_message = "each keyed stage reads with its own Secret"
  }

  assert {
    condition = alltrue([
      for stage in values(output.provider_contracts.stages) : alltrue([
        for field in keys(stage.storage) :
        !can(regex("(?i)secret|password|token", field)) || contains(["credentials_secret_name", "access_key_id_key", "secret_access_key_key"], field)
      ])
    ])
    error_message = "a storage contract holds Secret references only, never a key value"
  }
}

run "storage_sts_defaults_to_the_stores_sts" {
  command = plan

  variables {
    storage_adapter = "s3_compatible"
  }

  assert {
    condition = (
      contains(keys(output.provider_contracts.stages.dev.storage), "sts_endpoint")
      && contains(keys(output.provider_contracts.stages.dev.storage), "sts_role_arn")
    )
    error_message = "without storage_sts = false the contract keeps the store's STS"
  }
}

run "the_seaweedfs_adapter_always_names_its_sts" {
  command = plan

  variables {
    storage_sts = false
  }

  expect_failures = [var.storage_sts]
}

# The customer's own store replaces SeaweedFS. No module resources remain, every consumer reads the endpoint
# through one Secret olf writes, and the contract names no STS and no in-cluster Service.
run "a_customer_store_deploys_no_seaweedfs_and_is_the_storage_contract" {
  command = plan

  variables {
    storage_adapter      = "s3_compatible"
    storage_sts          = false
    storage_endpoint     = "https://s3.customer.test:9000"
    storage_egress_cidrs = ["203.0.113.5/32"]
    s3_region            = "eu-1"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).object_store == "s3_compatible"
    error_message = "with a customer store the portal must not name SeaweedFS"
  }

  assert {
    condition     = length(module.seaweedfs) == 0
    error_message = "a customer store must deploy no SeaweedFS"
  }

  assert {
    condition = (
      output.provider_contracts.stages.dev.storage.implementation == "storage.s3_compatible.generic"
      && output.provider_contracts.stages.dev.storage.endpoint == "https://s3.customer.test:9000"
      && output.provider_contracts.stages.dev.storage.region == "eu-1"
      && output.provider_contracts.stages.dev.storage.ssl_mode == "required"
      && output.provider_contracts.stages.dev.storage.credentials_secret_name == "external-s3-creds"
      && local.storage_contract.credentials_secret_name == "external-s3-creds"
    )
    error_message = "the storage contract must carry the customer's endpoint, TLS and the one Secret"
  }

  assert {
    condition = alltrue([
      for stage in values(output.provider_contracts.stages) : alltrue([
        for field in ["sts_endpoint", "sts_role_arn", "s3_service_name", "s3_service_port"] : !contains(keys(stage.storage), field)
      ])
    ])
    error_message = "a customer store has no STS and no in-cluster S3 Service to name"
  }
}

# The flow table lets consumers reach SeaweedFS pods only, so a customer store needs its own egress rows.
run "a_customer_store_gets_egress_rows_to_its_addresses_and_port" {
  command = plan

  variables {
    storage_adapter      = "s3_compatible"
    storage_sts          = false
    storage_endpoint     = "http://s3.customer.test:9000"
    storage_egress_cidrs = ["203.0.113.5/32"]
  }

  assert {
    condition = (
      length([for f in local.policy_flows : f if f.to.scope == "object_store"]) > 0
      && alltrue([for f in local.policy_flows : f.ports == [9000] if f.to.scope == "object_store"])
      && length([for f in local.policy_flows : f if try(f.to.pods["app.kubernetes.io/name"], "") == "seaweedfs"]) == 0
      && length([for f in local.policy_flows : f if anytrue([for s in flatten([f.from]) : try(s.pods["app.kubernetes.io/name"], "") == "seaweedfs"])]) == 0
    )
    error_message = "consumers must reach the store's port, and no row may name SeaweedFS pods"
  }
}

run "without_a_customer_store_the_seaweedfs_flows_are_unchanged" {
  command = plan

  assert {
    condition     = length([for f in local.policy_flows : f if f.to.scope == "object_store"]) == 0 && length([for f in local.policy_flows : f if try(f.to.pods["app.kubernetes.io/name"], "") == "seaweedfs"]) > 0
    error_message = "the default mode keeps the SeaweedFS rows and renders none to an external store"
  }
}

run "a_plain_http_customer_store_is_not_marked_tls" {
  command = plan

  variables {
    storage_adapter      = "s3_compatible"
    storage_sts          = false
    storage_endpoint     = "http://s3.customer.test:9000"
    storage_egress_cidrs = ["203.0.113.5/32"]
  }

  assert {
    condition     = output.provider_contracts.stages.dev.storage.ssl_mode == "disabled"
    error_message = "ssl_mode follows the endpoint scheme"
  }
}

run "a_customer_store_needs_the_keyed_generic_adapter" {
  command = plan

  variables {
    storage_endpoint     = "http://s3.customer.test:9000"
    storage_egress_cidrs = ["203.0.113.5/32"]
  }

  expect_failures = [var.storage_endpoint]
}

# An egress rule without a destination matches every host, so an endpoint with no resolved address must not plan.
run "a_customer_store_without_addresses_is_refused" {
  command = plan

  variables {
    storage_adapter  = "s3_compatible"
    storage_sts      = false
    storage_endpoint = "http://s3.customer.test:9000"
  }

  expect_failures = [kubernetes_namespace_v1.shared]
}

run "the_default_storage_adapter_is_seaweedfs" {
  command = plan

  assert {
    condition     = output.provider_contracts.stages.dev.storage.implementation == "storage.s3_compatible.seaweedfs"
    error_message = "SeaweedFS stays the default local adapter"
  }
}

run "an_unknown_storage_adapter_is_refused" {
  command = plan

  variables {
    storage_adapter = "minio"
  }

  expect_failures = [var.storage_adapter]
}

# The local root reads the store module only through local.object_store, so a
# cloud store module that outputs the same interface slots in without touching a
# service. The module's outputs are overridden with sentinels: each reaches the
# stage contract by way of local.object_store, and the seam names every output.
run "services_read_the_object_store_through_one_seam" {
  command = plan

  override_module {
    target = module.seaweedfs[0]
    outputs = {
      contract = {
        endpoint                = "http://store.test"
        virtual_host_endpoint   = "http://store.test"
        region                  = "test-1"
        bucket_name             = "olf-dev-bronze"
        bucket_names            = ["olf-dev-bronze"]
        path_style_access       = true
        credentials_secret_name = "platform-creds"
        access_key_id_key       = "AK"
        secret_access_key_key   = "SK"
        s3_service_name         = "store"
        s3_service_namespace    = "olf-system"
        s3_service_port         = 8333
        filer_service_name      = "filer"
        filer_http_port         = 8888
        filer_endpoint          = "http://filer.test"
        master_service_name     = "master"
        master_http_port        = 9333
        master_endpoint         = "http://master.test"
        sts_role_arn            = "arn:test"
        sts_endpoint            = "http://store.test"
      }
      identities = {
        rows = []
        stage_credentials = {
          dev  = { credentials_secret_name = "dev-creds", access_key_id_key = "AK", secret_access_key_key = "SK" }
          prod = { credentials_secret_name = "prod-creds", access_key_id_key = "AK", secret_access_key_key = "SK" }
        }
        log_reader_secret_name         = "log-reader"
        quality_reader_secret_names    = {}
        quality_sync_secret_names      = {}
        audit_writer_secret_name       = "audit-writer"
        log_collector_secret_name      = "log-collector"
        files_secret_name              = "files"
        alert_state_reader_secret_name = "alert-state"
        alerts_secret_name             = "alerts"
      }
    }
  }

  assert {
    condition = toset(keys(local.object_store)) == toset([
      "contract", "stage_credentials", "log_reader_secret_name", "quality_reader_secret_names",
      "quality_sync_secret_names", "audit_writer_secret_name", "log_collector_secret_name",
      "files_secret_name", "alert_state_reader_secret_name", "alerts_secret_name",
    ])
    error_message = "local.object_store must carry every output of the store module, under its name"
  }

  assert {
    condition     = local.stage_storage_contracts.dev.credentials_secret_name == "dev-creds" && local.stage_storage_contracts.dev.endpoint == "http://store.test"
    error_message = "the stage contract must read its Secret and endpoint through local.object_store"
  }
}

# Provider onprem has no foundation: the context variable is the whole cluster, and no foundation state is read.
run "no_foundation_names_the_cluster_by_its_context" {
  command = plan

  variables {
    foundation_enabled = false
    provider_name      = "onprem"
    kube_context       = "k3d-olf-onprem"
  }

  assert {
    condition     = local.kube_context == "k3d-olf-onprem" && local.foundation_contract.cluster_type == "existing"
    error_message = "the cluster is the operator's, named by kube_context alone"
  }

  assert {
    condition     = output.provider_contracts.deployment.provider == "onprem"
    error_message = "the contract names the provider it was applied for"
  }

  # No prefetch or kind load on an onprem cluster: the images are pulled, and the contract says so.
  assert {
    condition     = local.platform_image_pull_policy == "IfNotPresent"
    error_message = "an onprem platform image must be pulled, not assumed on the node"
  }

  assert {
    condition     = output.provider_contracts.shared.artifact_registry.implementation == "artifacts.registry_pull"
    error_message = "the artifact registry contract must describe a registry pull without a foundation"
  }
}

# Without the CoreDNS rewrite the issuer's name is a node's address, which F4's row to Traefik's pod does not allow.
run "onprem_callers_of_the_issuer_reach_its_public_address" {
  command = plan

  variables {
    foundation_enabled = false
    provider_name      = "onprem"
    kube_context       = "k3d-olf-onprem"
    access_tls         = "local-ca"
  }

  assert {
    condition = one([for f in local.policy_flows : f if f.id == "F55"]) == {
      id    = "F55"
      from  = { scope = "shared", pods = { "app.kubernetes.io/name" = "openmetadata", "app.kubernetes.io/instance" = "openmetadata" } }
      to    = { scope = "any" }
      ports = [443]
      tag   = "T"
    }
    error_message = "OpenMetadata reaches the issuer's public address, and no other pod does"
  }
}

run "the_coredns_rewrite_needs_no_row_to_the_issuers_address" {
  command = plan

  assert {
    condition     = length([for f in local.policy_flows : f if f.id == "F55"]) == 0
    error_message = "on kind the issuer's name leads to Traefik's Service, which F4 covers"
  }
}

# Traefik holds hostPorts, so it must run on the node the names lead to.
run "onprem_traefik_runs_on_the_node_the_domain_points_at" {
  command = plan

  variables {
    foundation_enabled = false
    provider_name      = "onprem"
    kube_context       = "k3d-olf-onprem"
    access_tls         = "local-ca"
    access_addresses   = ["10.20.0.12", "10.20.0.13", "10.20.0.14"]
  }

  override_data {
    target = data.kubernetes_nodes.all
    values = { nodes = [
      { metadata = [{ labels = { "kubernetes.io/hostname" = "elsewhere" } }], spec = [{ pod_cidr = "", taints = [] }], status = [{ addresses = [{ type = "InternalIP", address = "10.20.0.11" }] }] },
      { metadata = [{ labels = { "kubernetes.io/hostname" = "control-plane" } }], spec = [{ pod_cidr = "", taints = [{ key = "node-role.kubernetes.io/control-plane", value = "", effect = "NoSchedule" }] }], status = [{ addresses = [{ type = "InternalIP", address = "10.20.0.12" }] }] },
      { metadata = [{ labels = { "kubernetes.io/hostname" = "matches" } }], spec = [{ pod_cidr = "", taints = [] }], status = [{ addresses = [{ type = "InternalIP", address = "10.20.0.13" }] }] },
      { metadata = [{ labels = { "kubernetes.io/hostname" = "cordoned" } }], spec = [{ pod_cidr = "", taints = [{ key = "node.kubernetes.io/unschedulable", value = "", effect = "NoSchedule" }] }], status = [{ addresses = [{ type = "InternalIP", address = "10.20.0.14" }] }] },
    ] }
  }

  assert {
    condition     = local.access_node_hostnames == tolist(["cordoned", "matches"])
    error_message = "only the nodes with an address of the domain, and no taint Traefik cannot pass, are chosen"
  }
}

# Pod Security Admission labels are onprem only: a cluster defaulting to restricted still admits OLF's namespaces,
# and kind renders none.
run "onprem_labels_its_namespaces_with_pod_security_levels" {
  command = plan

  variables {
    foundation_enabled = false
    provider_name      = "onprem"
    kube_context       = "k3d-olf-onprem"
  }

  assert {
    condition = (
      kubernetes_namespace_v1.shared.metadata[0].labels["pod-security.kubernetes.io/enforce"] == "privileged"
      && kubernetes_namespace_v1.shared.metadata[0].labels["pod-security.kubernetes.io/warn"] == "restricted"
      && kubernetes_namespace_v1.shared.metadata[0].labels["pod-security.kubernetes.io/audit"] == "restricted"
      && kubernetes_namespace_v1.shared.metadata[0].labels["openlakeforge.io/scope"] == "shared"
    )
    error_message = "with access enabled the shared namespace is privileged for Traefik's hostPorts and observed at restricted"
  }

  assert {
    condition = (
      kubernetes_namespace_v1.log_collector.metadata[0].name == "olf-log-collector"
      && kubernetes_namespace_v1.log_collector.metadata[0].labels["pod-security.kubernetes.io/enforce"] == "privileged"
      && kubernetes_namespace_v1.log_collector.metadata[0].labels["pod-security.kubernetes.io/warn"] == "restricted"
      && kubernetes_namespace_v1.log_collector.metadata[0].labels["pod-security.kubernetes.io/audit"] == "restricted"
      && kubernetes_namespace_v1.log_collector.metadata[0].labels["openlakeforge.io/scope"] == "log-collector"
      && module.log_collector.probe_url == "http://log-collector-probe.olf-log-collector.svc:2021"
    )
    error_message = "the log collector lives in the privileged olf-log-collector namespace"
  }

  assert {
    condition = alltrue([
      for ns in values(kubernetes_namespace_v1.stage) : (
        ns.metadata[0].labels["pod-security.kubernetes.io/enforce"] == "restricted"
        && ns.metadata[0].labels["pod-security.kubernetes.io/warn"] == "restricted"
        && ns.metadata[0].labels["pod-security.kubernetes.io/audit"] == "restricted"
        && ns.metadata[0].labels["openlakeforge.io/managed-by"] == "openlakeforge"
      )
    ])
    error_message = "stage namespaces enforce restricted"
  }
}

run "the_collectors_own_logs_reach_the_platform_archive" {
  command = plan

  assert {
    condition = (
      local.log_collector_routes["platform-collector"].namespace == "olf-log-collector"
      && local.log_collector_routes["platform-collector"].key_prefix == local.log_collector_routes.platform.key_prefix
      && length(distinct([for route in values(local.log_collector_routes) : route.key_prefix])) == length(local.log_collector_routes) - 1
    )
    error_message = "the collector's namespace is a route into the platform prefix, apart from the shared namespace's"
  }
}

run "onprem_without_access_enforces_restricted_on_the_shared_namespace" {
  command = plan

  variables {
    foundation_enabled = false
    provider_name      = "onprem"
    kube_context       = "k3d-olf-onprem"
    access_base_domain = null
    platform_api_image = null
    identity_issuer    = null
  }

  assert {
    condition     = kubernetes_namespace_v1.shared.metadata[0].labels["pod-security.kubernetes.io/enforce"] == "restricted"
    error_message = "without Traefik no hostPort is requested, so the shared namespace enforces restricted"
  }
}

run "local_renders_no_pod_security_labels" {
  command = plan

  assert {
    condition = alltrue(flatten([
      [for k in keys(kubernetes_namespace_v1.shared.metadata[0].labels) : !startswith(k, "pod-security.kubernetes.io/")],
      [for k in keys(kubernetes_namespace_v1.log_collector.metadata[0].labels) : !startswith(k, "pod-security.kubernetes.io/")],
      [for ns in values(kubernetes_namespace_v1.stage) : [for k in keys(ns.metadata[0].labels) : !startswith(k, "pod-security.kubernetes.io/")]],
    ]))
    error_message = "kind namespaces keep exactly their ownership labels"
  }
}

run "trino_installs_no_agent_sandbox" {
  command = plan

  assert {
    condition     = length(module.agent_sandbox) == 0
    error_message = "agent-sandbox exists only with spec.query.engine duckdb"
  }
}

run "duckdb_installs_agent_sandbox_from_the_manifest_olf_downloaded" {
  command = plan

  variables {
    query_engine                = "duckdb"
    duckdb_query_image          = "duckdb-query:test"
    query_gateway_image         = "query-gateway:test"
    agent_sandbox_manifest_path = "../../modules/query/agent-sandbox/tests/agent-sandbox-fixture.yaml"
  }

  assert {
    condition     = length(module.agent_sandbox) == 1
    error_message = "spec.query.engine duckdb installs agent-sandbox"
  }
}

run "duckdb_without_a_manifest_is_refused" {
  command = plan

  variables {
    query_engine        = "duckdb"
    duckdb_query_image  = "duckdb-query:test"
    query_gateway_image = "query-gateway:test"
  }

  expect_failures = [var.agent_sandbox_manifest_path]
}

run "trino_creates_no_query_namespace" {
  command = plan

  assert {
    condition     = length(module.duckdb_stage) == 0
    error_message = "a query namespace exists only with spec.query.engine duckdb"
  }
}

run "duckdb_gives_each_enabled_stage_a_query_namespace" {
  command = plan

  variables {
    query_engine                = "duckdb"
    duckdb_query_image          = "duckdb-query:test"
    query_gateway_image         = "query-gateway:test"
    agent_sandbox_manifest_path = "../../modules/query/agent-sandbox/tests/agent-sandbox-fixture.yaml"
  }

  assert {
    condition = (
      toset(keys(module.duckdb_stage)) == toset(keys(kubernetes_namespace_v1.stage))
      && alltrue([for stage, query in module.duckdb_stage : query.namespace == "olf-${stage}-query"])
    )
    error_message = "each enabled stage gets olf-<stage>-query"
  }
}

run "duckdb_points_the_platform_api_at_each_stage_gateway_and_its_key" {
  command = plan

  variables {
    query_engine                = "duckdb"
    duckdb_query_image          = "duckdb-query:test"
    query_gateway_image         = "query-gateway:test"
    agent_sandbox_manifest_path = "../../modules/query/agent-sandbox/tests/agent-sandbox-fixture.yaml"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).query_engine == "duckdb"
      && alltrue([
        for stage, gateway in jsondecode(module.platform_api[0].settings_json).query_gateways :
        startswith(gateway.url, "http://") && strcontains(gateway.url, "olf-${stage}-query") && endswith(gateway.catalog_url, ":8181/api/catalog") && gateway.catalog == "lakehouse_${stage}"
      ])
      && toset(keys(jsondecode(module.platform_api[0].settings_json).query_gateways)) == toset(keys(module.duckdb_stage))
    )
    error_message = "a duckdb profile renders each stage's gateway URL, Polaris REST base and catalog into the platform API"
  }
}

run "duckdb_leaves_a_deployed_trino_off_the_portal" {
  command = plan

  variables {
    access_tls                  = "local-ca"
    query_engine                = "duckdb"
    duckdb_query_image          = "duckdb-query:test"
    query_gateway_image         = "query-gateway:test"
    agent_sandbox_manifest_path = "../../modules/query/agent-sandbox/tests/agent-sandbox-fixture.yaml"
  }

  assert {
    condition     = contains(keys(output.route_groups), "stage/dev/query") && contains(keys(local.access_routes), "stage/dev/query")
    error_message = "a deployed Trino keeps its route"
  }

  assert {
    condition     = !contains(keys(local.portal_links), "stage/dev/query") && !contains(keys(local.portal_links), "stage/prod/query")
    error_message = "a duckdb stack lists no Trino on the Services page"
  }
}

run "trino_renders_no_gateway" {
  command = plan

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).query_engine == "trino" && jsondecode(module.platform_api[0].settings_json).query_gateways == {}
    error_message = "the default engine renders no gateways"
  }

  assert {
    condition     = contains(keys(local.portal_links), "stage/dev/query")
    error_message = "the default engine lists Trino on the Services page"
  }
}

# olf sends trino_enabled = false for a Slim stack whose engines need no Trino.
run "no_trino_deploys_no_coordinator_route_or_endpoint" {
  command = plan

  variables {
    access_tls    = "local-ca"
    trino_enabled = false
  }

  assert {
    condition     = length(module.trino) == 0
    error_message = "trino_enabled = false deploys no coordinator"
  }

  assert {
    condition     = alltrue([for stage in local.provider_contracts.stages : stage.query.coordinator == "none"])
    error_message = "the contract tells the Polaris bootstrap that no stage has a coordinator"
  }

  assert {
    condition     = [for ref in keys(output.route_groups) : ref if endswith(ref, "/query") || endswith(ref, "/query_api")] == []
    error_message = "no Trino, no stage/<name>/query route and no /v1 path"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).query_endpoints == {}
    error_message = "the platform API is given no Trino endpoint"
  }
}

# The Dagster run queue limit: the query size where Trino is deployed, the jobs size where it is not.
run "the_query_size_sets_the_run_limit_where_trino_is_deployed" {
  command = plan

  variables {
    access_tls = "local-ca"
    query_sizing = {
      for stage in ["dev", "prod"] : stage => {
        size                    = "medium"
        workers                 = 0
        max_concurrent_runs     = 4
        schedule_on_coordinator = true
        max_memory              = "8GB"
        max_memory_per_node     = "4GB"
        max_stage_count         = 300
        coordinator             = { heap = "8G", cpu_request = "2", memory_request = "10Gi", memory_limit = "12Gi" }
      }
    }
    job_sizing = {
      size                = "large"
      max_concurrent_runs = 6
      max_run_seconds     = 86400
      run_pod             = { cpu_request = "1", memory_request = "2Gi", memory_limit = "8Gi" }
      floe_job            = { cpu_request = "4", memory_request_mb = 16384, memory_limit_mb = 24576, timeout_seconds = 64800 }
    }
  }

  assert {
    condition     = alltrue([for stage in module.dagster : stage.max_concurrent_runs == 4])
    error_message = "with Trino the query size sets the run limit"
  }
}

run "the_jobs_size_sets_the_run_limit_without_trino" {
  command = plan

  variables {
    access_tls    = "local-ca"
    trino_enabled = false
    query_sizing = {
      for stage in ["dev", "prod"] : stage => {
        size                    = "medium"
        workers                 = 0
        max_concurrent_runs     = 4
        schedule_on_coordinator = true
        max_memory              = "8GB"
        max_memory_per_node     = "4GB"
        max_stage_count         = 300
        coordinator             = { heap = "8G", cpu_request = "2", memory_request = "10Gi", memory_limit = "12Gi" }
      }
    }
    job_sizing = {
      size                = "large"
      max_concurrent_runs = 6
      max_run_seconds     = 86400
      run_pod             = { cpu_request = "1", memory_request = "2Gi", memory_limit = "8Gi" }
      floe_job            = { cpu_request = "4", memory_request_mb = 16384, memory_limit_mb = 24576, timeout_seconds = 64800 }
    }
  }

  assert {
    condition     = alltrue([for stage in module.dagster : stage.max_concurrent_runs == 6])
    error_message = "without Trino the jobs size sets the run limit"
  }
}
