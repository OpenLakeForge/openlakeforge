# A keyless catalog with no static key falls back to the AWS SDK default chain
# (environment, IRSA, instance profile) for anything outside vended credentials
# (#963), so the coordinator must carry none of them (ADR 0019 D4). The
# instance metadata endpoint is closed by the stage's default-deny policy:
# tools/olf/tests/infra/test_trino_ambient_credentials.py.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace        = "olf-dev"
  base_values_file = "tests/values.yaml"
  storage_contract = {
    endpoint                = "http://seaweedfs-s3.olf-system:8333"
    region                  = "us-east-1"
    path_style_access       = true
    credentials_secret_name = "seaweedfs-s3-credentials"
    sts_endpoint            = "http://seaweedfs-s3.olf-system:8333"
  }
  catalog_contract = {}
  stage_catalog_contracts = {
    dev = {
      catalog_name                  = "lakehouse_dev"
      catalog_provider              = "polaris"
      rest_uri                      = "http://polaris.olf-system:8181/api/catalog"
      token_uri                     = "http://polaris.olf-system:8181/api/catalog/v1/oauth/tokens"
      warehouse                     = "lakehouse_dev"
      oauth_scope                   = "PRINCIPAL_ROLE:ALL"
      trino_credentials_secret_name = "polaris-dev-trino-catalog-creds"
    }
  }
}

run "the_coordinator_carries_no_ambient_cloud_credential" {
  command = plan

  assert {
    condition = alltrue(flatten([
      for doc in helm_release.trino.values : [
        for entry in try(yamldecode(doc).env, []) : length(regexall("^(AWS_|OPENLAKEFORGE_S3_)", entry.name)) == 0
      ]
    ]))
    error_message = "the Trino pods must have no AWS or storage key in their environment"
  }

  assert {
    condition = alltrue([
      for doc in helm_release.trino.values : length(try(yamldecode(doc).serviceAccount.annotations, {})) == 0
    ])
    error_message = "the Trino service account must carry no role annotation"
  }
}

run "every_rest_catalog_is_keyless" {
  command = plan

  assert {
    condition = alltrue(flatten([
      for doc in helm_release.trino.values : [
        for properties in values(try(yamldecode(doc).catalogs, {})) : [
          strcontains(properties, "iceberg.rest-catalog.session=USER"),
          strcontains(properties, "iceberg.rest-catalog.vended-credentials-enabled=true"),
          strcontains(properties, "iceberg.rest-catalog.oauth2.token-refresh-enabled=false"),
          !strcontains(properties, "s3.aws-access-key"),
          !strcontains(properties, "s3.aws-secret-key"),
        ]
      ]
    ]))
    error_message = "every REST catalog must pass the caller's token to Polaris and read only vended credentials"
  }

  assert {
    condition = toset(flatten([
      for doc in helm_release.trino.values : keys(try(yamldecode(doc).catalogs, {}))
    ])) == toset(["lakehouse_dev"])
    error_message = "the stage serves one catalog, under the contract's catalog_name"
  }

  assert {
    condition = alltrue([
      for doc in helm_release.trino.values : !can(yamldecode(doc).accessControl)
    ])
    error_message = "Polaris decides every access to a keyless catalog: Trino carries no rules"
  }
}

# ADR 0021, decision 8: with authentication off no caller has a token, so the catalog's credential serves every
# request. Vended credentials stay, and no static key enters.
run "authentication_off_uses_the_catalogs_own_credential" {
  command = plan

  variables {
    keyless = false
  }

  assert {
    condition = alltrue(flatten([
      for doc in helm_release.trino.values : [
        for properties in values(try(yamldecode(doc).catalogs, {})) : [
          strcontains(properties, "iceberg.rest-catalog.session=NONE"),
          strcontains(properties, "iceberg.rest-catalog.vended-credentials-enabled=true"),
          !strcontains(properties, "s3.aws-access-key"),
        ]
      ]
    ]))
    error_message = "without keyless, the catalog uses its own credential and still reads only vended credentials"
  }
}

# ADR 0019 D4, keyed mode (#1611): a store without STS vends nothing, so the stage's own key, named by the contract,
# reads the files. Everything that makes the catalog keyless in D3 stays.
run "a_store_without_sts_reads_with_the_stages_key" {
  command = plan

  variables {
    storage_contract = {
      endpoint                = "https://s3.fr-par.scw.cloud"
      region                  = "fr-par"
      path_style_access       = true
      credentials_secret_name = "olf-dev-trino-s3"
      access_key_id_key       = "access-key"
      secret_access_key_key   = "secret-key"
    }
  }

  assert {
    condition = alltrue(flatten([
      for doc in helm_release.trino.values : [
        for properties in values(try(yamldecode(doc).catalogs, {})) : [
          strcontains(properties, "iceberg.rest-catalog.vended-credentials-enabled=false"),
          strcontains(properties, "s3.aws-access-key=$${ENV:OPENLAKEFORGE_S3_ACCESS_KEY_ID}"),
          strcontains(properties, "s3.aws-secret-key=$${ENV:OPENLAKEFORGE_S3_SECRET_ACCESS_KEY}"),
          strcontains(properties, "iceberg.rest-catalog.session=USER"),
          strcontains(properties, "iceberg.rest-catalog.session-timeout=0s"),
          strcontains(properties, "iceberg.rest-catalog.oauth2.token-refresh-enabled=false"),
        ]
      ]
    ]))
    error_message = "a keyed catalog is still per-person, and reads with the stage's key by reference"
  }

  assert {
    condition = sort(flatten([
      for doc in helm_release.trino.values : [
        for entry in try(yamldecode(doc).env, []) :
        "${entry.name}=${entry.valueFrom.secretKeyRef.name}/${entry.valueFrom.secretKeyRef.key}" if startswith(entry.name, "OPENLAKEFORGE_S3_")
      ]
    ])) == tolist(["OPENLAKEFORGE_S3_ACCESS_KEY_ID=olf-dev-trino-s3/access-key", "OPENLAKEFORGE_S3_SECRET_ACCESS_KEY=olf-dev-trino-s3/secret-key"])
    error_message = "the key pair comes from the Secret the contract names, by reference, and nothing else of storage"
  }

  assert {
    condition = alltrue([
      for doc in helm_release.trino.values : length(regexall("AWS_", doc)) == 0 && length(try(yamldecode(doc).serviceAccount.annotations, {})) == 0
    ])
    error_message = "the key is named OPENLAKEFORGE_S3_*, never AWS_*, and the service account carries no role"
  }

  assert {
    condition = alltrue([
      for doc in helm_release.trino.values : !can(yamldecode(doc).accessControl)
    ])
    error_message = "a keyed catalog is keyless in D3's sense: Polaris decides, Trino carries no rules"
  }
}

run "a_keyed_catalog_needs_the_key_secret" {
  command = plan

  variables {
    storage_contract = {
      endpoint          = "https://s3.fr-par.scw.cloud"
      region            = "fr-par"
      path_style_access = true
    }
  }

  expect_failures = [helm_release.trino]
}

# One shared coordinator serves every stage on a keyed store, so each catalog must read with its own stage's key and
# none with the platform's.
run "each_keyed_catalog_reads_with_its_own_stage_key" {
  command = plan

  variables {
    storage_contract = {
      endpoint                = "https://s3.fr-par.scw.cloud"
      region                  = "fr-par"
      path_style_access       = true
      credentials_secret_name = "platform-key"
    }
    stage_catalog_contracts = {
      dev = {
        catalog_name = "lakehouse_dev"
        rest_uri     = "http://polaris.olf-system:8181/api/catalog"
        warehouse    = "lakehouse_dev"
        token_uri    = "http://polaris.olf-system:8181/api/catalog/v1/oauth/tokens"
        oauth_scope  = "PRINCIPAL_ROLE:ALL"
      }
      prod = {
        catalog_name = "lakehouse_prod"
        rest_uri     = "http://polaris.olf-system:8181/api/catalog"
        warehouse    = "lakehouse_prod"
        token_uri    = "http://polaris.olf-system:8181/api/catalog/v1/oauth/tokens"
        oauth_scope  = "PRINCIPAL_ROLE:ALL"
      }
    }
    stage_storage_secrets = { dev = "scaleway-dev-s3-creds", prod = "scaleway-prod-s3-creds" }
  }

  assert {
    condition = alltrue(flatten([
      for doc in helm_release.trino.values : [
        strcontains(yamldecode(doc).catalogs["lakehouse_dev"], "s3.aws-access-key=$${ENV:OPENLAKEFORGE_S3_DEV_ACCESS_KEY_ID}"),
        strcontains(yamldecode(doc).catalogs["lakehouse_prod"], "s3.aws-secret-key=$${ENV:OPENLAKEFORGE_S3_PROD_SECRET_ACCESS_KEY}"),
        !strcontains(yamldecode(doc).catalogs["lakehouse_dev"], "S3_PROD"),
        !strcontains(yamldecode(doc).catalogs["lakehouse_prod"], "S3_DEV"),
      ] if can(yamldecode(doc).catalogs)
    ]))
    error_message = "each catalog names its own stage's key variables"
  }

  assert {
    condition = sort(flatten([
      for doc in helm_release.trino.values : [
        for entry in try(yamldecode(doc).env, []) :
        "${entry.name}=${entry.valueFrom.secretKeyRef.name}" if startswith(entry.name, "OPENLAKEFORGE_S3_")
      ]
      ])) == tolist([
      "OPENLAKEFORGE_S3_DEV_ACCESS_KEY_ID=scaleway-dev-s3-creds",
      "OPENLAKEFORGE_S3_DEV_SECRET_ACCESS_KEY=scaleway-dev-s3-creds",
      "OPENLAKEFORGE_S3_PROD_ACCESS_KEY_ID=scaleway-prod-s3-creds",
      "OPENLAKEFORGE_S3_PROD_SECRET_ACCESS_KEY=scaleway-prod-s3-creds",
    ])
    error_message = "the coordinator mounts each stage's own Secret and not the platform key"
  }
}
