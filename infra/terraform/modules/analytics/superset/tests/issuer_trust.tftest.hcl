# Superset exchanges codes, fetches keys and requests its per-user Trino token at a deployed issuer's Service
# (ADR 0013, decision 8), so no pod mounts or trusts a private CA for an issuer call. An issuer without
# internal_url is discovered at its public URL.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace           = "olf-dev"
  base_values_file    = "tests/values.yaml"
  bootstrap_job_image = "alpine/k8s:test"
  postgresql_contract = {
    host                             = "postgresql.olf-system"
    port                             = 5432
    superset_db_name                 = "superset_dev"
    superset_db_user                 = "superset_dev"
    superset_credentials_secret_name = "postgresql-superset-dev-creds"
  }
  oidc = {
    issuer_url            = "https://auth.data.example.com"
    role_claim            = "groups"
    role_mapping          = { data_engineer = ["acme:eng"] }
    grants                = {}
    sign_out_url          = "https://oauth2.data.example.com/oauth2/sign_out"
    scope                 = "openid email profile"
    client_id             = "superset"
    secret_ref            = { name = "oidc-client-superset", key = "client-secret" }
    secret_namespace      = "olf-system"
    database_redirect_uri = "https://superset-dev.data.example.com/api/v1/database/oauth2/"
    people_catalog        = "lakehouse_dev"
  }
}

run "an_issuer_without_a_service_is_left_to_discovery" {
  command = plan

  assert {
    condition = anytrue([
      for doc in helm_release.superset.values : startswith(try(yamldecode(doc).configOverrides.openlakeforge_oidc, ""), "import json, os, sys\n")
      && strcontains(try(yamldecode(doc).configOverrides.openlakeforge_oidc, ""), "\"internal_url\":null")
    ])
    error_message = "the OIDC override is flush Python (it starts at column 0) and carries no internal_url"
  }

  # The chart renders extraConfigs and configOverrides through Helm's `tpl`, which would read a double brace as a template.
  assert {
    condition = anytrue([
      for doc in helm_release.superset.values : try(strcontains(yamldecode(doc).extraConfigs["olf_superset.py"], "def install(app)"), false)
      && !strcontains(try(yamldecode(doc).extraConfigs["olf_superset.py"], ""), "{{")
    ])
    error_message = "the sign-in module ships as a ConfigMap file and holds no Helm template syntax"
  }

  assert {
    condition = anytrue([
      for doc in helm_release.superset.values : strcontains(try(yamldecode(doc).init.initscript, ""), "olf_data_access")
    ])
    error_message = "the init script creates the data scope role"
  }
}

run "an_issuer_service_reaches_the_settings_and_no_ca_is_mounted" {
  command = plan

  variables {
    oidc = {
      issuer_url            = "https://auth.olf.localhost"
      internal_url          = "http://dex.olf-system.svc.cluster.local:5556"
      role_claim            = "groups"
      role_mapping          = { data_engineer = ["acme:eng"] }
      grants                = {}
      sign_out_url          = "https://oauth2.olf.localhost/oauth2/sign_out"
      scope                 = "openid email profile"
      client_id             = "superset"
      secret_ref            = { name = "oidc-client-superset", key = "client-secret" }
      secret_namespace      = "olf-system"
      database_redirect_uri = "https://superset-dev.olf.localhost/api/v1/database/oauth2/"
      people_catalog        = "lakehouse_dev"
    }
  }

  assert {
    condition = anytrue([
      for doc in helm_release.superset.values : strcontains(try(yamldecode(doc).configOverrides.openlakeforge_oidc, ""), "http://dex.olf-system.svc.cluster.local:5556")
    ])
    error_message = "Superset's settings must carry the issuer's internal_url"
  }

  assert {
    condition = !anytrue([
      for doc in helm_release.superset.values :
      strcontains(doc, "olf-local-ca") || strcontains(doc, "oidc-ca") || strcontains(doc, "REQUESTS_CA_BUNDLE")
    ])
    error_message = "Superset must not mount or trust the local CA: it reaches the issuer over its Service"
  }
}
