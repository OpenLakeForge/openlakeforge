# How the root wires a provider's S3-compatible store: the generic adapter in keyed mode (ADR 0019 D4), asserted
# on the planned values rather than on the root's source. Nothing here needs a cluster or an account: providers are
# mocked and the foundation state is overridden.

mock_provider "kubernetes" {}
mock_provider "helm" {}
mock_provider "random" {}
mock_provider "scaleway" {
  # Scaleway rejects an ID that is not a UUID, which the mock would invent.
  mock_resource "scaleway_iam_application" {
    defaults = { id = "99999999-9999-4999-8999-999999999999" }
  }
}

override_data {
  target = data.terraform_remote_state.foundation
  values = {
    outputs = {
      foundation_contract = {
        provider           = "scaleway"
        implementation     = "foundation.kapsule"
        cluster_name       = "test"
        kube_context       = "admin@test"
        region             = "fr-par"
        project_id         = "33333333-3333-4333-8333-333333333333"
        private_network_id = "fr-par/44444444-4444-4444-8444-444444444444"
      }
    }
  }
}

# The cluster's own addresses for the network policy rows: a mocked data source would give none to index.
override_data {
  target = data.kubernetes_service_v1.apiserver
  values = { spec = [{ cluster_ip = "10.32.0.1" }] }
}

override_data {
  target = data.kubernetes_endpoints_v1.apiserver
  values = { subset = [{ address = [{ ip = "51.158.0.10" }] }] }
}

override_data {
  target = data.scaleway_vpc_private_network.cluster
  values = { ipv4_subnet = [{ subnet = "172.16.4.0/22" }] }
}

override_data {
  target = data.kubernetes_nodes.all
  values = { nodes = [{ status = [{ addresses = [{ type = "InternalIP", address = "172.16.4.2" }] }] }] }
}

variables {
  cloud_provider            = "scaleway"
  foundation_state_bucket   = "acme-tfstate-33333333"
  foundation_state_key      = "openlakeforge/acme/foundation.tfstate"
  foundation_state_region   = "fr-par"
  organization_id           = "55555555-5555-4555-8555-555555555555"
  admin_principal           = "user_id:66666666-6666-4666-8666-666666666666"
  operator_secret_name      = "scaleway-operator-s3-creds"
  operator_secret_namespace = "olf-operator"
  project_code_image_tag    = "test"
  ops_bucket_name           = "acme-ops"
  stages = {
    dev  = { enabled = true, analytics = true, governance = false }
    prod = { enabled = true, analytics = false, governance = false }
  }
  bucket_names = {
    dev  = { bronze = "acme-dev-bronze", silver = "acme-dev-silver", gold = "acme-dev-gold" }
    prod = { bronze = "acme-prod-bronze", silver = "acme-prod-silver", gold = "acme-prod-gold" }
  }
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

run "every_stage_reads_with_its_own_key_through_the_generic_adapter" {
  command = plan

  assert {
    condition = alltrue([
      for stage in values(output.provider_contracts.stages) :
      stage.storage.implementation == "storage.s3_compatible.generic"
      && stage.storage.endpoint == "https://s3.fr-par.scw.cloud"
      && stage.storage.ssl_mode == "required"
      && !contains(keys(stage.storage), "sts_endpoint")
      && !contains(keys(stage.storage), "sts_role_arn")
    ])
    error_message = "a store without STS is the generic adapter over TLS, and names no STS"
  }

  assert {
    condition = (
      output.provider_contracts.stages.dev.storage.credentials_secret_name == "scaleway-dev-s3-creds"
      && output.provider_contracts.stages.prod.storage.credentials_secret_name == "scaleway-prod-s3-creds"
    )
    error_message = "each stage names its own Secret"
  }

  # The names the engines mount are the ones the store module's Job writes: the module's contract and the stage
  # bindings both come from the names the root passes in.
  assert {
    condition = (
      local.storage_contract.credentials_secret_name == "scaleway-platform-s3-creds"
      && local.storage_contract.credentials_secret_name != var.operator_secret_name
      && alltrue([for name, binding in local.stage_storage : local.stage_storage_contracts[name].credentials_secret_name == binding.credentials_secret_name])
    )
    error_message = "the platform Secret is minted, distinct from the operator's, and each stage contract names the Secret the Job writes"
  }
}

# Trino turns vended credentials off when the storage contract it receives has no sts_endpoint
# (modules/query/trino/tests/keyless.tftest.hcl asserts the catalog property for that input).
run "the_contracts_trino_and_polaris_receive_name_no_sts" {
  command = plan

  assert {
    condition = alltrue([
      for contract in concat([local.storage_contract], values(local.stage_storage_contracts)) :
      try(contract.sts_endpoint, null) == null && !contains(keys(contract), "sts_role_arn")
    ])
    error_message = "the shared and stage storage contracts name no STS, so Trino's catalogs read with the key"
  }
}

run "no_output_carries_a_key_value" {
  command = plan

  assert {
    condition = alltrue([
      for stage in values(output.provider_contracts.stages) : alltrue([
        for field in keys(stage.storage) :
        !can(regex("(?i)secret|password|token", field)) || contains(["credentials_secret_name", "access_key_id_key", "secret_access_key_key"], field)
      ])
    ])
    error_message = "a storage contract holds Secret references only"
  }

  assert {
    condition = (
      output.provider_contracts.stages.dev.storage.access_key_id_key == "AWS_ACCESS_KEY_ID"
      && output.provider_contracts.stages.dev.storage.secret_access_key_key == "AWS_SECRET_ACCESS_KEY"
      && !can(regex("SCW[A-Z0-9]{17}", jsonencode([output.provider_contracts, output.stage_names, output.stage_namespaces, output.stage_service_accounts])))
    )
    error_message = "the contract names the Secret keys and holds no Scaleway access key"
  }
}

run "an_unknown_provider_is_refused" {
  command = plan

  variables {
    cloud_provider = "aws"
  }

  expect_failures = [var.cloud_provider]
}

# The foundation contract carries the MKS code (GRA11); the store and its endpoint name the Object Storage region (gra).
run "ovhcloud_plans_its_own_store_with_the_mapped_region" {
  command = plan

  variables {
    cloud_provider          = "ovhcloud"
    foundation_state_region = "gra"
    # None of the Scaleway inputs: an ovhcloud plan needs no Scaleway identity.
    organization_id           = null
    admin_principal           = null
    operator_secret_name      = "ovhcloud-api-credentials"
    operator_secret_namespace = "olf-operator"
  }

  override_data {
    target = data.terraform_remote_state.foundation
    values = {
      outputs = {
        foundation_contract = {
          provider       = "ovhcloud"
          implementation = "mks"
          cluster_name   = "test"
          kube_context   = "test"
          region         = "GRA11"
          project_id     = "0123456789abcdef0123456789abcdef"
          cluster_type   = "free"
          plan           = "free"
        }
      }
    }
  }

  assert {
    condition     = length(module.ovhcloud_object_storage) == 1 && length(module.scaleway_object_storage) == 0
    error_message = "ovhcloud plans the OVHcloud store and not the Scaleway one"
  }

  assert {
    condition     = local.object_store_region == "gra"
    error_message = "GRA11 is the Object Storage region gra"
  }

  assert {
    condition = alltrue([
      for stage in values(output.provider_contracts.stages) :
      stage.storage.implementation == "storage.s3_compatible.generic"
      && stage.storage.endpoint == "https://s3.gra.io.cloud.ovh.net"
      && stage.storage.ssl_mode == "required"
      && !contains(keys(stage.storage), "sts_endpoint")
      && !contains(keys(stage.storage), "sts_role_arn")
    ])
    error_message = "every stage reads with its own key through the generic adapter at the regional endpoint"
  }

  assert {
    condition = (
      output.provider_contracts.stages.dev.storage.credentials_secret_name == "ovhcloud-dev-s3-creds"
      && output.provider_contracts.stages.prod.storage.credentials_secret_name == "ovhcloud-prod-s3-creds"
      && local.storage_contract.credentials_secret_name == "ovhcloud-platform-s3-creds"
    )
    error_message = "each stage names its own Secret, and the platform one is minted"
  }

  assert {
    condition     = !output.provider_contracts.shared.observability.logs.archive.retention_supported
    error_message = "the archive retention on OVHcloud is not promised before a live deployment has shown it"
  }

  assert {
    condition = alltrue([
      for stage in values(output.provider_contracts.stages) : alltrue([
        for field in keys(stage.storage) :
        !can(regex("(?i)secret|password|token", field)) || contains(["credentials_secret_name", "access_key_id_key", "secret_access_key_key"], field)
      ])
    ])
    error_message = "a storage contract holds Secret references only"
  }
}

# A multi-token code keeps its dash and loses nothing else.
run "a_multi_token_ovhcloud_region_is_only_lowercased" {
  command = plan

  variables {
    cloud_provider            = "ovhcloud"
    foundation_state_region   = "eu-west-par"
    organization_id           = null
    admin_principal           = null
    operator_secret_name      = "ovhcloud-api-credentials"
    operator_secret_namespace = "olf-operator"
  }

  override_data {
    target = data.terraform_remote_state.foundation
    values = {
      outputs = {
        foundation_contract = {
          provider       = "ovhcloud"
          implementation = "mks"
          cluster_name   = "test"
          kube_context   = "test"
          region         = "EU-WEST-PAR"
          project_id     = "0123456789abcdef0123456789abcdef"
          cluster_type   = "free"
          plan           = "free"
        }
      }
    }
  }

  assert {
    condition     = local.object_store_region == "eu-west-par"
    error_message = "EU-WEST-PAR is eu-west-par"
  }
}

run "scaleway_without_an_organization_is_refused" {
  command = plan

  variables {
    organization_id = null
  }

  expect_failures = [var.organization_id]
}

# The stack is reached through one forward of Traefik on *.localhost, so nothing is published.
run "no_base_domain_plans_no_ingress_and_keeps_the_port_forward" {
  command = plan

  assert {
    condition     = length(module.traefik) == 0 && length(module.portal) == 0 && length(module.platform_api) == 0
    error_message = "without access_base_domain there is no ingress, portal or API"
  }

  assert {
    condition     = output.provider_contracts.shared.access.implementation == "access.kubectl_port_forward" && !contains(keys(output.provider_contracts.shared.access), "routes")
    error_message = "the access binding stays the port-forward one"
  }
}

run "an_unpublished_localhost_domain_plans_traefik_without_a_load_balancer" {
  command = plan

  variables {
    access_base_domain = "olf.localhost"
    platform_api_image = "platform-api:test"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).object_store == "scaleway"
    error_message = "the portal names the provider's own object store"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).log_collector_probe_url == "http://log-collector-probe.olf-log-collector.svc:2021"
      && jsondecode(module.platform_api[0].settings_json).log_collector_daemon_set == "olf-log-collector/log-collector"
    )
    error_message = "the API is told where the collector's probes are and which DaemonSet it may read"
  }

  assert {
    condition = (
      length(module.traefik) == 1 && length(module.portal) == 1 && length(module.platform_api) == 1
      && endswith(local.traefik_values_file, "/values/cloud/traefik-unpublished.yaml")
    )
    error_message = "Traefik (on the ClusterIP values), the portal, and the API are planned, and the CoreDNS rewrite is not"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).issuer_url == null
      && jsondecode(module.platform_api[0].settings_json).anonymous_role != null
    )
    error_message = "with no issuer, on *.localhost only, the API serves the anonymous role"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).person_query == true
      && keys(jsondecode(module.platform_api[0].settings_json).query_endpoints) == ["dev", "prod"]
      && !module.trino["dev"].keyless && !module.trino["prod"].keyless
    )
    error_message = "the anonymous principal queries every enabled stage through the catalog's own credential"
  }

  assert {
    condition     = length(kubernetes_config_map_v1_data.coredns_published_names) == 0
    error_message = "an unpublished domain plans no CoreDNS rewrite"
  }

  assert {
    condition = (
      output.provider_contracts.shared.access.implementation == "access.ingress"
      && output.provider_contracts.shared.access.tls == "none"
      && output.provider_contracts.shared.access.tls_mode == "none"
      && output.provider_contracts.shared.access.base_domain == "olf.localhost"
    )
    error_message = "plain HTTP on the base domain, terminated nowhere"
  }

  assert {
    condition = (
      output.provider_contracts.shared.access.routes["stage/dev/orchestration"].url == "http://dagster-dev.olf.localhost"
      && output.provider_contracts.shared.access.routes["stage/dev/reporting"].url == "http://superset-dev.olf.localhost"
      && output.provider_contracts.shared.access.routes["shared/portal"].url == "http://olf.localhost"
      && output.provider_contracts.shared.access.routes["stage/dev/query"].url == "http://trino-dev.olf.localhost"
      && output.provider_contracts.shared.access.routes["stage/prod/query"].url == "http://trino-prod.olf.localhost"
      && !contains(keys(output.provider_contracts.shared.access.routes), "shared/query")
      && !contains(keys(output.provider_contracts.shared.access.routes), "stage/prod/reporting")
    )
    error_message = "stage services at <service>-<stage>.<base_domain>, one Trino per stage, the portal on the base domain, no Superset where analytics is off"
  }

  assert {
    condition     = [for ref, route in local.ingress_routes : ref if try(route.buffered, false)] == ["stage/dev/query", "stage/prod/query"]
    error_message = "Traefik buffers Trino's route and no other: the rest may stream"
  }
}

run "superset_signs_visitors_in_as_admin_without_an_issuer" {
  command = plan

  variables {
    access_base_domain = "olf.localhost"
  }

  assert {
    condition     = local.public_admin
    error_message = "with no issuer on s3-cloud, ADR 0014 D5 signs every visitor in to Superset as its local admin"
  }
}

run "a_public_domain_plans_a_load_balancer_and_acme_certificates_for_concrete_hosts" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    identity_issuer    = "github"
  }

  assert {
    condition     = !local.public_admin && length(module.platform_api) == 0
    error_message = "a published plan never signs visitors in as admin, and without an image deploys no API"
  }

  assert {
    condition     = length(kubernetes_config_map_v1_data.coredns_published_names) == 0
    error_message = "Scaleway has no documented CoreDNS extension point, so a published plan there rewrites nothing"
  }

  assert {
    condition = (
      length(module.cert_manager) == 1 && length(module.traefik) == 1
      && endswith(local.traefik_values_file, "/values/cloud/traefik-published.yaml")
    )
    error_message = "a public domain plans cert-manager and Traefik on the LoadBalancer values"
  }

  assert {
    condition = (
      length(local.ingress_routes) > 0
      && alltrue([for route in values(local.ingress_routes) : !startswith(route.tls_host, "*.")])
      && alltrue([for route in values(local.ingress_routes) : route.tls_host == route.host])
    )
    error_message = "HTTP-01 cannot sign a wildcard: every route's certificate names its own concrete host"
  }

  assert {
    condition = (
      output.provider_contracts.shared.access.tls == "acme"
      && output.provider_contracts.shared.access.tls_mode == "ingress-terminated"
      && output.provider_contracts.shared.access.routes["shared/portal"].url == "https://data.example.com"
      && output.provider_contracts.shared.access.routes["stage/dev/orchestration"].url == "https://dagster-dev.data.example.com"
    )
    error_message = "the contract reports ingress-terminated https URLs"
  }
}

run "a_published_domain_signs_in_through_dex_behind_the_perimeter" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    identity_issuer    = "github"
  }

  assert {
    condition = (
      length(module.dex) == 1 && length(module.perimeter) == 1
      && local.service_routes["shared/identity"].host == "auth.data.example.com"
      && output.provider_contracts.shared.access.routes["shared/identity"].url == "https://auth.data.example.com"
      && local.ingress_routes["perimeter/callback"].host == "oauth2.data.example.com"
      && local.ingress_routes["perimeter/callback"].tls_host == "oauth2.data.example.com"
    )
    error_message = "Dex serves auth.<base> and the perimeter answers its callback on oauth2.<base>, each with its own certificate host"
  }

  assert {
    condition = (
      !local.public_admin
      && local.ingress_routes["shared/identity"].group == ""
      && local.ingress_routes["stage/dev/orchestration"].group != ""
      && local.ingress_routes["shared/portal"].group != ""
    )
    error_message = "every route but the login surface is grouped behind the perimeter, and Superset no longer signs visitors in as admin"
  }

  assert {
    condition     = output.provider_contracts.shared.identity.implementation == "identity.oidc" && output.provider_contracts.shared.identity.adapter == "dex"
    error_message = "the identity binding names the Dex issuer"
  }

  assert {
    condition = (
      [for ref in keys(local.ingress_routes) : ref if endswith(ref, "/query") || endswith(ref, "/query_api")] == ["stage/dev/query", "stage/dev/query_api", "stage/prod/query", "stage/prod/query_api"]
      && alltrue([for ref, route in local.ingress_routes : route.group != "" if endswith(ref, "/query") || endswith(ref, "/query_api")])
      && local.ingress_routes["stage/dev/query_api"].host == "trino-dev.data.example.com"
      && local.ingress_routes["stage/dev/query_api"].path == "/v1"
    )
    error_message = "each stage's Trino host and its /v1 path are routed, and both are behind the perimeter"
  }
}

# spec.access.portal.enabled false: static pages stand in for the portal; the perimeter contract must still list
# exactly the contract's routes, so the ingress-only root page goes through path_refs.
run "a_portal_off_plan_serves_static_pages_and_keeps_the_perimeter_contract_exact" {
  command = plan

  variables {
    access_base_domain    = "data.example.com"
    access_tls            = "acme"
    access_acme_email     = "ops@example.com"
    identity_issuer       = "github"
    access_portal_enabled = false
  }

  assert {
    condition = (
      length(module.portal) == 0 && length(module.static_pages) == 1
      && !contains(keys(output.provider_contracts.shared.access.routes), "shared/portal")
      && !contains(keys(output.provider_contracts.shared), "portal")
      && local.ingress_routes["shared/root"].service_name == "static-pages"
      && local.ingress_routes["portal/signed-out"].service_name == "static-pages"
      && local.ingress_routes["shared/root"].group != ""
      && local.ingress_routes["portal/signed-out"].group == ""
    )
    error_message = "the static pages serve the root and signed-out routes, the root stays behind the perimeter and there is no portal route"
  }

  assert {
    condition     = toset(output.provider_contracts.shared.access.perimeter.protected_routes) == setsubtract(toset(keys(output.provider_contracts.shared.access.routes)), ["shared/identity"])
    error_message = "protected_routes must equal the contract routes (less the login surface): the root page is ingress-only"
  }
}

# A published origin deploys the API with token validation and never anonymously. The plan also runs the
# store module's Scaleway statement limit with every API key and the alert evaluator's.
run "a_published_domain_deploys_the_api_validating_every_token" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    identity_issuer    = "github"
    platform_api_image = "platform-api:test"
    stages = {
      dev = { enabled = true, analytics = true, governance = true }
    }
    observability = {
      metrics_enabled = true
      alert_receivers = [{ name = "ops", type = "webhook" }]
    }
    alert_receiver_secrets = { ops = { secret_name = "ops-webhook", key = "url" } }
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).issuer_url == local.identity_oidc.issuer_url
      && startswith(jsondecode(module.platform_api[0].settings_json).issuer_url, "https://auth.data.example.com")
      && startswith(jsondecode(module.platform_api[0].settings_json).jwks_url, "http://")
      && join(",", jsondecode(module.platform_api[0].settings_json).audiences) == "olf-cli"
      && jsondecode(module.platform_api[0].settings_json).anonymous_role == null
    )
    error_message = "a published API validates olf-cli tokens of the issuer, reads its keys in-cluster and is never anonymous"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).person_query == true
      && keys(jsondecode(module.platform_api[0].settings_json).query_endpoints) == ["dev"]
      && jsondecode(module.platform_api[0].settings_json).query_endpoints.dev.catalog == "lakehouse_dev"
      && jsondecode(module.platform_api[0].settings_json).query_endpoints.dev.statement_url == "http://trino.olf-dev.svc.cluster.local:8080/v1/statement"
      && module.trino["dev"].keyless
    )
    error_message = "with Dex the API queries each enabled stage's own coordinator, which forwards the person's token"
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).log_archive_retention_days == 30
    error_message = "the API states the retention the contract reports as applied"
  }

  assert {
    condition = (
      local.ingress_routes["platform-api"].host == "data.example.com"
      && local.ingress_routes["platform-api"].path == "/api"
      && local.ingress_routes["platform-api"].group == module.perimeter[0].api_group
    )
    error_message = "the API is /api on the portal's host, behind the perimeter's API group"
  }
}

run "a_published_domain_with_an_external_issuer_has_the_api_discover_it" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    identity_issuer    = "external"
    identity_external = {
      issuer_url   = "https://login.example.org"
      role_claim   = "groups"
      role_mapping = { "platform-admin" = ["admins"] }
      client_ids   = { "olf-cli" = "cli-123" }
    }
    platform_api_image = "platform-api:test"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).issuer_url == "https://login.example.org"
      && jsondecode(module.platform_api[0].settings_json).jwks_url == null
      && join(",", jsondecode(module.platform_api[0].settings_json).audiences) == "cli-123"
      && jsondecode(module.platform_api[0].settings_json).anonymous_role == null
    )
    error_message = "an external issuer is discovered at its public URL, with its own olf-cli client id and no anonymous role"
  }

  assert {
    condition     = !anytrue([for ref in keys(local.ingress_routes) : endswith(ref, "/query_api")])
    error_message = "without Dex, Trino's /v1 path has no route of its own"
  }

  assert {
    condition = (
      jsondecode(module.platform_api[0].settings_json).person_query == false
      && jsondecode(module.platform_api[0].settings_json).query_endpoints == {}
    )
    error_message = "with an external issuer the API runs no queries"
  }
}

run "a_published_domain_without_identity_is_refused" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
  }

  expect_failures = [var.identity_issuer]
}

run "identity_on_a_localhost_domain_is_refused" {
  command = plan

  variables {
    access_base_domain = "olf.localhost"
    identity_issuer    = "github"
  }

  expect_failures = [var.identity_issuer]
}

run "a_public_domain_without_acme_is_refused" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    identity_issuer    = "github"
  }

  expect_failures = [var.access_tls]
}

run "acme_on_a_localhost_domain_is_refused" {
  command = plan

  variables {
    access_base_domain = "olf.localhost"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
  }

  expect_failures = [var.access_tls]
}

run "acme_without_an_email_is_refused" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    identity_issuer    = "github"
    access_tls         = "acme"
  }

  expect_failures = [var.access_acme_email]
}

run "local_ca_is_refused" {
  command = plan

  variables {
    access_base_domain = "olf.localhost"
    access_tls         = "local-ca"
  }

  expect_failures = [var.access_tls]
}

run "a_github_enterprise_host_is_refused" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    identity_issuer    = "github"
    identity_github = {
      organization         = "acme"
      host                 = "github.example.com"
      teams                = { platform-admin = ["admins"] }
      oauth_app_secret_ref = { name = "github-oauth", client_id_key = "id", client_secret_key = "secret" }
    }
  }

  expect_failures = [var.identity_github]
}

# The ops services: each reads or writes with its own key, minted by the store module's Job, named here only.
run "each_ops_service_reads_its_own_secret_on_scaleway" {
  command = plan

  variables {
    access_base_domain = "olf.localhost"
    platform_api_image = "platform-api:test"
    stages = {
      dev  = { enabled = true, analytics = false, governance = true }
      prod = { enabled = true, analytics = false, governance = false }
    }
    # No alert receiver: with two stages it would need more ops bucket statements than Scaleway accepts. The
    # OVHcloud run below plans the alert evaluator's keys.
    observability = {
      metrics_enabled = true
    }
  }

  assert {
    condition = (
      local.object_store.log_collector_secret_name == "log-collector-s3-creds"
      && local.object_store.log_reader_secret_name == "platform-api-log-reader-s3-creds"
      && local.object_store.audit_writer_secret_name == "platform-api-audit-writer-s3-creds"
      && local.object_store.files_secret_name == "platform-api-files-s3-creds"
      && local.object_store.quality_reader_secret_names == tomap({ dev = "platform-api-quality-reader-dev-s3-creds", prod = "platform-api-quality-reader-prod-s3-creds" })
      && local.object_store.quality_sync_secret_names == tomap({ dev = "quality-reconciler-dev-s3-creds" })
    )
    error_message = "each service names its own Secret, and only a governed stage gets a reconciler key"
  }

  assert {
    condition = (
      local.store_service_credentials.log_collector_credentials.namespace == "olf-log-collector"
      && length(module.metrics) == 1
    )
    error_message = "the collector's key lands in its own namespace, and Prometheus is planned once metrics are enabled"
  }

  assert {
    condition = (
      output.provider_contracts.shared.observability.metrics.supported
      && output.provider_contracts.shared.observability.alerts.supported
      && output.provider_contracts.shared.observability.logs.archive.retention_supported
    )
    error_message = "the contract advertises metrics, alerts and the archive retention the buckets apply"
  }

  # What the Scaleway store expires; its module test asserts the rules.
  assert {
    condition = local.object_retention == {
      bucket = "acme-ops"
      days_by_prefix = {
        "activations/dev/logs/v2/"  = 30
        "activations/prod/logs/v2/" = 30
        "platform/logs/v2/"         = 30
        "alerts/history/"           = 30
      }
    }
    error_message = "the collector's prefixes and the alert history expire, and nothing else: never alerts/state/"
  }

  assert {
    condition     = !can(regex("SCW[A-Z0-9]{17}", jsonencode(output.provider_contracts)))
    error_message = "no output carries a key value"
  }
}

run "without_an_image_receivers_or_metrics_only_the_collector_holds_a_key" {
  command = plan

  assert {
    condition = (
      local.store_service_credentials.log_collector_credentials != null
      && local.store_service_credentials.log_reader_credentials == null
      && local.store_service_credentials.alerts_credentials == null
      && length(local.store_service_credentials.quality_sync_credentials) == 0
      && length(module.metrics) == 0
    )
    error_message = "with no API image, no receiver and no metrics, only the log collector holds a key"
  }
}

run "ovhcloud_ops_services_read_the_same_secrets" {
  command = plan

  variables {
    cloud_provider            = "ovhcloud"
    foundation_state_region   = "gra"
    organization_id           = null
    admin_principal           = null
    operator_secret_name      = "ovhcloud-api-credentials"
    operator_secret_namespace = "olf-operator"
    access_base_domain        = "olf.localhost"
    platform_api_image        = "platform-api:test"
    stages = {
      dev  = { enabled = true, analytics = false, governance = true }
      prod = { enabled = true, analytics = false, governance = false }
    }
    observability = {
      metrics_enabled = true
      alert_receivers = [{ name = "ops", type = "webhook" }]
    }
    alert_receiver_secrets = { ops = { secret_name = "ops-webhook", key = "url" } }
  }

  override_data {
    target = data.terraform_remote_state.foundation
    values = {
      outputs = {
        foundation_contract = {
          provider       = "ovhcloud"
          implementation = "mks"
          cluster_name   = "test"
          kube_context   = "test"
          region         = "GRA11"
          project_id     = "0123456789abcdef0123456789abcdef"
          cluster_type   = "free"
          plan           = "free"
        }
      }
    }
  }

  assert {
    condition = (
      local.object_store.log_collector_secret_name == "log-collector-s3-creds"
      && local.object_store.log_reader_secret_name == "platform-api-log-reader-s3-creds"
      && local.object_store.files_secret_name == "platform-api-files-s3-creds"
      && local.object_store.alerts_secret_name == "alert-evaluator-s3-creds"
      && local.object_store.alert_state_reader_secret_name == "platform-api-alert-state-s3-creds"
    )
    error_message = "the OVHcloud store mints the same per-service Secrets"
  }

  assert {
    condition     = join(",", local.store_service_credentials.alerts_credentials.policy_stages) == "dev,prod"
    error_message = "the alert evaluator reads the policy of every enabled stage"
  }
}

# ADR 0017: the policies of the local root, with the store rows rewritten for the managed object store and the Trino
# rows for the one shared coordinator. Asserted on the rows handed to the module and on the policies it plans.
run "default_deny_is_planned_with_no_row_naming_seaweedfs" {
  command = plan

  assert {
    condition = (
      toset(keys(module.network_policy.policy_names)) == toset(["dev", "prod"])
      && contains(keys(module.network_policy.workload_policy_names), "polaris")
      && !contains(keys(module.network_policy.workload_policy_names), "seaweedfs")
    )
    error_message = "every stage namespace and the deployed shared workloads get a policy, and SeaweedFS is not deployed"
  }

  assert {
    condition = !anytrue([
      for f in local.policy_flows : anytrue([
        for end in concat(flatten([f.from]), [f.to]) : try(end.pods["app.kubernetes.io/name"], "") == "seaweedfs"
      ])
    ])
    error_message = "no row names SeaweedFS: the store is outside the cluster"
  }

  assert {
    condition = (
      anytrue([for f in local.policy_flows : f.id == "F9" && try(f.from.scope, "") == "stage" && f.to.scope == "any" && f.ports == [443]])
      && anytrue([for f in local.policy_flows : f.id == "F37" && f.to.scope == "any" && f.ports == [443]])
      && !anytrue([for f in local.policy_flows : f.id == "F49"])
    )
    error_message = "stage and platform consumers of the store reach any address on 443, and nothing scrapes a managed store"
  }
}

run "each_trino_holds_only_its_own_stages_catalog_and_keys" {
  command = plan

  assert {
    condition = alltrue([
      for stage in ["dev", "prod"] :
      module.trino[stage].catalog_names == tolist(["lakehouse_${stage}"])
      && module.trino[stage].secret_names == tolist(["polaris-${stage}-trino-catalog-creds", "scaleway-${stage}-s3-creds"])
    ])
    error_message = "a coordinator serves its own stage's catalog and reads no other stage's Secret, nor the platform's"
  }

  assert {
    condition = alltrue([
      for stage in ["dev", "prod"] :
      output.provider_contracts.stages[stage].query.service_ref == "stage/${stage}/query"
      && output.provider_contracts.stages[stage].query.endpoint == "http://trino.olf-${stage}:8080"
    ])
    error_message = "each stage's query binding names its own coordinator"
  }
}

run "each_stages_query_size_reaches_its_own_queue" {
  command = plan

  variables {
    query_sizing = {
      prod = {
        size                    = "medium"
        workers                 = 0
        max_concurrent_runs     = 7
        schedule_on_coordinator = true
        max_memory              = "6GB"
        max_memory_per_node     = "3GB"
        max_stage_count         = 300
        coordinator             = { heap = "8G", cpu_request = "2", memory_request = "10Gi", memory_limit = "12Gi" }
      }
    }
  }

  assert {
    condition     = module.dagster["prod"].max_concurrent_runs == 7 && module.dagster["dev"].max_concurrent_runs != 7
    error_message = "a stage's run queue follows its own query size"
  }
}

run "the_scaleway_pod_and_service_ranges_are_excluded_from_any" {
  command = plan

  assert {
    condition     = local.providers[var.cloud_provider].internal_cidrs == ["100.64.0.0/15", "10.32.0.0/20"]
    error_message = "Kapsule's default pod and Service ranges"
  }

  # The endpoint moves inside the private network without a deploy.
  assert {
    condition     = contains(local.apiserver_cidrs, "172.16.4.0/22")
    error_message = "the API server rows allow the whole private network, not only the endpoint read at apply"
  }
}

run "the_ovhcloud_pod_and_service_ranges_are_excluded_from_any" {
  command = plan

  variables {
    cloud_provider            = "ovhcloud"
    foundation_state_region   = "gra"
    organization_id           = null
    admin_principal           = null
    operator_secret_name      = "ovhcloud-api-credentials"
    operator_secret_namespace = "olf-operator"
  }

  override_data {
    target = data.terraform_remote_state.foundation
    values = {
      outputs = {
        foundation_contract = {
          provider       = "ovhcloud"
          implementation = "mks"
          cluster_name   = "test"
          kube_context   = "test"
          region         = "GRA11"
          project_id     = "0123456789abcdef0123456789abcdef"
          cluster_type   = "free"
          plan           = "free"
        }
      }
    }
  }

  assert {
    condition     = local.providers[var.cloud_provider].internal_cidrs == ["10.2.0.0/16", "10.3.0.0/16"]
    error_message = "MKS's default pod and Service ranges"
  }

  assert {
    condition     = length(data.scaleway_vpc_private_network.cluster) == 0
    error_message = "MKS never asks Scaleway for a private network"
  }
}

run "a_published_domain_lets_cert_manager_reach_the_acme_server_and_traefik_reach_the_solver" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    identity_issuer    = "github"
  }

  assert {
    condition = (
      contains(keys(module.network_policy.workload_policy_names), "cert-manager-controller")
      && anytrue([for f in local.policy_flows : f.id == "F54" && f.to.scope == "any" && contains(f.ports, 443) && contains(f.ports, 80)])
      && anytrue([for f in local.policy_flows : f.id == "F54" && try(f.to.pods["acme.cert-manager.io/http01-solver"], "") == "true" && f.ports == [8089]])
    )
    error_message = "HTTP-01 needs Let's Encrypt, the self-check, and Traefik's call to the solver pod"
  }
}

run "dns01_trades_the_http01_rows_for_public_resolver_egress_on_53" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    access_acme_dns01  = { provider = "cloudflare", secret_name = "cloudflare-api-token", secret_key = "api-token" }
    identity_issuer    = "github"
  }

  assert {
    condition = (
      anytrue([for f in local.policy_flows : f.id == "F54" && f.to.scope == "any" && f.ports == [53] && try(f.protocols, []) == ["UDP", "TCP"]])
      && anytrue([for f in local.policy_flows : f.id == "F54" && f.to.scope == "any" && contains(f.ports, 443)])
      && !anytrue([for f in local.policy_flows : f.id == "F54" && (f.ports == [8000] || f.ports == [8089])])
    )
    error_message = "DNS-01 reaches the ACME server, Cloudflare and the public resolvers, and never Traefik or a solver pod"
  }
}

run "dns01_needs_a_published_acme_domain" {
  command = plan

  variables {
    access_acme_dns01 = { provider = "cloudflare", secret_name = "cloudflare-api-token", secret_key = "api-token" }
  }

  expect_failures = [var.access_acme_dns01]
}

# On OVHcloud: two governed stages need more ops bucket statements than Scaleway accepts.
run "two_governed_stages_share_one_openmetadata" {
  command = plan

  variables {
    cloud_provider            = "ovhcloud"
    foundation_state_region   = "gra"
    organization_id           = null
    admin_principal           = null
    operator_secret_name      = "ovhcloud-api-credentials"
    operator_secret_namespace = "olf-operator"
    access_base_domain        = "olf.localhost"
    platform_api_image        = "platform-api:test"
    stages = {
      dev  = { enabled = true, analytics = false, governance = true }
      prod = { enabled = true, analytics = false, governance = true }
    }
  }

  override_data {
    target = data.terraform_remote_state.foundation
    values = {
      outputs = {
        foundation_contract = {
          provider       = "ovhcloud"
          implementation = "mks"
          cluster_name   = "test"
          kube_context   = "test"
          region         = "GRA11"
          project_id     = "0123456789abcdef0123456789abcdef"
          cluster_type   = "free"
          plan           = "free"
        }
      }
    }
  }

  assert {
    condition = (
      length(module.openmetadata) == 1
      && alltrue([for stage in values(local.provider_contracts.stages) : can(stage.governance.service_ref)])
      && local.object_store.quality_sync_secret_names == tomap({ dev = "quality-reconciler-dev-s3-creds", prod = "quality-reconciler-prod-s3-creds" })
    )
    error_message = "one OpenMetadata serves both stages, and each stage gets the governance service and its own reconciler key"
  }
}

run "an_unpublished_plan_renders_no_acme_rows" {
  command = plan

  assert {
    condition     = !anytrue([for f in local.policy_flows : contains(["F54", "F55"], f.id)])
    error_message = "without cert-manager there is no ACME flow"
  }
}

run "a_stage_reaches_its_declared_sources_on_their_ports" {
  command = plan

  variables {
    stage_source_egress_ports = { dev = [5432] }
  }

  assert {
    condition     = length([for f in local.policy_flows : f if f.id == "F34" && jsonencode(f.stages) == jsonencode(["dev"]) && jsonencode(f.ports) == jsonencode([5432]) && f.to.scope == "any"]) == 1
    error_message = "the dev stage's run pods reach any address on the ports its profile declares (F34)"
  }
}

# Prometheus is deployed with NetworkPolicy isolating it; each stage's Trino is that stage's target.
run "metrics_scrape_each_stages_trino_behind_f45_only" {
  command = plan

  variables {
    observability = { metrics_enabled = true }
  }

  assert {
    condition = jsonencode(local.trino_scrape_targets) == jsonencode({
      dev  = "trino.olf-dev.svc:8080"
      prod = "trino.olf-prod.svc:8080"
    })
    error_message = "each coordinator is scraped as its own stage's target"
  }

  assert {
    condition = (
      length([for f in local.policy_flows : f if f.id == "F45" && f.to.pods["app.kubernetes.io/name"] == "prometheus"]) == 1
      && anytrue([for f in local.policy_flows : f.id == "F48" && f.to.scope == "stage"])
    )
    error_message = "Prometheus is reached only through F45, and F48 scrapes the stages' coordinators"
  }
}

run "ovhcloud_published_access_plans_the_same_load_balancer_acme_and_dex" {
  command = plan

  variables {
    cloud_provider            = "ovhcloud"
    foundation_state_region   = "gra"
    organization_id           = null
    admin_principal           = null
    operator_secret_name      = "ovhcloud-api-credentials"
    operator_secret_namespace = "olf-operator"
    access_base_domain        = "data.example.com"
    access_tls                = "acme"
    access_acme_email         = "ops@example.com"
    identity_issuer           = "github"
    platform_api_image        = "platform-api:test"
  }

  override_data {
    target = data.terraform_remote_state.foundation
    values = {
      outputs = {
        foundation_contract = {
          provider       = "ovhcloud"
          implementation = "mks"
          cluster_name   = "test"
          kube_context   = "test"
          region         = "GRA11"
          project_id     = "0123456789abcdef0123456789abcdef"
          cluster_type   = "free"
          plan           = "free"
        }
      }
    }
  }

  assert {
    condition     = jsondecode(module.platform_api[0].settings_json).object_store == "ovhcloud"
    error_message = "the portal names the provider's own object store"
  }

  assert {
    condition = (
      length(module.cert_manager) == 1 && length(module.traefik) == 1
      && endswith(local.traefik_values_file, "/values/cloud/traefik-published.yaml")
    )
    error_message = "a public domain on OVHcloud plans cert-manager and Traefik on the LoadBalancer values"
  }

  assert {
    condition = (
      length(local.ingress_routes) > 0
      && alltrue([for route in values(local.ingress_routes) : route.tls_host == route.host && !startswith(route.tls_host, "*.")])
      && output.provider_contracts.shared.access.tls == "acme"
      && output.provider_contracts.shared.access.routes["shared/portal"].url == "https://data.example.com"
    )
    error_message = "each route's certificate names its own concrete host and the contract reports https URLs"
  }

  assert {
    condition = (
      length(module.dex) == 1 && length(module.perimeter) == 1
      && local.service_routes["shared/identity"].host == "auth.data.example.com"
      && local.ingress_routes["perimeter/callback"].host == "oauth2.data.example.com"
      && !local.public_admin
    )
    error_message = "Dex serves auth.<base> and the perimeter answers its callback behind it on OVHcloud too"
  }

  assert {
    condition = (
      length(kubernetes_config_map_v1_data.coredns_published_names) == 1
      && kubernetes_config_map_v1_data.coredns_published_names[0].metadata[0].name == "coredns-custom"
      && kubernetes_config_map_v1_data.coredns_published_names[0].metadata[0].namespace == "kube-system"
      && kubernetes_config_map_v1_data.coredns_published_names[0].force
      && join(",", keys(kubernetes_config_map_v1_data.coredns_published_names[0].data)) == "openlakeforge.include"
      && strcontains(kubernetes_config_map_v1_data.coredns_published_names[0].data["openlakeforge.include"], "^(auth\\.data\\.example\\.com|")
      && strcontains(kubernetes_config_map_v1_data.coredns_published_names[0].data["openlakeforge.include"], "|oauth2\\.data\\.example\\.com|")
      && strcontains(kubernetes_config_map_v1_data.coredns_published_names[0].data["openlakeforge.include"], "|data\\.example\\.com|")
      && strcontains(kubernetes_config_map_v1_data.coredns_published_names[0].data["openlakeforge.include"], ")\\.$ traefik.olf-system.svc.cluster.local.")
      && !strcontains(kubernetes_config_map_v1_data.coredns_published_names[0].data["openlakeforge.include"], ".+")
    )
    error_message = "on OVHcloud the hosts this deployment routes, and only those, resolve to Traefik's Service through the coredns-custom include key, and no other key"
  }
}

run "a_governed_plan_with_identity_signs_openmetadata_in_through_dex" {
  command = plan

  variables {
    access_base_domain = "data.example.com"
    access_tls         = "acme"
    access_acme_email  = "ops@example.com"
    identity_issuer    = "github"
    stages = {
      dev  = { enabled = true, analytics = false, governance = true }
      prod = { enabled = true, analytics = false, governance = false }
    }
  }

  assert {
    condition = (
      local.openmetadata_oidc.client_id == "openmetadata"
      && local.openmetadata_oidc.base_url == "https://openmetadata.data.example.com"
      && local.openmetadata_oidc.ca_configmap_name == null
    )
    error_message = "with an issuer, OpenMetadata gets the SSO config, so the bootstrap mints its automation bot"
  }
}

run "a_governed_plan_without_identity_keeps_openmetadata_basic_login" {
  command = plan

  variables {
    stages = {
      dev  = { enabled = true, analytics = false, governance = true }
      prod = { enabled = true, analytics = false, governance = false }
    }
  }

  assert {
    condition     = local.openmetadata_oidc == null
    error_message = "without an issuer there is no SSO config"
  }
}
