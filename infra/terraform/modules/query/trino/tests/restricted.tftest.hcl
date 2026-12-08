# Trino's coordinator and workers pass Pod Security `restricted` (#1727): a values file replaces the chart's pod
# securityContext rather than merging into it, so the base values carry runAsNonRoot and seccomp beside uid 1000. The
# chart's own containerSecurityContext (no escalation, drop ALL) must stay, so the base values must not override it.

# `olf check` runs module tests on a copy under .tmp/, one level deeper than the tree, so look for the file at both depths.
mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  namespace        = "olf-dev"
  base_values_file = fileexists("../../../../infra/helm/values/local/trino.yaml") ? "../../../../infra/helm/values/local/trino.yaml" : "../../../../helm/values/local/trino.yaml"
  storage_contract = {
    endpoint                = "http://seaweedfs-s3.olf-system:8333"
    region                  = "us-east-1"
    path_style_access       = true
    credentials_secret_name = "seaweedfs-s3-credentials"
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

run "pods_run_restricted" {
  command = plan

  assert {
    condition = (
      yamldecode(helm_release.trino.values[0]).securityContext.runAsNonRoot == true
      && yamldecode(helm_release.trino.values[0]).securityContext.runAsUser == 1000
      && yamldecode(helm_release.trino.values[0]).securityContext.seccompProfile.type == "RuntimeDefault"
      && !contains(keys(yamldecode(helm_release.trino.values[0])), "containerSecurityContext")
    )
    error_message = "Trino pods must run non-root with RuntimeDefault seccomp, and keep the chart's container context"
  }
}
