# The lifetime of Polaris's tokens, which the Gold dbt token cannot outlive because Trino never refreshes it mid-query
# (ADR 0019 D10). One hour by default, the roots raise it to the job size's Floe Job deadline.

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace        = "olf-system"
  base_values_file = fileexists("../../../../infra/helm/values/local/polaris.yaml") ? "../../../../infra/helm/values/local/polaris.yaml" : "../../../../helm/values/local/polaris.yaml"
  catalog_name     = "lakehouse"
  storage_contract = {
    endpoint                = "http://seaweedfs-s3.olf-system:8333"
    region                  = "us-east-1"
    bucket_name             = "lakehouse"
    path_style_access       = true
    credentials_secret_name = "seaweedfs-s3-credentials"
    access_key_id_key       = "access-key"
    secret_access_key_key   = "secret-key"
  }
  postgresql_contract = { polaris_credentials_secret_name = "postgresql-polaris-creds" }
}

run "default_is_one_hour" {
  command = plan

  assert {
    condition     = yamldecode(helm_release.polaris.values[1]).authentication.tokenBroker.maxTokenGeneration == "PT3600S"
    error_message = "the token lifetime must default to one hour"
  }
}

run "follows_the_variable" {
  command = plan

  variables {
    token_lifetime_seconds = 64800
  }

  assert {
    condition     = yamldecode(helm_release.polaris.values[1]).authentication.tokenBroker.maxTokenGeneration == "PT64800S"
    error_message = "the token lifetime must follow token_lifetime_seconds"
  }
}
