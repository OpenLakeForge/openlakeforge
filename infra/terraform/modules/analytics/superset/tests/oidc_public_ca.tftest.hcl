# An issuer behind a public certificate (a published cloud, Let's Encrypt) has no local CA to mount or append.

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
    ca_configmap_name     = null
    database_redirect_uri = "https://superset-dev.data.example.com/api/v1/database/oauth2/"
    people_catalog        = "lakehouse_dev"
  }
}

run "no_ca_configmap_mounts_no_ca_and_appends_none" {
  command = plan

  assert {
    condition = !anytrue(flatten([
      for doc in helm_release.superset.values : [
        for m in try(yamldecode(doc).extraVolumeMounts, []) : m.mountPath == "/etc/olf/oidc-ca"
      ]
    ]))
    error_message = "a null ca_configmap_name must mount no CA volume"
  }

  assert {
    condition = anytrue([
      for doc in helm_release.superset.values : startswith(try(yamldecode(doc).configOverrides.openlakeforge_oidc, ""), "import json, os, sys\n")
      && strcontains(try(yamldecode(doc).configOverrides.openlakeforge_oidc, ""), "\nif False:\n")
    ])
    error_message = "the OIDC override is flush Python (it starts at column 0) and skips the CA bundle"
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

run "a_ca_configmap_is_mounted_and_appended" {
  command = plan

  variables {
    oidc = {
      issuer_url            = "https://auth.olf.test"
      role_claim            = "groups"
      role_mapping          = { data_engineer = ["acme:eng"] }
      grants                = {}
      sign_out_url          = "https://oauth2.olf.test/oauth2/sign_out"
      scope                 = "openid email profile"
      client_id             = "superset"
      secret_ref            = { name = "oidc-client-superset", key = "client-secret" }
      secret_namespace      = "olf-system"
      ca_configmap_name     = "olf-local-ca"
      database_redirect_uri = "https://superset-dev.olf.test/api/v1/database/oauth2/"
      people_catalog        = "lakehouse_dev"
    }
  }

  assert {
    condition = anytrue(flatten([
      for doc in helm_release.superset.values : [
        for m in try(yamldecode(doc).extraVolumeMounts, []) : m.mountPath == "/etc/olf/oidc-ca"
      ]
      ])) && anytrue([for doc in helm_release.superset.values : strcontains(doc, "olf-local-ca")]) && anytrue([
      for doc in helm_release.superset.values : startswith(try(yamldecode(doc).configOverrides.openlakeforge_oidc, ""), "import json, os, sys\n")
      && strcontains(try(yamldecode(doc).configOverrides.openlakeforge_oidc, ""), "\nif True:\n    with open(\"/tmp/olf-ca-bundle.pem\"")
    ])
    error_message = "a CA ConfigMap is mounted and appended to the trust bundle"
  }
}
