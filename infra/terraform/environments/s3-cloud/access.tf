# Unpublished (*.localhost): Traefik as a ClusterIP Service, plain HTTP, reached through one `kubectl
# port-forward` of it. Published (any other domain): Traefik behind a LoadBalancer with ACME HTTP-01
# certificates. The same modules and routes as the local root. Inert unless access_base_domain is set.
locals {
  access_enabled       = var.access_base_domain != null
  portal_enabled       = local.access_enabled && var.access_portal_enabled
  static_pages_enabled = local.access_enabled && !local.portal_enabled
  # coalesce() skips "" too, so it fails on a null domain.
  base_domain  = var.access_base_domain == null ? "" : var.access_base_domain
  published    = local.access_enabled && !endswith(local.base_domain, ".localhost")
  route_scheme = local.published ? "https" : "http"
  # The Service type is the file's, not a variable's.
  traefik_values_file  = "${path.root}/../../../helm/values/${local.published ? "cloud/traefik-published.yaml" : "cloud/traefik-unpublished.yaml"}"
  platform_api_enabled = local.access_enabled && var.platform_api_image != null
  # Authentication off (ADR 0014 D5): a reachable Superset with no issuer signs everyone in as its local admin.
  public_admin = local.access_enabled && !local.identity_enabled

  # User-facing services only, keyed by contract ref (ADR 0013). With no issuer there is no perimeter and no group on
  # any route.
  service_routes = !local.access_enabled ? {} : merge(
    {
      for name in keys(local.enabled_stages) : "stage/${name}/orchestration" => {
        host         = "dagster-${name}.${local.base_domain}"
        tls_host     = local.published ? "dagster-${name}.${local.base_domain}" : "*.${local.base_domain}"
        namespace    = module.dagster[name].namespace
        service_name = module.dagster[name].webserver_service_name
        service_port = module.dagster[name].webserver_port
      }
    },
    {
      for name in keys(local.analytics_stages) : "stage/${name}/reporting" => {
        host         = "superset-${name}.${local.base_domain}"
        tls_host     = local.published ? "superset-${name}.${local.base_domain}" : "*.${local.base_domain}"
        namespace    = module.superset[name].namespace
        service_name = module.superset[name].service_name
        service_port = module.superset[name].http_port
      }
    },
    {
      for name in keys(local.enabled_stages) : "stage/${name}/query" => {
        host         = "trino-${name}.${local.base_domain}"
        tls_host     = local.published ? "trino-${name}.${local.base_domain}" : "*.${local.base_domain}"
        namespace    = local.stage_namespaces[name]
        service_name = module.trino[name].service_name
        service_port = module.trino[name].http_port
      }
    },
    local.identity_deployed ? {
      # The login surface: never granted a role and never behind the perimeter.
      "shared/identity" = {
        host         = "auth.${local.base_domain}"
        tls_host     = "auth.${local.base_domain}"
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.dex[0].service_name
        service_port = module.dex[0].http_port
      }
    } : {},
    local.governance_enabled ? {
      "shared/governance_service" = {
        host         = "openmetadata.${local.base_domain}"
        tls_host     = local.published ? "openmetadata.${local.base_domain}" : "*.${local.base_domain}"
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.openmetadata[0].contract.service_name
        service_port = module.openmetadata[0].contract.http_port
      }
    } : {},
  )

  portal_links = {
    for ref, route in local.service_routes : ref => {
      stage = startswith(ref, "stage/") ? split("/", ref)[1] : "shared"
      name  = element(split("/", ref), length(split("/", ref)) - 1)
      url   = "${local.route_scheme}://${route.host}"
    } if ref != "shared/identity" # Dex has no account page.
  }

  access_routes = !local.access_enabled ? {} : merge(local.service_routes, !local.portal_enabled ? {} : {
    "shared/portal" = {
      host         = local.base_domain
      tls_host     = local.base_domain
      namespace    = kubernetes_namespace_v1.shared.metadata[0].name
      service_name = module.portal[0].service_name
      service_port = module.portal[0].service_port
    }
  })

  # Without the portal the base domain root answers a bare page. Not a contract route: nothing links to it, so it stays
  # out of access_routes and the access contract.
  static_root_routes = !local.static_pages_enabled ? {} : {
    "shared/root" = {
      host         = local.base_domain
      tls_host     = local.base_domain
      namespace    = kubernetes_namespace_v1.shared.metadata[0].name
      service_name = module.static_pages[0].service_name
      service_port = module.static_pages[0].service_port
    }
  }

  # ADR 0014 D3: everything user-facing except the login surface sits behind the perimeter, so a new route is protected
  # without being listed.
  perimeter_protected_refs = [for ref in keys(local.access_routes) : ref if ref != "shared/identity"]

  # Trino's /v1 for a person's own queries (ADR 0019): each stage's query host with its own floor. Only with GitHub
  # sign-in: the perimeter checks their token, and Polaris decides what it reads.
  query_api_enabled = local.identity_dex
  # The API's query routes: each person's own with Dex, the anonymous principal's without an issuer.
  api_query_enabled = local.query_api_enabled || !local.identity_enabled

  # What Traefik routes: the contract's routes, each tagged with the access group that gates it, plus the perimeter's own
  # login callback and the API, a path on the portal's host rather than a contract route.
  ingress_routes = merge(
    {
      for ref, route in merge(local.access_routes, local.static_root_routes) : ref => merge(route, {
        group    = local.identity_enabled ? lookup(module.perimeter[0].route_group, ref, "") : ""
        buffered = endswith(ref, "/query") # Trino, which pages its results and never streams
      })
    },
    !local.identity_enabled ? {} : {
      # The page Logout lands on: an unprotected route to the portal service (or the static pages without one), so it
      # loads with no perimeter session.
      "portal/signed-out" = {
        host         = local.base_domain
        tls_host     = local.base_domain
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = local.portal_enabled ? module.portal[0].service_name : module.static_pages[0].service_name
        service_port = local.portal_enabled ? module.portal[0].service_port : module.static_pages[0].service_port
        path         = "/signed-out.html"
        group        = ""
      }
      "perimeter/callback" = {
        host         = local.perimeter_callback_host
        tls_host     = local.perimeter_callback_host
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.perimeter[0].callback_service_name
        service_port = module.perimeter[0].port
        path         = "/oauth2"
        group        = ""
      }
    },
    !local.query_api_enabled ? {} : {
      # Longer than the host-only rule of stage/<s>/query, so Traefik ranks it first.
      for name in keys(local.enabled_stages) : "stage/${name}/query_api" => merge(local.access_routes["stage/${name}/query"], {
        path     = "/v1"
        group    = module.perimeter[0].route_group["stage/${name}/query_api"]
        buffered = true
      })
    },
    length(module.platform_api) == 0 ? {} : {
      "platform-api" = {
        host         = local.base_domain
        tls_host     = local.base_domain
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.platform_api[0].service_name
        service_port = module.platform_api[0].service_port
        path         = module.platform_api[0].path
        group        = local.identity_enabled ? module.perimeter[0].api_group : ""
      }
    },
  )

  access_extra = merge(
    {
      for key, value in {
        base_domain = local.base_domain
        tls         = var.access_tls
        tls_mode    = local.published ? "ingress-terminated" : "none"
        routes      = { for ref, route in local.access_routes : ref => { url = "${local.route_scheme}://${route.host}", enabled = true, exposure = "user-facing" } }
      } : key => value if local.access_enabled
    },
    { for key, value in { perimeter = try(module.perimeter[0].contract, null) } : key => value if local.identity_enabled },
  )
}

module "traefik" {
  source = "../../modules/access/traefik"
  count  = local.access_enabled ? 1 : 0

  namespace          = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file   = local.traefik_values_file
  chart_package_path = var.traefik_chart_package_path
  routes             = local.ingress_routes
  route_tls          = local.published

  cluster_issuer_name = local.published ? module.cert_manager[0].cluster_issuer_name : null
  group_middlewares   = local.identity_enabled ? module.perimeter[0].group_middlewares : {}
  dynamic_config      = local.identity_enabled ? module.perimeter[0].traefik_dynamic_config : null

  # The rewrite is in place before the first certificate request (its target name is known without the release).
  depends_on = [kubernetes_config_map_v1_data.coredns_published_names]
}

# Every route's tls_host above is a concrete host when published (HTTP-01 cannot sign a wildcard; DNS-01 could, but is not used for one).
module "cert_manager" {
  source = "../../modules/access/cert-manager"
  count  = local.published ? 1 : 0

  namespace        = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file = "${path.root}/../../../helm/values/local/cert-manager.yaml"
  base_domain      = local.base_domain
  issuer           = "acme"
  acme_server      = var.access_acme_server
  acme_email       = var.access_acme_email
  acme_dns01       = var.access_acme_dns01
}

module "portal" {
  source = "../../modules/access/portal"
  count  = local.portal_enabled ? 1 : 0

  namespace = kubernetes_namespace_v1.shared.metadata[0].name
  links     = local.portal_links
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

# ADR 0021: with an issuer (always, when published) the API validates every token itself; with none (decision 8,
# *.localhost only) every caller is the highest role, and only the operator's own forward reaches it.
module "platform_api" {
  source = "../../modules/access/platform-api"
  count  = local.platform_api_enabled ? 1 : 0

  namespace           = kubernetes_namespace_v1.shared.metadata[0].name
  image               = var.platform_api_image
  issuer_url          = try(local.identity_oidc.issuer_url, null)
  internal_issuer_url = try(local.identity_oidc.internal_url, null)
  # Only olf-cli's audience, which a browser session's ID token carries too (Dex trustedPeers, ADR 0014).
  audiences            = local.identity_enabled ? [local.identity_oidc.clients["olf-cli"].client_id] : []
  role_claim           = try(local.identity_oidc.role_claim, null)
  role_mapping         = try(local.identity_oidc.role_mapping, {})
  anonymous_role       = local.identity_enabled ? null : local.identity_roles.precedence[0]
  precedence           = local.identity_roles.precedence
  stages               = sort(keys(local.enabled_stages))
  public_origin        = "${local.route_scheme}://${local.base_domain}"
  dagster_graphql_urls = local.dagster_graphql_urls
  # Queries (ADR 0019 D9) go to each stage's own coordinator over plain HTTP: Trino has no authentication of its own,
  # and the person's token rides each request for Polaris.
  person_query = local.api_query_enabled
  query_endpoints = {
    for name in keys(local.enabled_stages) : name => {
      statement_url = "http://${module.trino[name].service_name}.${local.stage_namespaces[name]}.svc.cluster.local:${module.trino[name].http_port}/v1/statement"
      catalog       = local.stage_catalog_contracts[name].catalog_name
    }
    if local.api_query_enabled
  }
  # For the Job that mints the key signing query ids and cursors.
  bootstrap_job_image = yamldecode(file("${path.root}/../../../../release/component-catalog.yaml")).components.images.k8s_bootstrap

  # The storage inputs: each reads or writes with its own key, minted by the store module's Job.
  s3_endpoint_url        = local.object_store.contract.endpoint
  s3_region              = local.object_store.contract.region
  log_reader_secret_name = local.object_store.log_reader_secret_name
  # The retention the contract reports as applied, and none where it is not.
  log_archive_retention_days = local.provider_contracts.shared.observability.logs.archive.retention_supported ? local.provider_contracts.shared.observability.logs.archive.retention_days : null
  log_archives = {
    for name, prefix in local.stage_log_prefixes :
    name => { base_uri = "${local.artifact_base_uri}/${prefix}", namespace = local.stage_namespaces[name] }
  }
  platform_log_archive = {
    base_uri  = "${local.artifact_base_uri}/${trimsuffix(local.log_collector_routes.platform.key_prefix, "/v2/")}"
    namespace = var.shared_namespace
  }
  quality_manifests              = { for name in keys(local.enabled_stages) : name => "${local.artifact_base_uri}/activations/${name}/" }
  quality_reader_secret_names    = local.object_store.quality_reader_secret_names
  alerts_state_base_uri          = local.alerts_enabled ? "${local.artifact_base_uri}/${local.alerts_prefix}" : null
  alert_state_reader_secret_name = local.object_store.alert_state_reader_secret_name
  runbook_base_url               = local.runbook_base_url
  # The collector's spool probes (ADR 0022, decision 2), read over F42.
  log_collector_probe_url  = module.log_collector.probe_url
  log_collector_daemon_set = module.log_collector.daemon_set
  trino_urls = {
    for name, namespace in local.stage_namespaces :
    name => "http://${module.trino[name].service_name}.${namespace}.svc.cluster.local:${module.trino[name].http_port}"
  }
  # Service probes (ADR 0021, decision 7) for the evaluator's health reads; built from the namespace resources.
  probe_namespaces = { for name, ns in kubernetes_namespace_v1.stage : name => ns.metadata[0].name }
  # The metrics read path (ADR 0024), as the local root passes it.
  metrics = {
    enabled        = local.metrics_enabled
    query_url      = local.metrics_enabled ? module.metrics[0].query_url : null
    retention_days = var.observability.metrics_retention_days
  }
  audit_base_uri           = "${local.artifact_base_uri}/${local.platform_api_audit_prefix}"
  audit_writer_secret_name = local.object_store.audit_writer_secret_name
  file_buckets             = local.platform_api_file_buckets
  ops_bucket               = var.ops_bucket_name
  files_secret_name        = local.object_store.files_secret_name
  object_store             = var.cloud_provider
  # The alert evaluator reads stage health as a service principal: its token is accepted for this ServiceAccount alone.
  service_callers = local.alerts_enabled ? {
    "alert-evaluator" = { namespace = kubernetes_namespace_v1.shared.metadata[0].name, service_account = "alert-evaluator" }
  } : {}
}

# OVHcloud only: published names resolve to Traefik's ClusterIP inside the cluster (ADR 0013). Own only this
# key of coredns-custom: the stock `coredns` ConfigMap is restored on control-plane upgrades.
locals {
  coredns_rewrite = local.published && var.cloud_provider == "ovhcloud"
  # The Service the traefik release creates.
  traefik_fqdn = "traefik.${kubernetes_namespace_v1.shared.metadata[0].name}.svc.cluster.local."
  # Only the hosts this deployment routes: another name under the domain (an external issuer, the customer's own
  # services) keeps public DNS. The regex needs each dot escaped.
  coredns_hosts = join("|", [for host in sort(distinct(concat([for route in values(local.access_routes) : route.host], [local.perimeter_callback_host]))) : replace(host, ".", "\\.")])
}

resource "kubernetes_config_map_v1_data" "coredns_published_names" {
  count = local.coredns_rewrite ? 1 : 0

  metadata {
    name      = "coredns-custom"
    namespace = "kube-system"
  }
  data = {
    "openlakeforge.include" = <<-EOT
      rewrite stop {
         name regex ^(${local.coredns_hosts})\.$ ${local.traefik_fqdn}
         answer auto
      }
    EOT
  }
  force = true
}

# ADR 0014 D3. The proxy fetches the issuer's keys and exchanges codes at its Service (internal_url), and waits only for
# the realm Job (through identity_oidc). The auth route's Ingress is not ordered before it: Traefik takes the middlewares
# from this module, so a module-level depends_on would be a cycle, and the proxy restarts until the route answers.
module "perimeter" {
  source = "../../modules/access/perimeter"
  count  = local.identity_enabled ? 1 : 0

  namespace         = kubernetes_namespace_v1.shared.metadata[0].name
  base_domain       = local.base_domain
  callback_host     = local.perimeter_callback_host
  portal_url        = local.portal_enabled ? "${local.route_scheme}://${local.base_domain}" : null
  route_scheme      = local.route_scheme
  internal_url      = local.identity_oidc.internal_url
  identity_roles    = local.identity_roles
  role_mapping      = local.identity_oidc.role_mapping
  role_claim        = local.identity_oidc.role_claim
  issuer_url        = local.identity_oidc.issuer_url
  client_id         = local.identity_oidc.clients.perimeter.client_id
  client_secret_ref = local.identity_oidc.clients.perimeter.secret_ref
  cli_client_id     = local.identity_oidc.clients["olf-cli"].client_id
  protected_refs    = local.perimeter_protected_refs
  # The bare root page is ingress-only too: out of the contract, so out of protected_routes.
  path_refs = concat(
    local.query_api_enabled ? [for name in keys(local.enabled_stages) : "stage/${name}/query_api"] : [],
    keys(local.static_root_routes),
  )
  scope          = local.identity_scope
  login_audience = local.identity_dex ? local.identity_oidc.clients["olf-cli"].client_id : null

  github_organization = try(var.identity_github.organization, null)
}

# ADR 0014 D2. `external` deploys nothing: the contract is taken from the profile and the operator supplies the client
# Secrets it references.
module "dex" {
  source = "../../modules/identity/dex"
  count  = local.identity_dex ? 1 : 0

  namespace = kubernetes_namespace_v1.shared.metadata[0].name
  hostname  = "auth.${local.base_domain}"
  scheme    = local.route_scheme
  github    = var.identity_github
  # No local CA on a cloud: GitHub's certificate chains to a public root.
  ca_configmap_name   = null
  clients             = local.identity_client_redirects
  public_clients      = local.identity_public_clients
  trusted_peers       = { for name in local.identity_public_clients : name => ["perimeter", "superset"] }
  postgresql_contract = module.postgresql.contract

  depends_on = [
    module.postgresql,
  ]
}
