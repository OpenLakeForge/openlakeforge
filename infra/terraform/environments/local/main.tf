terraform {
  required_version = ">= 1.11.0"

  required_providers {
    helm = {
      source  = "hashicorp/helm"
      version = "~> 3.1"
    }
    kubernetes = {
      source  = "hashicorp/kubernetes"
      version = "~> 2.36"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.7"
    }
  }
}

provider "kubernetes" {
  config_path    = local.kubeconfig_path
  config_context = local.kubernetes_platform_contract.kube_context
}

provider "helm" {
  repository_cache       = local.helm_repository_cache_path
  repository_config_path = local.helm_repository_config_path

  kubernetes = {
    config_path    = local.kubeconfig_path
    config_context = local.kubernetes_platform_contract.kube_context
  }
}

locals {
  kubeconfig_path = var.kubeconfig_path != null ? abspath(pathexpand(var.kubeconfig_path)) : abspath("${path.root}/../../../../.tmp/kubeconfigs/local.yaml")
  helm_repository_cache_path = (
    var.helm_repository_cache_path != null
    ? abspath(pathexpand(var.helm_repository_cache_path))
    : abspath("${path.root}/../../../../.tmp/helm/local/repository-cache")
  )
  helm_repository_config_path = (
    var.helm_repository_config_path != null
    ? abspath(pathexpand(var.helm_repository_config_path))
    : abspath("${path.root}/../../../../.tmp/helm/local/repositories.yaml")
  )
  # OpenMetadata's Service; the platform API's settings name it without waiting for the release.
  openmetadata_service  = { name = "openmetadata", port = 8585 }
  artifact_base_uri     = "s3://${var.ops_bucket_name}"
  log_base_uri          = "${local.artifact_base_uri}/logs"
  run_artifact_base_uri = "${local.artifact_base_uri}/run-artifacts"
  # Each stage's Dagster and log archiver write under their own prefix of the
  # ops bucket; the platform API's read-only key is scoped to the same prefixes.
  stage_log_prefixes = { for name in keys(local.enabled_stages) : name => "activations/${name}/logs" }
  # With an issuer the API validates every token; without one (local *.localhost only) it serves every caller as
  # the anonymous principal (ADR 0021, decision 8). Either way it is a path on the portal's host.
  platform_api_enabled = local.access_enabled && var.platform_api_image != null
  # The API's query routes: each person's own with Dex, the anonymous principal's without an issuer.
  api_query_enabled = local.query_api_enabled || !local.identity_enabled
  # ADR 0022: the collector writes archive format v2 beside the CronJob's v1,
  # one route per stage namespace plus the platform namespace.
  log_collector_routes = merge(
    { for name, prefix in local.stage_log_prefixes : name => { namespace = local.stage_namespaces[name], key_prefix = "${prefix}/v2/" } },
    { platform = { namespace = var.shared_namespace, key_prefix = "platform/logs/v2/" } },
    # The collector's own container logs go to the platform archive too, under their own namespace= partition.
    { platform-collector = { namespace = local.log_collector_namespace, key_prefix = "platform/logs/v2/" } },
  )
  # The platform API's read-only log key: v1 (the polling archiver) and v2 (the collector) of each stage, and the
  # platform archive, which only the collector writes. Which person may read which is the API's to decide.
  log_reader_prefixes = concat(
    flatten([for prefix in values(local.stage_log_prefixes) : ["${prefix}/k8s/", "${prefix}/v2/"]]),
    [local.log_collector_routes.platform.key_prefix],
  )
  # Each stage's Superset Service; the platform API's settings name it without waiting for the release.
  superset_service = { name = "superset", port = 8088 }
  # ADR 0024: Prometheus exists only when the resolved profile enables metrics, so Slim renders none of it.
  metrics_enabled = var.observability.metrics_enabled
  # Each stage's Trino coordinator, named without waiting for the release: a failing Trino must not hold back
  # the backend that would show it.
  trino_service       = { name = "trino", port = 8080 }
  metrics_size        = yamldecode(file("${path.root}/../../../../release/storage-sizes.yaml")).sizes[var.storage_size].metrics
  bootstrap_job_image = yamldecode(file("${path.root}/../../../../release/component-catalog.yaml")).components.images.k8s_bootstrap
  # Shared by the audit identity's grant and the API's settings, which must agree.
  platform_api_audit_prefix = "audit/platform-api/"
  # ADR 0023: the evaluator exists only with a receiver to notify, so Slim gains no resident component by default.
  alerts_enabled = length(var.observability.alert_receivers) > 0
  # Shared by the alerts identity's grant and the evaluator's state_base_uri, which must agree.
  alerts_prefix = "alerts/"
  # The profile's archive retention (spec.observability.logs.archive.retention_days) on every v2 prefix the collector
  # writes, and ADR 0023's 30 days on alert history. v1 (`k8s/`) is not given one: nothing writes it on this provider
  # any more, and a rule never shortens existing objects. `alerts/state/` is never expired: it holds the open incidents
  # and the outbox.
  object_retention = {
    bucket = var.ops_bucket_name
    days_by_prefix = merge(
      { for prefix in distinct([for route in values(local.log_collector_routes) : route.key_prefix]) : prefix => var.observability.archive_retention_days },
      { "${local.alerts_prefix}history/" = 30 },
    )
  }
  # The guide on main, not at the release tag (#1344): main keeps the last release's version until the next one is
  # prepared, so the tag is older than every build after it and 404s on a page added since. Only the latest
  # pre-release is maintained, and the anchors are the AlertKind values, which do not change.
  runbook_base_url = coalesce(var.runbook_base_url, "https://github.com/OpenLakeForge/openlakeforge/blob/main/docs/guides/operations/alerts.md")
  # ADR 0007: a quality reconciler per governed stage and only then, so Slim renders no CronJob, Secret or key. The
  # platform phase cannot know the descriptors' schema FQNs (ADR 0002), so none is passed: Polaris's physical schema
  # is `<domain>_silver`, which the publisher derives under the stage's own database root.
  quality_reconciler_secrets = { for name in keys(local.governed_stages) : name => "quality-reconciler-${name}-s3-creds" }
  # Reached in-cluster over F32 and F38 (ADR 0017), around the perimeter.
  dagster_graphql_urls = {
    for name in keys(local.enabled_stages) :
    name => "http://${local.orchestration_contract.service_name}.${local.stage_namespaces[name]}:${local.orchestration_contract.http_port}/graphql"
  }
  # Shared by the files identity's grant and the API's settings, which must agree.
  platform_api_file_buckets = {
    for name, binding in local.stage_storage : name => [binding.bronze_bucket_name, binding.silver_bucket_name, binding.gold_bucket_name]
  }
  # Catalog namespaces themselves are not declared here. `olf infra catalog
  # sync-namespaces` reconciles them from the lakehouse inventory during
  # artifacts-deploy (ADR 0002); this root only records which naming model
  # those namespaces follow.
  catalog_namespace_model = "medallion-owner"

  # The resolved topology drives every namespace, service instance, and
  # capability gate below. Nothing here re-reads the Deployment Profile.
  enabled_stages   = { for name, stage in var.stages : name => stage if stage.enabled }
  analytics_stages = { for name, stage in local.enabled_stages : name => stage if stage.analytics }
  # Stages with a coordinator: none when olf deploys no Trino (a Slim stack whose engines need none, #890).
  trino_stages    = var.trino_enabled ? local.enabled_stages : {}
  governed_stages = { for name, stage in local.enabled_stages : name => stage if stage.governance }
  # Shared services are provisioned once for the whole deployment, so
  # governance follows any enabled stage asking for it.
  governance_enabled = length([for stage in values(local.enabled_stages) : true if stage.governance]) > 0

  stage_namespaces = { for name in keys(local.enabled_stages) : name => "olf-${name}" }

  # The provider contract still exports the v2 single-stage shape, so one
  # stage has to be the one a runtime consumer resolves. DEV is that stage
  # wherever it is enabled -- every promotion sources from it (ADR 0011).
  # #114 replaces this with the v3 stage index.
  selected_stage           = contains(keys(local.enabled_stages), "dev") ? "dev" : sort(keys(local.enabled_stages))[0]
  selected_stage_namespace = local.stage_namespaces[local.selected_stage]

  # The canonical governance stage: the one whose catalog OpenMetadata's single
  # Iceberg connection crawls and whose pipeline service receives OpenLineage
  # pipelines. The selected stage need not have enabled governance, so prefer
  # it when it qualifies, else the first stage that does.
  governance_dagster_stage = contains(keys(local.governed_stages), local.selected_stage) ? local.selected_stage : try(sort(keys(local.governed_stages))[0], local.selected_stage)
  stage_service_accounts   = { for name in keys(local.enabled_stages) : name => "olf-${name}-runtime" }
  stage_storage = {
    for name in keys(local.enabled_stages) : name => {
      bronze_bucket_name      = var.bucket_names[name].bronze,
      silver_bucket_name      = var.bucket_names[name].silver,
      gold_bucket_name        = var.bucket_names[name].gold,
      credentials_secret_name = "seaweedfs-${name}-s3-creds"
    }
  }
  # Pod Security Admission, onprem only: namespace labels take precedence over a stricter cluster default. The node log
  # collector mounts hostPath and runs as root, so it has a namespace of its own and that one is privileged; the shared
  # namespace and the stages enforce restricted (#1727), except the shared one with access enabled: Traefik takes
  # hostPorts 80 and 443 there (helm/values/local/traefik.yaml), which baseline and restricted both refuse. Warn and
  # audit stay at restricted so anything that regresses is visible in the shared namespace even when it is privileged.
  log_collector_namespace = "olf-log-collector"
  pod_security_observe    = { "pod-security.kubernetes.io/warn" = "restricted", "pod-security.kubernetes.io/audit" = "restricted" }
  shared_pod_security     = var.provider_name == "onprem" ? merge(local.pod_security_observe, { "pod-security.kubernetes.io/enforce" = local.access_enabled ? "privileged" : "restricted" }) : {}
  stage_pod_security      = var.provider_name == "onprem" ? merge(local.pod_security_observe, { "pod-security.kubernetes.io/enforce" = "restricted" }) : {}
  collector_pod_security  = var.provider_name == "onprem" ? merge(local.pod_security_observe, { "pod-security.kubernetes.io/enforce" = "privileged" }) : {}
  # ADR 0001 D6: the controller and its CRDs exist only where a stage answers SQL with DuckDB.
  agent_sandbox_enabled = var.query_engine == "duckdb"
  # Per enabled stage, so the namespace of a stage that is off does not exist (ADR 0026 D4).
  query_namespaces = local.agent_sandbox_enabled ? { for name in keys(local.enabled_stages) : name => "olf-${name}-query" } : {}

  stage_labels = { for name in keys(local.enabled_stages) : name => {
    "openlakeforge.io/stage"      = name
    "openlakeforge.io/managed-by" = "openlakeforge"
    "openlakeforge.io/profile"    = var.profile_name
  } }

  # One isolated metadata database per stage-scoped service instance, plus the
  # shared OpenMetadata one. Two Dagster instances sharing a database would
  # corrupt each other's run state; #134 completes the rest of that isolation.
  stage_databases = merge(
    {
      for name in keys(local.enabled_stages) : "dagster_${name}" => {
        key                     = "dagster_${name}"
        db_name                 = "dagster_${name}"
        db_user                 = "dagster_${name}"
        credentials_secret_name = "postgresql-dagster-${name}-creds"
        namespaces              = [local.stage_namespaces[name]]
      }
    },
    {
      for name in keys(local.analytics_stages) : "superset_${name}" => {
        key                     = "superset_${name}"
        db_name                 = "superset_${name}"
        db_user                 = "superset_${name}"
        credentials_secret_name = "postgresql-superset-${name}-creds"
        namespaces              = [local.stage_namespaces[name]]
      }
    },
    local.governance_enabled ? {
      openmetadata = {
        key                     = "openmetadata"
        db_name                 = "openmetadata_db"
        db_user                 = "openmetadata_user"
        credentials_secret_name = "postgresql-openmetadata-creds"
        namespaces              = [var.shared_namespace]
      }
    } : {},
    local.identity_dex ? {
      dex = {
        key                     = "dex"
        db_name                 = "dex"
        db_user                 = "dex"
        credentials_secret_name = "postgresql-dex-creds"
        namespaces              = [var.shared_namespace]
      }
    } : {},
  )
}

resource "kubernetes_namespace_v1" "shared" {
  lifecycle {
    # Not a variable validation: destroy passes the endpoint without addresses, and a precondition is not checked
    # for an instance being destroyed.
    precondition {
      condition     = var.storage_endpoint == null || length(var.storage_egress_cidrs) > 0
      error_message = "storage_endpoint needs storage_egress_cidrs: without an address no consumer can reach the store, and olf resolves them at deploy."
    }
  }

  metadata {
    name = var.shared_namespace
    labels = merge(local.shared_pod_security, {
      "openlakeforge.io/managed-by" = "openlakeforge"
      "openlakeforge.io/profile"    = var.profile_name
      "openlakeforge.io/scope"      = "shared"
    })
  }
}

# The node log collector's own namespace (ADR 0022): hostPath and root cannot pass baseline, so it does not share the
# platform's. The scope label is what the network policy rows select it by.
resource "kubernetes_namespace_v1" "log_collector" {
  metadata {
    name = local.log_collector_namespace
    labels = merge(local.collector_pod_security, {
      "openlakeforge.io/managed-by" = "openlakeforge"
      "openlakeforge.io/profile"    = var.profile_name
      "openlakeforge.io/scope"      = "log-collector"
    })
  }
}

resource "kubernetes_namespace_v1" "stage" {
  for_each = local.stage_namespaces

  metadata {
    name   = each.value
    labels = merge(local.stage_pod_security, local.stage_labels[each.key])
  }
}

# The identity a stage's workloads run as. #114 binds storage and catalog
# permissions to it; here it exists so every stage-scoped pod already has a
# distinct, stage-labelled principal to attach them to.
resource "kubernetes_service_account_v1" "stage_runtime" {
  for_each = local.stage_service_accounts

  metadata {
    name      = each.value
    namespace = kubernetes_namespace_v1.stage[each.key].metadata[0].name
    labels    = local.stage_labels[each.key]
  }
}

module "postgresql" {
  source = "../../modules/storage/postgresql"

  namespace          = kubernetes_namespace_v1.shared.metadata[0].name
  databases          = values(local.stage_databases)
  storage_class_name = var.storage_class_name

  depends_on = [
    kubernetes_namespace_v1.stage,
  ]
}

module "seaweedfs" {
  source = "../../modules/storage/seaweedfs"
  # The customer's own store replaces it (#1697): its buckets, Services and retention are the customer's.
  count = local.external_store ? 0 : 1

  namespace          = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file   = "${path.root}/../../../helm/values/local/seaweedfs.yaml"
  storage_size       = var.storage_size
  storage_sizes_file = "${path.root}/../../../../release/storage-sizes.yaml"
  storage_class_name = var.storage_class_name
  chart_package_path = var.seaweedfs_chart_package_path
  # Only on-prem enforces restricted, and it has no pre-0.8 data.
  pod_security_restricted = var.provider_name == "onprem"
  bucket_names = concat(flatten([
    for binding in values(local.stage_storage) : [
      binding.bronze_bucket_name,
      binding.silver_bucket_name,
      binding.gold_bucket_name,
    ]
  ]), [var.ops_bucket_name])
  region = var.s3_region
  # Platform credentials stay in olf-system; stage workloads mount only the
  # stage-owned identities supplied through stage_credentials below.
  workload_namespaces = []
  stage_credentials = {
    for name, binding in local.stage_storage : name => {
      namespace               = local.stage_namespaces[name]
      credentials_secret_name = binding.credentials_secret_name
      bronze_bucket_name      = binding.bronze_bucket_name
      silver_bucket_name      = binding.silver_bucket_name
      gold_bucket_name        = binding.gold_bucket_name
      ops_bucket_name         = var.ops_bucket_name
    }
  }
  object_retention = local.object_retention
  log_reader_credentials = local.platform_api_enabled ? {
    namespace               = kubernetes_namespace_v1.shared.metadata[0].name
    credentials_secret_name = "platform-api-log-reader-s3-creds"
    ops_bucket_name         = var.ops_bucket_name
    prefixes                = local.log_reader_prefixes
  } : null
  # One read-only key per stage for its quality manifests (#1186).
  quality_reader_credentials = local.platform_api_enabled ? {
    for name in keys(local.enabled_stages) : name => {
      namespace               = kubernetes_namespace_v1.shared.metadata[0].name
      credentials_secret_name = "platform-api-quality-reader-${name}-s3-creds"
      ops_bucket_name         = var.ops_bucket_name
    }
  } : {}
  # One key per governed stage for its quality reconciler (ADR 0007): its own manifests and its own `quality-sync/`.
  quality_sync_credentials = {
    for name, secret in local.quality_reconciler_secrets : name => {
      namespace               = kubernetes_namespace_v1.shared.metadata[0].name
      credentials_secret_name = secret
      ops_bucket_name         = var.ops_bucket_name
    }
  }
  audit_writer_credentials = local.platform_api_enabled ? {
    namespace               = kubernetes_namespace_v1.shared.metadata[0].name
    credentials_secret_name = "platform-api-audit-writer-s3-creds"
    ops_bucket_name         = var.ops_bucket_name
    prefix                  = local.platform_api_audit_prefix
  } : null
  log_collector_credentials = {
    namespace               = kubernetes_namespace_v1.log_collector.metadata[0].name
    credentials_secret_name = "log-collector-s3-creds"
    ops_bucket_name         = var.ops_bucket_name
    prefixes                = distinct([for route in values(local.log_collector_routes) : route.key_prefix])
  }
  files_credentials = local.platform_api_enabled ? {
    namespace               = kubernetes_namespace_v1.shared.metadata[0].name
    credentials_secret_name = "platform-api-files-s3-creds"
    bucket_names            = concat(flatten(values(local.platform_api_file_buckets)), [var.ops_bucket_name])
  } : null
  alerts_credentials = local.alerts_enabled ? {
    namespace               = kubernetes_namespace_v1.shared.metadata[0].name
    credentials_secret_name = "alert-evaluator-s3-creds"
    ops_bucket_name         = var.ops_bucket_name
    prefix                  = local.alerts_prefix
    quality_prefixes        = [for name in sort(keys(local.enabled_stages)) : "activations/${name}/run-artifacts/quality/"]
    policy_stages           = sort(keys(local.enabled_stages))
  } : null
  # The platform API's read-only view of the evaluator's state (#1258), only where both run.
  alert_state_reader_credentials = local.platform_api_enabled && local.alerts_enabled ? {
    namespace               = kubernetes_namespace_v1.shared.metadata[0].name
    credentials_secret_name = "platform-api-alert-state-s3-creds"
    ops_bucket_name         = var.ops_bucket_name
    prefix                  = "${local.alerts_prefix}state/"
  } : null

  depends_on = [
    kubernetes_namespace_v1.stage,
  ]
}

# ADR 0022: continuous pod log collection, in Slim and Full alike. On local, `olf`
# activation does not render the polling log-archive CronJob, since this collector
# already archives every pod's output.
module "log_collector" {
  source = "../../modules/observability/log-collector"

  namespace               = kubernetes_namespace_v1.log_collector.metadata[0].name
  routes                  = local.log_collector_routes
  bucket                  = var.ops_bucket_name
  s3_endpoint_url         = local.object_store.contract.endpoint
  s3_region               = local.object_store.contract.region
  credentials_secret_name = local.object_store.log_collector_secret_name
  # The spool probe runs the platform API image, which olf loads into kind on every node.
  probe_image             = var.platform_api_image
  probe_image_pull_policy = local.platform_image_pull_policy

  # The routes name namespaces by string, so the per-namespace Roles wait for them here.
  depends_on = [kubernetes_namespace_v1.shared, kubernetes_namespace_v1.stage]
}

# ADR 0023: the alert evaluator, only with a receiver to notify. It runs the
# platform API image, which olf builds for it even without spec.identity.
module "alerts" {
  source = "../../modules/observability/alerts"

  namespace               = kubernetes_namespace_v1.shared.metadata[0].name
  image                   = var.platform_api_image
  image_pull_policy       = local.platform_image_pull_policy
  stages                  = sort(keys(local.enabled_stages))
  dagster_graphql_urls    = local.dagster_graphql_urls
  state_base_uri          = "${local.artifact_base_uri}/${local.alerts_prefix}"
  quality_manifests       = { for name in keys(local.enabled_stages) : name => "${local.artifact_base_uri}/activations/${name}/" }
  s3_endpoint_url         = local.object_store.contract.endpoint
  s3_region               = local.object_store.contract.region
  credentials_secret_name = local.object_store.alerts_secret_name
  # A receiver names the stages it covers; olf resolves an omitted list to every enabled stage.
  receivers = local.alerts_enabled ? [
    for receiver in var.observability.alert_receivers : {
      name        = receiver.name
      type        = receiver.type
      secret_name = var.alert_receiver_secrets[receiver.name].secret_name
      secret_key  = var.alert_receiver_secrets[receiver.name].key
      stages      = receiver.stages
      platform    = var.alert_receiver_secrets[receiver.name].platform
      repository  = var.alert_receiver_secrets[receiver.name].repository
      category    = var.alert_receiver_secrets[receiver.name].category
      api_url     = var.alert_receiver_secrets[receiver.name].api_url
    }
  ] : []
  ca_configmap_name     = local.route_tls ? module.in_cluster_resolution[0].ca_configmap_name : null
  dagster_scheme        = local.route_scheme
  dagster_host_template = local.access_enabled ? "dagster-{stage}.${local.base_domain}" : null
  portal_url            = local.portal_enabled ? "${local.route_scheme}://${local.base_domain}" : null
  # Flow F44. Built from the module's defaults, never from module.platform_api, so the evaluator does not order after
  # the API and the API's service caller below needs only this module's ServiceAccount name.
  platform_api_url = local.platform_api_enabled && local.alerts_enabled ? "http://platform-api.${kubernetes_namespace_v1.shared.metadata[0].name}:8080" : null
  runbook_base_url = local.runbook_base_url
}

# ADR 0007: publishes each governed stage's quality results to OpenMetadata. It runs the platform API image, which
# olf builds whenever a stage has governance, and exists only for a governed stage.
module "quality_reconciler" {
  source = "../../modules/governance/quality-reconciler"

  namespace         = kubernetes_namespace_v1.shared.metadata[0].name
  image             = var.platform_api_image
  image_pull_policy = local.platform_image_pull_policy
  stages = {
    for name, secret in local.quality_reconciler_secrets : name => {
      artifact_base_uri       = "${local.artifact_base_uri}/activations/${name}/"
      database_fqn            = local.stage_catalog_contracts[name].catalog_database_fqn
      credentials_secret_name = local.object_store.quality_sync_secret_names[name]
    }
  }
  openmetadata_url = "http://${local.openmetadata_service.name}.${kubernetes_namespace_v1.shared.metadata[0].name}:${local.openmetadata_service.port}"
  s3_endpoint_url  = local.object_store.contract.endpoint
  s3_region        = local.object_store.contract.region
}

# ADR 0024: the metrics reference, in olf-system. Its targets are static except
# the nodes, so its one cluster grant is node discovery and nodes/metrics;
# kube-state-metrics' grants are Roles in the namespaces below.
module "metrics" {
  source = "../../modules/observability/metrics"
  count  = local.metrics_enabled ? 1 : 0

  namespace          = kubernetes_namespace_v1.shared.metadata[0].name
  retention_days     = var.observability.metrics_retention_days
  volume_size        = local.metrics_size.volume
  storage_class_name = var.storage_class_name
  retention_size     = local.metrics_size.retention_size
  # From the namespace resources, so kube-state-metrics' Roles are created after their namespaces.
  stage_namespaces    = { for name, namespace in kubernetes_namespace_v1.stage : name => namespace.metadata[0].name }
  platform_namespaces = [kubernetes_namespace_v1.log_collector.metadata[0].name]
  trino_targets       = { for name, namespace in local.stage_namespaces : name => "${local.trino_service.name}.${namespace}.svc:${local.trino_service.port}" if var.trino_enabled }
  # The SeaweedFS chart (4.54.0) starts every process with -metricsPort=9327 and names that port on its Services.
  object_store_targets = {
    for service in ["master", "volume", "filer", "s3"] : service => "seaweedfs-${service}.${kubernetes_namespace_v1.shared.metadata[0].name}.svc:9327" if !local.external_store
  }
  bucket_stages = merge(
    { for name, binding in local.stage_storage : binding.bronze_bucket_name => name },
    { for name, binding in local.stage_storage : binding.silver_bucket_name => name },
    { for name, binding in local.stage_storage : binding.gold_bucket_name => name },
    { (var.ops_bucket_name) = "platform" },
  )
  # olf has kind's kubelets serve CA-signed certificates; on-prem is not verified yet (ADR 0024, D12).
  kubelet_insecure_skip_verify = var.provider_name == "onprem"
}

module "cert_manager" {
  source = "../../modules/access/cert-manager"
  # Also for Trino's internal certificate (ADR 0016), which needs an issuer
  # even when no route is TLS-terminated.
  count = local.access_enabled ? 1 : 0

  namespace          = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file   = "${path.root}/../../../helm/values/local/cert-manager.yaml"
  chart_package_path = var.cert_manager_chart_package_path
  base_domain        = local.base_domain
}

# #1991: agent-sandbox, in a namespace of its own, for the DuckDB query engine's per-person pods.
module "agent_sandbox" {
  source = "../../modules/query/agent-sandbox"
  count  = local.agent_sandbox_enabled ? 1 : 0

  manifest_path = var.agent_sandbox_manifest_path
  namespace_labels = merge(local.stage_pod_security, {
    "openlakeforge.io/managed-by" = "openlakeforge"
    "openlakeforge.io/profile"    = var.profile_name
    "openlakeforge.io/scope"      = "agent-sandbox"
  })
}

# ADR 0026 D4: a stage's DuckDB pods run in a namespace of their own, with the gateway's Role on claims.
module "duckdb_stage" {
  source   = "../../modules/query/duckdb-stage"
  for_each = local.query_namespaces

  stage               = each.key
  namespace           = each.value
  profile_name        = var.profile_name
  pod_security_labels = local.stage_pod_security
  shared_namespace    = kubernetes_namespace_v1.shared.metadata[0].name
  image               = var.duckdb_query_image
  gateway_image       = var.query_gateway_image
  image_pull_policy   = local.platform_image_pull_policy
  bootstrap_job_image = local.bootstrap_job_image
  catalog_url         = module.polaris.contract.rest_uri
  catalog_name        = local.stage_catalog_contracts[each.key].catalog_name
  # The fixed name in_cluster_resolution publishes into every namespace it trusts, these included (count-gated, so not
  # referenced); without spec.access cert-manager is missing too, and the module refuses.
  ca_configmap_name = "olf-local-ca"
  # As the platform API validates people's tokens: the public issuer in `iss`, the keys over the in-cluster Service.
  issuer_url = try(local.identity_oidc.issuer_url, null)
  jwks_url   = try(local.identity_oidc.internal_url, null) == null ? null : "${trimsuffix(local.identity_oidc.internal_url, "/")}/keys"
  audiences  = local.identity_enabled ? [local.identity_oidc.clients["olf-cli"].client_id] : []
  # The local CA's root is what olf-local-ca carries, in olf-system for the gateway. Null without spec.access, where no
  # cert-manager exists, and the module refuses it.
  cluster_issuer_name = one(module.cert_manager[*].cluster_issuer_name)
  allowed_directories = concat(
    [for bucket in [local.stage_storage[each.key].bronze_bucket_name, local.stage_storage[each.key].silver_bucket_name, local.stage_storage[each.key].gold_bucket_name] : "s3://${bucket}/"],
    [module.polaris.contract.rest_uri],
  )

  # The CRDs of the pod template and the certificate, and the issuer, exist before the release installs.
  depends_on = [module.agent_sandbox, module.cert_manager]
}

module "portal" {
  source = "../../modules/access/portal"
  count  = local.portal_enabled ? 1 : 0

  namespace = kubernetes_namespace_v1.shared.metadata[0].name
  links     = local.portal_links
  image     = var.portal_image
  # GitHub owns accounts and teams; Dex has no account page, so the identity route is not listed.
  account_url  = var.identity_issuer == "github" ? "https://${coalesce(try(var.identity_github.host, null), "github.com")}/orgs/${var.identity_github.organization}/teams" : null
  sign_out_url = local.sign_out_url
}

# spec.access.portal.enabled false: the signed-out and root pages as bare HTML.
module "static_pages" {
  source = "../../modules/access/static-pages"
  count  = local.static_pages_enabled ? 1 : 0

  namespace = kubernetes_namespace_v1.shared.metadata[0].name
}

# ADR 0021: the platform API, at /api on the portal's host. It validates every
# token itself against the issuer; with no issuer (decision 8) every caller is
# the anonymous principal, holding the highest role. Its one service credential is the
# read-only object-store key for the log archive: Dagster takes none, and
# OpenMetadata gets the caller's own token.
module "platform_api" {
  source = "../../modules/access/platform-api"
  count  = local.platform_api_enabled ? 1 : 0

  namespace           = kubernetes_namespace_v1.shared.metadata[0].name
  image               = var.platform_api_image
  image_pull_policy   = local.platform_image_pull_policy
  issuer_url          = try(local.identity_oidc.issuer_url, null)
  internal_issuer_url = try(local.identity_oidc.internal_url, null)
  # Only olf-cli's audience, which a browser session's ID token carries too
  # (Dex trustedPeers, ADR 0014); the perimeter client is never listed.
  audiences    = local.identity_enabled ? [local.identity_oidc.clients["olf-cli"].client_id] : []
  role_claim   = try(local.identity_oidc.role_claim, null)
  role_mapping = try(local.identity_oidc.role_mapping, {})
  precedence   = local.identity_roles.precedence
  # Authentication off, as Superset's public admin is: anyone who reaches *.localhost holds the highest role.
  anonymous_role = local.identity_enabled ? null : local.identity_roles.precedence[0]
  stages         = sort(keys(local.enabled_stages))
  # The portal route's origin (host and scheme of the "platform-api" route,
  # contracts.tf): the one origin the CSRF guard lets write. Per-person
  # queries need the keyless stage catalogs and Dex; without an issuer the
  # anonymous principal queries through the catalog's own credential (ADR 0021,
  # decision 8).
  public_origin = "${local.route_scheme}://${local.base_domain}"
  person_query  = local.api_query_enabled
  # Trino's plain HTTP port: it has no authentication of its own, and the
  # person's token rides each request for Polaris (ADR 0019 D9).
  # Read server-side only.
  query_endpoints = {
    for stage in keys(local.trino_stages) : stage => {
      statement_url = "http://${module.trino[stage].service_name}.${local.stage_namespaces[stage]}.svc.cluster.local:${module.trino[stage].http_port}/v1/statement"
      catalog       = local.stage_catalog_contracts[stage].catalog_name
    }
    if local.api_query_enabled
  }
  query_engine = var.query_engine
  # With duckdb a person's SQL goes to the stage's gateway, which keeps its key in a Secret of this namespace; the
  # Iceberg REST base is Polaris's, which the API lists schemas and tables from as the person.
  query_gateways = {
    for stage, query in module.duckdb_stage : stage => {
      url             = query.gateway_url
      catalog_url     = module.polaris.contract.rest_uri
      catalog         = local.stage_catalog_contracts[stage].catalog_name
      key_secret_name = query.gateway_key_secret_name
    }
    if local.api_query_enabled
  }
  dagster_graphql_urls = local.dagster_graphql_urls
  # Built from locals the OpenMetadata module is given too, never from its
  # contract, so the API never orders after the governance module: a
  # governance failure must not hold back the API and its other routes.
  # OpenMetadata authorizes the caller's own token, which an anonymous caller has none of.
  openmetadata_url = local.governance_enabled && local.identity_enabled ? "http://${local.openmetadata_service.name}.${kubernetes_namespace_v1.shared.metadata[0].name}:${local.openmetadata_service.port}" : null
  # The archived-logs route (ADR 0021): read with the key the SeaweedFS
  # credentials Job mints, over F33 (ADR 0017).
  log_archives = {
    for name, prefix in local.stage_log_prefixes :
    name => { base_uri = "${local.artifact_base_uri}/${prefix}", namespace = local.stage_namespaces[name] }
  }
  platform_log_archive = {
    base_uri  = "${local.artifact_base_uri}/${trimsuffix(local.log_collector_routes.platform.key_prefix, "/v2/")}"
    namespace = var.shared_namespace
  }
  s3_endpoint_url        = local.object_store.contract.endpoint
  s3_region              = local.object_store.contract.region
  log_reader_secret_name = local.object_store.log_reader_secret_name
  # The retention the contract reports as applied, and none where it is not (#1327).
  log_archive_retention_days = local.provider_contracts.shared.observability.logs.archive.retention_supported ? local.provider_contracts.shared.observability.logs.archive.retention_days : null
  # Quality summaries (#1186): each stage's manifests, read with its own key.
  quality_manifests           = { for name in keys(local.enabled_stages) : name => "${local.artifact_base_uri}/activations/${name}/" }
  quality_reader_secret_names = local.object_store.quality_reader_secret_names
  # Open alert incidents (#1258): the evaluator's state, read with its own read-only key.
  alerts_state_base_uri          = local.alerts_enabled ? "${local.artifact_base_uri}/${local.alerts_prefix}" : null
  alert_state_reader_secret_name = local.object_store.alert_state_reader_secret_name
  # The run quality and incident answers link the same runbook page as the alert evaluator's notifications.
  runbook_base_url = local.runbook_base_url
  # Publication lag (#798): the summary each governed stage's reconciler writes, read with the files key below,
  # which already holds Read on the ops bucket. Slim has no reconciler and no entry.
  quality_sync_summaries = { for name in keys(local.governed_stages) : name => "${local.artifact_base_uri}/activations/${name}/quality-sync/summary.json" }
  # The FQN root of each governed stage's tables in OpenMetadata, as the quality reconciler is given it.
  openmetadata_databases = { for name in keys(local.governed_stages) : name => local.stage_catalog_contracts[name].catalog_database_fqn }
  # The collector's spool probes (ADR 0022, decision 2), read over F42.
  log_collector_probe_url = module.log_collector.probe_url
  # Polaris's management port, read over F43 (readiness only, no credential).
  polaris_health_url = module.polaris.health_url
  # The metrics read path (ADR 0024), over F45; Slim renders it disabled.
  metrics = {
    enabled        = local.metrics_enabled
    query_url      = local.metrics_enabled ? module.metrics[0].query_url : null
    retention_days = var.observability.metrics_retention_days
  }
  # Audit records (ADR 0021, decision 3): stored with the write-only key the
  # same Job mints, over the same flow.
  audit_base_uri           = "${local.artifact_base_uri}/${local.platform_api_audit_prefix}"
  audit_writer_secret_name = local.object_store.audit_writer_secret_name
  # The files explorer (ADR 0021): the buckets the stage bindings name, browsed
  # with its own key.
  file_buckets      = local.platform_api_file_buckets
  ops_bucket        = var.ops_bucket_name
  files_secret_name = local.object_store.files_secret_name
  # One Superset service user per stage with Superset; this module mints each
  # password and copies it into the stage's namespace (ADR 0017, Exception E1).
  superset_service_users = { for name in keys(local.analytics_stages) : name => kubernetes_namespace_v1.stage[name].metadata[0].name }
  # Reached in-cluster over F35 (ADR 0017), as the service user above. Built
  # from locals the Superset modules are given too, never from module.superset:
  # a reference to it waits for every Superset release, and one failing to
  # deploy must not hold back the API and its read routes.
  superset_urls = {
    for name in keys(local.analytics_stages) :
    name => "http://${local.superset_service.name}.${local.stage_namespaces[name]}:${local.superset_service.port}"
  }
  # Service probes (ADR 0021, decision 7): the Roles that let the API list pods
  # and controllers, and the token that uses them, exist only in the stage
  # namespaces named here. Built from the namespace resources, not their
  # names, so a fresh apply creates each Role after its namespace.
  probe_namespaces = { for name, ns in kubernetes_namespace_v1.stage : name => ns.metadata[0].name }
  trino_urls = {
    for stage in keys(local.trino_stages) :
    stage => "http://${module.trino[stage].service_name}.${local.stage_namespaces[stage]}.svc.cluster.local:${module.trino[stage].http_port}"
  }
  bootstrap_job_image = local.bootstrap_job_image
  # The alert evaluator reads stage health as a service principal (ADR 0021, decision 3): its token is accepted for
  # this ServiceAccount alone.
  service_callers = local.alerts_enabled ? {
    "alert-evaluator" = { namespace = kubernetes_namespace_v1.shared.metadata[0].name, service_account = "alert-evaluator" }
  } : {}
}

# The F20 egress row to the API server is static, so it is open whenever the
# platform API renders. This is what guarantees the token and the Roles come
# with it: a module call cannot carry a precondition, so this resource does.
resource "terraform_data" "platform_api_probe_grant" {
  count = local.platform_api_enabled ? 1 : 0

  lifecycle {
    precondition {
      condition     = length(jsondecode(module.platform_api[0].settings_json).stage_namespaces) > 0
      error_message = "the platform API's F20 egress to the API server is static; probe_namespaces must name a stage namespace so the token and the Roles accompany it (ADR 0021, decision 7)"
    }
  }
}

module "traefik" {
  source = "../../modules/access/traefik"
  count  = local.access_enabled ? 1 : 0

  namespace          = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file   = "${path.root}/../../../helm/values/local/traefik.yaml"
  chart_package_path = var.traefik_chart_package_path
  routes             = local.ingress_routes
  route_tls          = local.route_tls
  # Only kind labels a node ingress-ready; without a foundation Traefik takes any worker.
  kind_node_placement = var.foundation_enabled
  trusted_proxies     = var.access_tls == "external" ? var.access_trusted_proxies : []
  # e2e fixture only: the customer's edge, in front of this Traefik.
  test_edge = var.access_tls == "external" && var.access_test_edge ? {
    base_domain         = local.base_domain
    cluster_issuer_name = module.cert_manager[0].cluster_issuer_name
  } : null
  cluster_issuer_name = local.route_tls ? module.cert_manager[0].cluster_issuer_name : null
  group_middlewares   = local.identity_enabled ? module.perimeter[0].group_middlewares : {}
  dynamic_config      = local.identity_enabled ? module.perimeter[0].traefik_dynamic_config : null
}

# ADR 0014 D3. The proxy fetches the issuer's keys and exchanges codes at
# its Service (internal_url), so it needs neither the in-cluster resolution nor
# the CA, and waits only for the realm Job (through identity_oidc). The auth
# route's Ingress is not ordered before it: Traefik takes the middlewares from
# this module, so a module-level depends_on would be a cycle, and the proxy
# restarts until the route answers.
module "perimeter" {
  source = "../../modules/access/perimeter"
  count  = local.identity_enabled ? 1 : 0

  namespace     = kubernetes_namespace_v1.shared.metadata[0].name
  base_domain   = local.base_domain
  callback_host = local.perimeter_callback_host
  portal_url    = local.portal_enabled ? "${local.route_scheme}://${local.base_domain}" : null
  route_scheme  = local.route_scheme
  # Behind the customer's edge the original scheme and host arrive in forwarded headers.
  trust_forward_header = var.access_tls == "external"
  internal_url         = local.identity_oidc.internal_url
  identity_roles       = local.identity_roles
  role_mapping         = local.identity_oidc.role_mapping
  role_claim           = local.identity_oidc.role_claim
  issuer_url           = local.identity_oidc.issuer_url
  client_id            = local.identity_oidc.clients.perimeter.client_id
  client_secret_ref    = local.identity_oidc.clients.perimeter.secret_ref
  cli_client_id        = local.identity_oidc.clients["olf-cli"].client_id
  protected_refs       = local.perimeter_protected_refs
  # The bare root page is ingress-only too: out of the contract, so out of protected_routes.
  path_refs = concat(
    local.query_api_enabled ? [for name in keys(local.trino_stages) : "stage/${name}/query_api"] : [],
    keys(local.static_root_routes),
  )
  scope          = local.identity_scope
  login_audience = local.identity_dex ? local.identity_oidc.clients["olf-cli"].client_id : null

  github_organization = try(var.identity_github.organization, null)
}

# Pods reach <scheme>://<service>.<base_domain> through Traefik and, over
# HTTPS, trust the local CA, so a back-channel call sees the same URL (and
# token `iss`) as a browser. ADR 0013.
module "in_cluster_resolution" {
  source = "../../modules/access/in-cluster-resolution"
  count  = local.access_enabled ? 1 : 0

  namespace   = kubernetes_namespace_v1.shared.metadata[0].name
  base_domain = local.base_domain
  # The gateway of each stage mounts the root, in the query namespace it runs in.
  trust_namespaces = concat(values(local.stage_namespaces), [for query in module.duckdb_stage : query.namespace])
  # `external`: the public name belongs to the customer's edge (and, under the
  # e2e fixture, to test_edge), not to Traefik, which serves no TLS. Never without a
  # foundation: on a customer cluster the CoreDNS Corefile is theirs.
  rewrite_to_ingress   = var.foundation_enabled && (var.access_tls != "external" || var.access_test_edge)
  ingress_service_name = var.access_tls == "external" && var.access_test_edge ? module.traefik[0].test_edge_service_name : "traefik"
  trust_namespace_uids = concat(
    [kubernetes_namespace_v1.shared.metadata[0].uid],
    [for ns in kubernetes_namespace_v1.stage : ns.metadata[0].uid],
    [for query in module.duckdb_stage : query.namespace_uid],
  )

  # Not on Traefik: the CoreDNS rewrite only names its Service, and Superset
  # and Dex mount olf-local-ca, which this module publishes. Waiting on Traefik,
  # which waits on their routes, left a fresh cluster waiting forever.
  depends_on = [module.cert_manager]
}

# ADR 0014 D2. `external` deploys nothing: the contract is taken from the
# profile and the operator supplies the client Secrets it references.
module "dex" {
  source = "../../modules/identity/dex"
  count  = local.identity_dex ? 1 : 0

  namespace = kubernetes_namespace_v1.shared.metadata[0].name
  hostname  = "auth.${local.base_domain}"
  scheme    = local.route_scheme
  github    = var.identity_github
  # The fixed name in_cluster_resolution publishes (count-gated, so not referenced).
  ca_configmap_name = "olf-local-ca"
  clients           = local.identity_client_redirects
  public_clients    = local.identity_public_clients
  # superset requests olf-cli's audience so its per-user token (aud olf-cli +
  # superset) passes Trino's and Polaris's audience check unchanged (#968).
  trusted_peers       = { for name in local.identity_public_clients : name => ["perimeter", "superset"] }
  postgresql_contract = module.postgresql.contract

  depends_on = [
    module.postgresql,
  ]
}

# Ingress and perimeter became optional (block presence in the profile); keep
# the state of clusters that already have them. SeaweedFS did too, once a
# customer's own store could replace it (#1697).
moved {
  from = module.seaweedfs
  to   = module.seaweedfs[0]
}
moved {
  from = module.cert_manager
  to   = module.cert_manager[0]
}
moved {
  from = module.portal
  to   = module.portal[0]
}
moved {
  from = module.traefik
  to   = module.traefik[0]
}
moved {
  from = module.perimeter
  to   = module.perimeter[0]
}
moved {
  from = module.in_cluster_resolution
  to   = module.in_cluster_resolution[0]
}

module "polaris" {
  source = "../../modules/catalog/polaris"

  namespace          = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file   = "${path.root}/../../../helm/values/local/polaris.yaml"
  chart_package_path = var.polaris_chart_package_path
  # A Gold statement may run as long as a Floe Job of the same size (ADR 0019 D10); one hour at small.
  token_lifetime_seconds = local.job_sizing == null ? 3600 : local.job_sizing.floe_job.timeout_seconds
  catalog_name           = "lakehouse_${local.selected_stage}"
  storage_contract       = local.storage_contract
  postgresql_contract    = local.metadata_database_contract
  # People's Dex tokens (ADR 0019): the GitHub connector's id names the one
  # principal every person's token maps to.
  person_access = local.identity_dex ? {
    issuer_url     = local.identity_oidc.issuer_url
    client_id      = local.identity_oidc.clients["olf-cli"].client_id
    principal_name = module.dex[0].connector_id
    role_mapping   = local.identity_oidc.role_mapping
    data_access    = local.identity_roles.data_access
    internal_url   = local.identity_oidc.internal_url
  } : null
  stage_catalogs = {
    for name in keys(local.stage_storage) : name => {
      catalog_name                     = "lakehouse_${name}"
      trino_credentials_secret_name    = "polaris-${name}-trino-catalog-creds"
      floe_credentials_secret_name     = "polaris-${name}-processing-creds"
      deployer_credentials_secret_name = "polaris-${name}-deployer-creds"
    }
  }

  depends_on = [
    module.seaweedfs,
    kubernetes_namespace_v1.stage,
  ]
}

# One coordinator per stage, in the stage's namespace, holding only that
# stage's catalogs and its own object-store identity (ADR 0019 D8).
module "trino" {
  source   = "../../modules/query/trino"
  for_each = local.trino_stages

  namespace          = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  base_values_file   = "${path.root}/../../../helm/values/local/trino.yaml"
  chart_package_path = var.trino_chart_package_path
  query_sizing       = try(var.query_sizing[each.key], null)
  storage_contract   = local.stage_storage_contracts[each.key]
  catalog_contract   = local.stage_catalog_contracts[each.key]
  # The module takes maps because AWS and Azure still serve every stage from
  # one coordinator; here each names only its own stage.
  stage_catalog_contracts = { (each.key) = local.stage_catalog_contracts[each.key] }
  # Trino has no authentication of its own (ADR 0019 D9): the UI signs
  # in as a fixed user and the perimeter (or no access) gates its route.
  web_ui_fixed_user = "olf-web"
  # Authentication off: no caller has a token, so the catalog's credential serves every request (ADR 0021,
  # decision 8). The Web UI, Superset, the platform API and the pipelines then all read.
  keyless = local.identity_enabled

  depends_on = [
    module.polaris,
  ]
}

module "openmetadata" {
  source = "../../modules/governance/openmetadata"
  count  = local.governance_enabled ? 1 : 0

  release_name = local.openmetadata_service.name
  om_http_port = local.openmetadata_service.port

  namespace               = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file        = "${path.root}/../../../helm/values/local/openmetadata.yaml"
  deps_values_file        = "${path.root}/../../../helm/values/local/openmetadata-deps.yaml"
  chart_package_path      = var.openmetadata_chart_package_path
  chart_version           = var.openmetadata_chart_version
  deps_chart_package_path = var.openmetadata_deps_chart_package_path
  storage_contract = merge(local.storage_contract, {
    bucket_name        = local.stage_storage[local.governance_dagster_stage].bronze_bucket_name
    bronze_bucket_name = local.stage_storage[local.governance_dagster_stage].bronze_bucket_name
    silver_bucket_name = local.stage_storage[local.governance_dagster_stage].silver_bucket_name
    gold_bucket_name   = local.stage_storage[local.governance_dagster_stage].gold_bucket_name
  })
  postgresql_contract = local.metadata_database_contract
  # Only with an issuer deployed (spec.identity); without one OpenMetadata keeps
  # its basic login. The client Secret is in this namespace, made by the issuer.
  oidc = !local.identity_deployed ? null : {
    issuer_url        = local.identity_oidc.issuer_url
    scope             = local.identity_scope
    client_id         = local.identity_oidc.clients.openmetadata.client_id
    secret_ref        = local.identity_oidc.clients.openmetadata.secret_ref
    base_url          = "${local.route_scheme}://openmetadata.${local.base_domain}"
    ca_configmap_name = "olf-local-ca" # the fixed name in_cluster_resolution publishes
    internal_url      = local.identity_oidc.internal_url
    api_audience      = try(local.identity_oidc.clients["olf-cli"].client_id, null)
  }

  depends_on = [
    module.polaris,
    module.postgresql,
    module.seaweedfs,
    kubernetes_namespace_v1.stage,
    module.in_cluster_resolution, # publishes olf-local-ca, which the server mounts with SSO on
  ]
}

module "superset" {
  source   = "../../modules/analytics/superset"
  for_each = local.analytics_stages

  release_name = local.superset_service.name
  http_port    = local.superset_service.port

  namespace           = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  base_values_file    = "${path.root}/../../../helm/values/local/superset.yaml"
  chart_package_path  = var.superset_chart_package_path
  chart_version       = var.superset_chart_version
  image_repository    = var.superset_image_repository
  image_tag           = var.superset_image_tag
  image_pull_policy   = var.superset_image_pull_policy
  postgresql_contract = local.stage_metadata_database_contracts[each.key]
  # Only with an issuer deployed (spec.identity); without one Superset keeps
  # its local login. Nothing here names an issuer product.
  bootstrap_job_image = local.bootstrap_job_image
  public_admin        = !local.identity_enabled
  # The platform API's service user (ADR 0021, decision 3); its password is
  # minted by the platform API module's Job, which this waits for.
  platform_api_user = local.platform_api_enabled ? module.platform_api[0].superset_user : null
  oidc = !local.identity_deployed ? null : {
    issuer_url        = local.identity_oidc.issuer_url
    role_claim        = local.identity_oidc.role_claim
    role_mapping      = local.identity_oidc.role_mapping
    grants            = local.identity_roles.grants.reporting
    sign_out_url      = local.sign_out_url
    scope             = local.identity_scope
    client_id         = local.identity_oidc.clients.superset.client_id
    secret_ref        = local.identity_oidc.clients.superset.secret_ref
    secret_namespace  = kubernetes_namespace_v1.shared.metadata[0].name
    ca_configmap_name = "olf-local-ca" # the fixed name in_cluster_resolution publishes

    database_redirect_uri = "${local.route_scheme}://superset-${each.key}.${local.base_domain}/api/v1/database/oauth2/"
    people_catalog        = "lakehouse_${each.key}"
  }

  depends_on = [
    module.postgresql,
    module.trino,
  ]
}

moved {
  from = module.openmetadata
  to   = module.openmetadata[0]
}

module "dagster" {
  source   = "../../modules/orchestration/dagster"
  for_each = local.enabled_stages
  stage    = each.key

  namespace                      = kubernetes_namespace_v1.stage[each.key].metadata[0].name
  base_values_file               = "${path.root}/../../../helm/values/local/dagster.yaml"
  max_concurrent_runs            = var.trino_enabled ? try(var.query_sizing[each.key].max_concurrent_runs, null) : try(var.job_sizing.max_concurrent_runs, null)
  trino_enabled                  = var.trino_enabled
  project_code_image_repository  = var.project_code_image_repository
  project_code_image_tag         = var.project_code_image_tag
  project_code_image_pull_policy = var.project_code_image_pull_policy
  project_code_image_revision    = var.project_code_image_revision
  chart_package_path             = var.dagster_chart_package_path
  storage_contract               = local.stage_storage_contracts[each.key]
  catalog_contract               = local.stage_catalog_contracts[each.key]
  # The shared governance service exists whenever any stage enables it, but a
  # stage that did not ask for governance must not receive OpenLineage
  # configuration or the ingestion-bot credential: capabilities are per stage
  # (ADR 0011).
  governance_contract = merge(local.governance_contract, {
    enabled = local.governance_enabled && each.value.governance
  })
  query_contract = merge(local.query_contract, {
    # The stage's own coordinator (modules/query/trino), in the stage namespace.
    service_namespace          = local.stage_namespaces[each.key]
    endpoint                   = local.stage_query_endpoints[each.key]
    catalog_name               = local.stage_catalog_contracts[each.key].catalog_name
    runtime_identity_principal = local.stage_service_accounts[each.key]
  })
  postgresql_contract   = local.stage_metadata_database_contracts[each.key]
  code_locations        = local.orchestration_contract.code_locations
  artifact_bucket_name  = local.artifact_bucket_contract.bucket_name
  artifact_base_uri     = "${local.artifact_bucket_contract.artifact_base_uri}/activations/${each.key}"
  log_base_uri          = "${local.artifact_bucket_contract.artifact_base_uri}/${local.stage_log_prefixes[each.key]}"
  run_artifact_base_uri = "${local.artifact_bucket_contract.artifact_base_uri}/activations/${each.key}/run-artifacts"
  # `small` passes nothing, so the module keeps its defaults and choosing it changes nothing on a running stack.
  max_run_seconds   = local.job_sizing == null ? null : local.job_sizing.max_run_seconds
  floe_job_sizing   = local.job_sizing == null ? null : local.job_sizing.floe_job
  run_pod_resources = local.run_pod_resources

  # Not module.openmetadata: olf writes the ingestion-bot Secret these pods mount
  # after the apply (#562), and the release does not wait for its pods.
  depends_on = [
    module.trino,
    module.postgresql,
    module.superset,
  ]
}

# F20: the policy sees the post-DNAT endpoint address, and whether it also
# sees the Service address depends on the CNI, so both are allowed.
data "kubernetes_service_v1" "apiserver" {
  metadata {
    name      = "kubernetes"
    namespace = "default"
  }
}

data "kubernetes_endpoints_v1" "apiserver" {
  metadata {
    name      = "kubernetes"
    namespace = "default"
  }
}

data "kubernetes_nodes" "all" {}

locals {
  network_flows = yamldecode(file("${path.root}/../../../../release/network-flows.yaml"))

  # A workload's policy is rendered only if the workload is deployed, so a
  # profile without Dex or governance plans no policy for them. Names
  # not listed are always deployed.
  workload_deployed = merge(
    { for name in ["traefik", "publish-local-ca"] : name => local.access_enabled },
    { portal = local.portal_enabled, static-pages = local.static_pages_enabled },
    { for name in ["cert-manager-controller", "cert-manager-cainjector", "cert-manager-webhook", "cert-manager-startupapicheck"] : name => length(module.cert_manager) > 0 },
    { for name in ["oauth2-proxy", "perimeter-cookie-secret"] : name => local.identity_enabled },
    { "platform-api" = length(module.platform_api) > 0 },
    { "alert-evaluator" = local.alerts_enabled },
    { "quality-reconciler" = local.governance_enabled },
    { for name in ["prometheus", "kube-state-metrics"] : name => local.metrics_enabled },
    { for name in ["agent-sandbox-controller", "duckdb-query"] : name => local.agent_sandbox_enabled },
    { for name in ["dex", "dex-credentials"] : name => local.identity_dex },
    { for name in ["openmetadata", "opensearch"] : name => local.governance_enabled },
  )

  # ipBlock cannot name a host, so profile-driven egress is any address on the
  # port the profile names (F23).
  test_edge_pods = { "app.kubernetes.io/name" = "traefik", "app.kubernetes.io/instance" = "edge-olf-system" }
  # F4's stage source: the stage pods that call a public route (`olf check flows` requires it to name pods).
  ingress_callers = one([
    for f in local.network_flows.flows : f.from.pods
    if f.id == "F4" && try(f.from.scope, "") == "stage"
  ])
  profile_flows = concat(
    var.identity_issuer == "external" ? [{
      id = "F23"
      from = [
        { scope = "shared", pods = { "openlakeforge.io/workload" = "oauth2-proxy" } },
        { scope = "shared", pods = { "app.kubernetes.io/name" = "platform-api" } },
      ]
      to    = { scope = "any" }
      ports = [try(tonumber(regex("^(?i:https)://(?:\\[[^]]*\\]|[^/:?#]+):([0-9]+)", var.identity_external.issuer_url)[0]), 443)] # the issuer URL may name a port
      tag   = "T"
    }] : [],
    # The e2e edge is not a workload, so it has no policy of its own; the rows below
    # let callers of the public name reach it (the CoreDNS rewrite points the name
    # at it) and let it reach Traefik, as F4 does for Traefik itself. A stage
    # reaches it from F4's pods only, since it forwards to the Dex route too.
    [for row in [
      {
        id    = "F-edge-stage"
        from  = { scope = "stage", pods = local.ingress_callers }
        to    = { scope = "shared", pods = local.test_edge_pods }
        ports = [8443]
        tag   = "T"
      },
      {
        id    = "F-edge-governance"
        from  = { scope = "shared", pods = { "app.kubernetes.io/name" = "openmetadata", "app.kubernetes.io/instance" = "openmetadata" } }
        to    = { scope = "shared", pods = local.test_edge_pods }
        ports = [8443]
        tag   = "T"
      },
      {
        id    = "F-edge-ingress"
        from  = { scope = "shared", pods = local.test_edge_pods }
        to    = { scope = "shared", pods = { "app.kubernetes.io/name" = "traefik", "app.kubernetes.io/instance" = "traefik-olf-system" } }
        ports = [8000]
        tag   = "T"
      },
    ] : row if var.access_tls == "external" && var.access_test_edge],
    # F55: a customer cluster has no CoreDNS rewrite, so the issuer's public URL leads to the address the customer's
    # DNS gives it: a node serving Traefik's hostPort, or whatever stands in front. F4 names only Traefik's pod.
    [for row in [{
      id = "F55"
      from = [
        { scope = "stage", pods = local.ingress_callers },
        { scope = "shared", pods = local.network_flows.workloads.openmetadata },
      ]
      to    = { scope = "any" }
      ports = [var.access_tls == "none" ? 80 : 443]
      tag   = "T"
    }] : row if !var.foundation_enabled && local.access_enabled && local.identity_enabled],
    # F34: a stage's run pods reach the external sources the profile declares
    # for it (spec.stages.<stage>.source_egress.ports); nothing when it
    # declares none.
    [for stage, ports in var.stage_source_egress_ports : {
      id     = "F34"
      stages = [stage]
      from   = { scope = "stage", pods = { "app.kubernetes.io/component" = "run_worker" } }
      to     = { scope = "any" }
      ports  = ports
      tag    = "T"
    } if length(ports) > 0],
  )
}

locals {
  # ADR 0024 renders no flow for Prometheus or kube-state-metrics without
  # metrics, on either side: a dropped workload alone would still leave its
  # rows' ingress into the stages (F48) and the platform API's egress to it (F45).
  metrics_pods = [for name in ["prometheus", "kube-state-metrics"] : local.network_flows.workloads[name]]
  # A customer's store (#1697) is outside the cluster: the rows that let consumers reach SeaweedFS become rows to its
  # addresses on its port, and the rows between SeaweedFS's own pods go.
  seaweedfs_name = local.network_flows.workloads.seaweedfs["app.kubernetes.io/name"]
  storage_port   = try(tonumber(regex("^https?://(?:\\[[^]]*\\]|[^/:?#]+):([0-9]+)", var.storage_endpoint)[0]), try(startswith(var.storage_endpoint, "https://"), false) ? 443 : 80)
  # Rows are matched by position, since a flow id can name several rows.
  flow_to_store   = [for f in local.network_flows.flows : try(f.to.pods["app.kubernetes.io/name"], "") == local.seaweedfs_name]
  flow_from_store = [for f in local.network_flows.flows : anytrue([for s in flatten([f.from]) : try(s.pods["app.kubernetes.io/name"], "") == local.seaweedfs_name])]
  base_flows = concat(
    [for i, f in local.network_flows.flows : f if !local.external_store || !(local.flow_to_store[i] || local.flow_from_store[i])],
    [for i, f in local.network_flows.flows : merge(f, { to = { scope = "object_store" }, ports = [local.storage_port] }) if local.external_store && local.flow_to_store[i] && !local.flow_from_store[i]],
  )
  # The query rows (F57, F58) render only with the DuckDB engine, the only thing that creates the query scope.
  policy_flows = [
    for f in concat(local.base_flows, local.profile_flows) : f
    if(local.metrics_enabled || !anytrue(flatten([for end in concat(flatten([f.from]), [f.to]) : [for pods in local.metrics_pods : try(end.pods, {}) == pods]]))) && (local.agent_sandbox_enabled || !anytrue([for end in concat(flatten([f.from]), [f.to]) : end.scope == "query"]))
  ]
}

locals {
  # each node's address, and the first address of its pod range: flannel sends traffic between nodes from it; a node without a range adds none
  node_cidrs = concat(
    [for node in data.kubernetes_nodes.all.nodes : "${one([for a in node.status[0].addresses : a.address if a.type == "InternalIP"])}/32"],
    [for node in data.kubernetes_nodes.all.nodes : "${cidrhost(node.spec[0].pod_cidr, 0)}/32" if try(node.spec[0].pod_cidr, "") != "" && !strcontains(node.spec[0].pod_cidr, ":")],
  )
}

module "network_policy" {
  source = "../../modules/security/network-policy"

  stage_namespaces        = { for name, namespace in kubernetes_namespace_v1.stage : name => namespace.metadata[0].name }
  shared_namespace        = kubernetes_namespace_v1.shared.metadata[0].name
  log_collector_namespace = kubernetes_namespace_v1.log_collector.metadata[0].name
  agent_sandbox_namespace = one(module.agent_sandbox[*].namespace)
  query_namespaces        = { for name, query in module.duckdb_stage : name => query.namespace }
  flows                   = local.policy_flows
  workloads               = { for name, labels in local.network_flows.workloads : name => labels if lookup(local.workload_deployed, name, true) }
  node_cidrs              = local.node_cidrs
  apiserver_cidrs = [
    for ip in concat(
      [data.kubernetes_service_v1.apiserver.spec[0].cluster_ip],
      flatten([for subset in data.kubernetes_endpoints_v1.apiserver.subset : [for address in subset.address : address.ip]]),
    ) : "${ip}/32"
  ]
  object_store_cidrs = var.storage_egress_cidrs
}

locals {
  job_sizing = try(var.job_sizing.size, "small") == "small" ? null : var.job_sizing
  run_pod_resources = local.job_sizing == null ? null : {
    requests = { cpu = local.job_sizing.run_pod.cpu_request, memory = local.job_sizing.run_pod.memory_request }
    limits   = { memory = local.job_sizing.run_pod.memory_limit }
  }
}
