# The default issuer is today's local CA; ACME HTTP-01 is an opt-in alternative (#1620).

mock_provider "helm" {}

variables {
  namespace        = "olf-system"
  base_domain      = "olf.localhost"
  base_values_file = "tests/base-values.yaml"
}

run "the_default_is_the_local_ca_and_nothing_else" {
  command = plan

  assert {
    condition     = length(helm_release.local_ca) == 1 && length(helm_release.acme) == 0
    error_message = "the default installs the local CA release and no ACME issuer"
  }

  assert {
    condition     = yamldecode(helm_release.local_ca[0].values[0]) == { issuerName = "local-ca", baseDomain = "olf.localhost" }
    error_message = "the local CA release keeps its issuer name and base domain values"
  }

  assert {
    condition     = helm_release.local_ca[0].name == "local-ca" && helm_release.local_ca[0].namespace == "olf-system"
    error_message = "the local CA release keeps its name and namespace"
  }

  assert {
    condition     = output.cluster_issuer_name == "local-ca"
    error_message = "route certificates are still signed by local-ca"
  }
}

run "acme_renders_an_http01_issuer_on_the_traefik_class_with_no_secret" {
  command = plan

  variables {
    issuer      = "acme"
    acme_server = "https://acme-staging-v02.api.letsencrypt.org/directory"
    acme_email  = "ops@example.org"
  }

  assert {
    condition     = length(helm_release.acme) == 1 && length(helm_release.local_ca) == 0
    error_message = "the ACME choice installs the ACME issuer and not the local CA"
  }

  assert {
    condition = yamldecode(helm_release.acme[0].values[0]) == {
      issuerName       = "acme"
      server           = "https://acme-staging-v02.api.letsencrypt.org/directory"
      email            = "ops@example.org"
      ingressClassName = "traefik"
    }
    error_message = "the issuer takes the server, the contact email and the Traefik ingress class, and nothing else"
  }

  assert {
    condition     = output.cluster_issuer_name == "acme"
    error_message = "route certificates are signed by the ACME issuer"
  }

  assert {
    condition     = !can(regex("(?i)token|password|secret|key", helm_release.acme[0].values[0]))
    error_message = "the ACME values carry no secret value"
  }
}

run "acme_needs_a_contact_email" {
  command = plan

  variables {
    issuer      = "acme"
    acme_server = "https://acme-staging-v02.api.letsencrypt.org/directory"
  }

  expect_failures = [var.acme_email]
}

run "acme_rejects_an_empty_server_with_its_own_message" {
  command = plan

  variables {
    issuer      = "acme"
    acme_server = ""
    acme_email  = "ops@example.com"
  }

  expect_failures = [var.acme_server]
}
