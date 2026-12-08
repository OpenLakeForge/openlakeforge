# Unpublished (#1673, *.localhost): Traefik as a ClusterIP Service, plain HTTP, reached through one `kubectl
# port-forward` of it. Published (#1626, any other domain): Traefik behind a LoadBalancer with ACME HTTP-01
# certificates. The same modules and routes as the local root. Inert unless access_base_domain is set.
locals {
  access_enabled = var.access_base_domain != null
  # coalesce() skips "" too, so it fails on a null domain.
  base_domain  = var.access_base_domain == null ? "" : var.access_base_domain
  published    = local.access_enabled && !endswith(local.base_domain, ".localhost")
  route_scheme = local.published ? "https" : "http"
  # The Service type is the file's, not a variable's.
  # shortcut: OVHcloud reuses the Scaleway LoadBalancer file, split it when their annotations differ.
  traefik_values_file = "${path.root}/../../../helm/values/${local.published ? "scaleway/traefik.yaml" : "cloud/traefik-unpublished.yaml"}"
  # The API serves the anonymous role, which it refuses on a public origin: not deployed until identity (#1626 2/2).
  platform_api_enabled = local.access_enabled && !local.published && var.platform_api_image != null
  # Authentication off (ADR 0014 D5): this root deploys no issuer yet, so a reachable Superset signs everyone in as its
  # local admin, as the local root's `!identity_enabled`. Becomes `!identity_enabled` with identity (#1626).
  public_admin = local.access_enabled && !local.published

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
      # One shared Trino, so one route under the ref the contract gives it (`shared/query`, the provider-contract
      # module's default query_service_ref); a per-stage `stage/<name>/query` ref resolves to no service here.
      "shared/query" = {
        host         = "trino.${local.base_domain}"
        tls_host     = local.published ? "trino.${local.base_domain}" : "*.${local.base_domain}"
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.trino.service_name
        service_port = module.trino.http_port
      }
    },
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
    }
  }

  access_routes = !local.access_enabled ? {} : merge(local.service_routes, {
    "shared/portal" = {
      host         = local.base_domain
      tls_host     = local.base_domain
      namespace    = kubernetes_namespace_v1.shared.metadata[0].name
      service_name = module.portal[0].service_name
      service_port = module.portal[0].service_port
    }
  })

  # What Traefik routes: the contract's routes plus the API, a path on the portal's host rather than a contract route.
  ingress_routes = merge(
    local.access_routes,
    length(module.platform_api) == 0 ? {} : {
      "platform-api" = {
        host         = local.base_domain
        tls_host     = local.base_domain
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.platform_api[0].service_name
        service_port = module.platform_api[0].service_port
        path         = module.platform_api[0].path
      }
    },
  )

  access_extra = {
    for key, value in {
      base_domain = local.base_domain
      tls         = var.access_tls
      tls_mode    = local.published ? "ingress-terminated" : "none"
      routes      = { for ref, route in local.access_routes : ref => { url = "${local.route_scheme}://${route.host}", enabled = true, exposure = "user-facing" } }
    } : key => value if local.access_enabled
  }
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
}

# HTTP-01 cannot sign a wildcard, so every route's tls_host above is a concrete host when published.
module "cert_manager" {
  source = "../../modules/access/cert-manager"
  count  = local.published ? 1 : 0

  namespace        = kubernetes_namespace_v1.shared.metadata[0].name
  base_values_file = "${path.root}/../../../helm/values/local/cert-manager.yaml"
  base_domain      = local.base_domain
  issuer           = "acme"
  acme_server      = var.access_acme_server
  acme_email       = var.access_acme_email
}

module "portal" {
  source = "../../modules/access/portal"
  count  = local.access_enabled ? 1 : 0

  namespace = kubernetes_namespace_v1.shared.metadata[0].name
  links     = local.portal_links
}

# ADR 0021, decision 8: with no issuer the API serves every caller as the highest role. Nothing is published, so
# only the operator's own forward reaches it.
module "platform_api" {
  source = "../../modules/access/platform-api"
  count  = local.platform_api_enabled ? 1 : 0

  namespace      = kubernetes_namespace_v1.shared.metadata[0].name
  image          = var.platform_api_image
  anonymous_role = local.identity_roles.precedence[0]
  precedence     = local.identity_roles.precedence
  stages         = sort(keys(local.enabled_stages))
  public_origin  = "${local.route_scheme}://${local.base_domain}"
  dagster_graphql_urls = {
    for name in keys(local.enabled_stages) :
    name => "http://${module.dagster[name].webserver_service_name}.${local.stage_namespaces[name]}:${module.dagster[name].webserver_port}/graphql"
  }
}

# No in-cluster resolution of <base_domain> here: no pod calls a *.localhost name without an issuer (the API and the
# portal use in-cluster URLs), and the module owns the whole kube-system/coredns Corefile, which a managed cluster
# (Kapsule, MKS) provides for itself. #1626 brings it back with identity, plus a restore of the original Corefile.

# Published access without identity and the perimeter would put Dagster and Superset on the Internet unauthenticated
# (ADR 0014 D3/D5). The wiring above is planned and tested; this gate is removed when identity lands (#1626 2/2).
resource "terraform_data" "published_access_gate" {
  lifecycle {
    precondition {
      condition     = !local.published
      error_message = "published access needs identity and the perimeter (#1626 2/2)."
    }
  }
}
