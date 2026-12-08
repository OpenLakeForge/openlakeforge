# The unpublished access case (#1673): Traefik as a ClusterIP Service, plain HTTP on *.localhost, reached through one
# `kubectl port-forward` of it. The same modules and routes as the local root's `tls: none`; the published case
# (LoadBalancer, ACME) is #1626. Inert unless access_base_domain is set.
locals {
  access_enabled = var.access_base_domain != null
  # coalesce() skips "" too, so it fails on a null domain.
  base_domain = var.access_base_domain == null ? "" : var.access_base_domain
  # A published Traefik would pick another values file; the Service type is the file's, not a variable's.
  traefik_values_file  = "${path.root}/../../../helm/values/cloud/traefik-unpublished.yaml"
  platform_api_enabled = local.access_enabled && var.platform_api_image != null

  # User-facing services only, keyed by contract ref (ADR 0013). Trino is one shared instance, so every stage's query
  # host reaches it. With no issuer there is no perimeter and no group on any route.
  service_routes = !local.access_enabled ? {} : merge(
    {
      for name in keys(local.enabled_stages) : "stage/${name}/orchestration" => {
        host         = "dagster-${name}.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = module.dagster[name].namespace
        service_name = module.dagster[name].webserver_service_name
        service_port = module.dagster[name].webserver_port
      }
    },
    {
      for name in keys(local.analytics_stages) : "stage/${name}/reporting" => {
        host         = "superset-${name}.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = module.superset[name].namespace
        service_name = module.superset[name].service_name
        service_port = module.superset[name].http_port
      }
    },
    {
      for name in keys(local.enabled_stages) : "stage/${name}/query" => {
        host         = "trino-${name}.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
        namespace    = kubernetes_namespace_v1.shared.metadata[0].name
        service_name = module.trino.service_name
        service_port = module.trino.http_port
      }
    },
    local.governance_enabled ? {
      "shared/governance_service" = {
        host         = "openmetadata.${local.base_domain}"
        tls_host     = "*.${local.base_domain}"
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
      url   = "http://${route.host}"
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
      tls_mode    = "none"
      routes      = { for ref, route in local.access_routes : ref => { url = "http://${route.host}", enabled = true, exposure = "user-facing" } }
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
  route_tls          = false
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
  public_origin  = "http://${local.base_domain}"
  dagster_graphql_urls = {
    for name in keys(local.enabled_stages) :
    name => "http://${module.dagster[name].webserver_service_name}.${local.stage_namespaces[name]}:${module.dagster[name].webserver_port}/graphql"
  }
}

# Pods reach <service>.<base_domain> through Traefik, as a browser does, so a back-channel call sees the same URL.
# No certificate here, so no CA to publish.
module "in_cluster_resolution" {
  source = "../../modules/access/in-cluster-resolution"
  count  = local.access_enabled ? 1 : 0

  namespace        = kubernetes_namespace_v1.shared.metadata[0].name
  base_domain      = local.base_domain
  trust_namespaces = values(local.stage_namespaces)
  publish_ca       = false
}
