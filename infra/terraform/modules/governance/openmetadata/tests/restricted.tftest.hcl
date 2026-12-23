# OpenMetadata, OpenSearch and the fernet-key Job pass Pod Security `restricted` (#1727). The server image runs as
# uid/gid 65532 since 2.x; the chart applies the securityContext value to the server and its migration init container,
# so the values must carry it.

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
  oidc = {
    issuer_url        = "https://auth.olf.localhost"
    scope             = "openid"
    client_id         = "openmetadata"
    secret_ref        = { name = "om-oidc", key = "secret" }
    base_url          = "https://om.olf.localhost"
    ca_configmap_name = "olf-ca"
  }
}

run "fernet_key_job_runs_restricted" {
  command = plan

  assert {
    condition = (
      kubernetes_job_v1.fernet_key.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
      && tonumber(kubernetes_job_v1.fernet_key.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
      && kubernetes_job_v1.fernet_key.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
      && kubernetes_job_v1.fernet_key.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
      && kubernetes_job_v1.fernet_key.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
      && contains(kubernetes_job_v1.fernet_key.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      && [for env in kubernetes_job_v1.fernet_key.spec[0].template[0].spec[0].container[0].env : env.value if env.name == "HOME"] == ["/tmp"]
    )
    error_message = "the fernet-key Job must run non-root with seccomp, no escalation, every capability dropped and a writable HOME"
  }
}

run "server_and_opensearch_values_are_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for pair in [
        [yamldecode(helm_release.openmetadata.values[0]).securityContext, 65532],
        [yamldecode(helm_release.openmetadata.values[2]).preMigrateInitContainers[0].securityContext, 65532],
        [yamldecode(helm_release.openmetadata_deps.values[0]).opensearch.securityContext, 1000],
        ] : (
        pair[0].runAsNonRoot == true
        && pair[0].runAsUser == pair[1]
        && pair[0].allowPrivilegeEscalation == false
        && contains(pair[0].capabilities.drop, "ALL")
      )
    ])
    error_message = "the server and its init containers must run as its image's uid 65532, OpenSearch as 1000, without escalation or capabilities"
  }

  assert {
    condition = (
      yamldecode(helm_release.openmetadata.values[0]).podSecurityContext.seccompProfile.type == "RuntimeDefault"
      && yamldecode(helm_release.openmetadata_deps.values[0]).opensearch.podSecurityContext.seccompProfile.type == "RuntimeDefault"
    )
    error_message = "the server and OpenSearch pods must use RuntimeDefault seccomp"
  }
}

# A mocked plan cannot show the provider planning the installed release's version, so assert that it cannot.
run "a_chart_archive_still_configures_the_release_version" {
  command = plan

  variables {
    chart_package_path = "/charts/openmetadata.tgz"
    chart_version      = "9.9.9"
  }

  assert {
    condition     = helm_release.openmetadata.version == "9.9.9"
    error_message = "a release with upgrade_install must configure its version, or a chart upgrade fails to apply"
  }
}
