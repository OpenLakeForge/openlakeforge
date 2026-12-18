# An issuer whose certificate chains to a public root (Let's Encrypt on a cloud) needs no CA in the JVM's trust store,
# but OpenMetadata still gets its SSO configuration (#1819).

# `olf check` runs module tests on a copy under .tmp/, one level deeper than the tree, so look for the files at both depths.
mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace        = "olf-system"
  base_values_file = fileexists("../../../../infra/helm/values/local/openmetadata.yaml") ? "../../../../infra/helm/values/local/openmetadata.yaml" : "../../../../helm/values/local/openmetadata.yaml"
  deps_values_file = fileexists("../../../../infra/helm/values/local/openmetadata-deps.yaml") ? "../../../../infra/helm/values/local/openmetadata-deps.yaml" : "../../../../helm/values/local/openmetadata-deps.yaml"
  postgresql_contract = {
    host                                 = "postgresql"
    port                                 = 5432
    openmetadata_db_name                 = "openmetadata"
    openmetadata_db_user                 = "openmetadata"
    openmetadata_credentials_secret_name = "postgresql-openmetadata-creds"
  }
  storage_contract = { region = "us-east-1", bucket_name = "lakehouse" }
}

run "a_public_issuer_gets_sso_without_a_private_ca" {
  command = plan

  variables {
    oidc = {
      issuer_url        = "https://auth.data.example.com"
      scope             = "openid"
      client_id         = "openmetadata"
      secret_ref        = { name = "om-oidc", key = "secret" }
      base_url          = "https://openmetadata.data.example.com"
      ca_configmap_name = null
    }
  }

  assert {
    condition = (
      length(kubernetes_config_map_v1.sso_config) == 1
      && length(helm_release.openmetadata.values) == 2
      && !anytrue([for env in yamldecode(helm_release.openmetadata.values[1]).extraEnvs : env.name == "JAVA_TOOL_OPTIONS"])
    )
    error_message = "a public issuer gets the SSO ConfigMap, and no trust-store init container, mount or JVM option"
  }
}

run "a_private_ca_is_added_to_the_trust_store" {
  command = plan

  variables {
    oidc = {
      issuer_url        = "https://auth.olf.localhost"
      scope             = "openid"
      client_id         = "openmetadata"
      secret_ref        = { name = "om-oidc", key = "secret" }
      base_url          = "https://openmetadata.olf.localhost"
      ca_configmap_name = "olf-local-ca"
    }
  }

  assert {
    condition = (
      length(helm_release.openmetadata.values) == 3
      && yamldecode(helm_release.openmetadata.values[2]).extraVolumes[0].configMap.name == "olf-local-ca"
      && anytrue([for env in yamldecode(helm_release.openmetadata.values[1]).extraEnvs : env.name == "JAVA_TOOL_OPTIONS"])
    )
    error_message = "a private CA is mounted and added to the JVM's trust store"
  }
}

run "bearer_tokens_of_the_cli_client_are_accepted_beside_its_own_sign_in" {
  command = plan

  variables {
    oidc = {
      issuer_url   = "https://auth.olf.localhost"
      scope        = "openid"
      client_id    = "openmetadata"
      secret_ref   = { name = "om-oidc", key = "secret" }
      base_url     = "https://openmetadata.olf.localhost"
      api_audience = "olf-cli"
    }
  }

  assert {
    condition = (
      jsondecode(kubernetes_config_map_v1.sso_config[0].data["config.json"]).authenticationConfiguration.clientId == "olf-cli"
      && jsondecode(kubernetes_config_map_v1.sso_config[0].data["config.json"]).authenticationConfiguration.oidcConfiguration.id == "openmetadata"
    )
    error_message = "OpenMetadata 2.x accepts only tokens addressed to its configured clients: the CLI's beside its own sign-in client"
  }
}
