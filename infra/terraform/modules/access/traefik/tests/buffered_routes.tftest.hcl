# A buffered route gets an Ingress of its own, because Traefik attaches
# middleware per Ingress: buffering a whole access group would hold back
# Dagster's and Superset's streamed responses.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace           = "olf-system"
  base_values_file    = "tests/base-values.yaml"
  cluster_issuer_name = "internal"
  group_middlewares   = { viewer = ["strip@file", "auth-viewer@file"] }
  dynamic_config      = { http = { middlewares = { strip = { headers = {} }, auth-viewer = { forwardAuth = {} } } } }
}

run "a_buffered_route_leaves_its_group_ingress" {
  command = plan

  variables {
    routes = {
      bi    = { host = "bi.example.com", tls_host = "*.example.com", namespace = "stage", service_name = "bi", service_port = 80, group = "viewer" }
      query = { host = "sql.example.com", tls_host = "*.example.com", namespace = "stage", service_name = "sql", service_port = 80, group = "viewer", buffered = true }
      open  = { host = "open.example.com", tls_host = "*.example.com", namespace = "stage", service_name = "open", service_port = 80, buffered = true }
    }
  }

  assert {
    condition     = { for key, ingress in kubernetes_ingress_v1.routes : key => ingress.metadata[0].name } == { "stage/viewer" = "openlakeforge-routes-viewer", "stage/viewer/buffered" = "openlakeforge-routes-viewer-buffered", "stage//buffered" = "openlakeforge-routes-buffered" }
    error_message = "each group has one Ingress, plus one for its buffered routes"
  }

  assert {
    condition     = one(kubernetes_ingress_v1.routes["stage/viewer"].spec[0].rule[*].host) == "bi.example.com" && one(kubernetes_ingress_v1.routes["stage/viewer/buffered"].spec[0].rule[*].host) == "sql.example.com"
    error_message = "a route is on exactly one Ingress"
  }

  assert {
    condition     = kubernetes_ingress_v1.routes["stage/viewer"].metadata[0].annotations["traefik.ingress.kubernetes.io/router.middlewares"] == "strip@file,auth-viewer@file"
    error_message = "the group's other routes must not be buffered"
  }

  assert {
    condition     = kubernetes_ingress_v1.routes["stage/viewer/buffered"].metadata[0].annotations["traefik.ingress.kubernetes.io/router.middlewares"] == "strip@file,auth-viewer@file,olf-buffer@file"
    error_message = "a buffered route keeps its gate, and is buffered only behind it"
  }

  assert {
    condition     = kubernetes_ingress_v1.routes["stage//buffered"].metadata[0].annotations["traefik.ingress.kubernetes.io/router.middlewares"] == "olf-buffer@file"
    error_message = "a route with no gate can be buffered"
  }

  assert {
    condition     = one([for values in helm_release.traefik.values : keys(yamldecode(values).providers.file.content.http.middlewares) if can(yamldecode(values).providers.file)]) == ["auth-viewer", "olf-buffer", "strip"]
    error_message = "the buffering middleware joins the ones the caller defines"
  }
}

run "buffering_needs_no_other_middleware" {
  command = plan

  variables {
    group_middlewares = {}
    dynamic_config    = null
    routes = {
      query = { host = "sql.example.com", tls_host = "*.example.com", namespace = "olf-system", service_name = "sql", service_port = 80, buffered = true }
    }
  }

  assert {
    condition     = one([for values in helm_release.traefik.values : keys(yamldecode(values).providers.file.content.http.middlewares) if can(yamldecode(values).providers.file)]) == ["olf-buffer"]
    error_message = "without identity the file provider still defines the buffering middleware"
  }

  assert {
    condition     = kubernetes_ingress_v1.routes["olf-system//buffered"].metadata[0].annotations["cert-manager.io/cluster-issuer"] == "internal"
    error_message = "the namespace's only Ingress still issues the certificate"
  }
}

run "nothing_buffered_defines_no_middleware" {
  command = plan

  variables {
    group_middlewares = {}
    dynamic_config    = null
    routes = {
      bi = { host = "bi.example.com", tls_host = "*.example.com", namespace = "olf-system", service_name = "bi", service_port = 80 }
    }
  }

  assert {
    condition     = !anytrue([for values in helm_release.traefik.values : can(yamldecode(values).providers.file)])
    error_message = "a cluster that buffers nothing gets no file provider"
  }
}
