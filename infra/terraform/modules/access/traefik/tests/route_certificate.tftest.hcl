# The one store-default certificate is issued from the primary Ingress, so that
# Ingress names the tls_host of every route, whichever namespace it is in: one
# wildcard stays one entry, and concrete hosts (ACME HTTP-01 signs no wildcard)
# are all listed.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace           = "olf-system"
  base_values_file    = "tests/base-values.yaml"
  cluster_issuer_name = "acme"
}

run "a_shared_wildcard_stays_one_entry" {
  command = plan

  variables {
    routes = {
      a = { host = "a.example.com", tls_host = "*.example.com", namespace = "olf-system", service_name = "a", service_port = 80 }
      b = { host = "b.example.com", tls_host = "*.example.com", namespace = "stage", service_name = "b", service_port = 80 }
    }
  }

  assert {
    condition     = length(kubernetes_ingress_v1.routes["olf-system/"].spec[0].tls[0].hosts) == 1 && one(kubernetes_ingress_v1.routes["olf-system/"].spec[0].tls[0].hosts) == "*.example.com"
    error_message = "one wildcard is one tls host"
  }
}

run "concrete_hosts_in_other_namespaces_join_the_one_certificate" {
  command = plan

  variables {
    routes = {
      a = { host = "a.example.com", tls_host = "a.example.com", namespace = "olf-system", service_name = "a", service_port = 80 }
      b = { host = "b.example.com", tls_host = "b.example.com", namespace = "stage", service_name = "b", service_port = 80 }
    }
  }

  assert {
    condition     = toset(kubernetes_ingress_v1.routes["olf-system/"].spec[0].tls[0].hosts) == toset(["a.example.com", "b.example.com"])
    error_message = "the primary Ingress names every route's host"
  }
}
