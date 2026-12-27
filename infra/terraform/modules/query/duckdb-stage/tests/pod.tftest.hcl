mock_provider "kubernetes" {}
mock_provider "helm" {}

variables {
  stage               = "dev"
  namespace           = "olf-dev-query"
  profile_name        = "test"
  shared_namespace    = "olf-system"
  gateway_image       = "query-gateway:test"
  bootstrap_job_image = "alpine/k8s:test"
  catalog_url         = "http://polaris.olf-system:8181/api/catalog"
  catalog_name        = "lakehouse_dev"
  ca_configmap_name   = "olf-local-ca"
  issuer_url          = "https://auth.example.test"
  jwks_url            = "http://dex.olf-system:5556/keys"
  audiences           = ["olf-cli"]
  image               = "duckdb-query:test"
  cluster_issuer_name = "local-ca"
  allowed_directories = ["s3://olf-dev-silver/", "http://polaris.olf-system:8181/api/catalog"]
  agent_sandbox = {
    service_account = { name = "agent-sandbox-controller", namespace = "agent-sandbox-system" }
    cluster_roles   = ["agent-sandbox-controller", "agent-sandbox-controller-extensions"]
  }
}

run "the_pod_template_is_released_into_the_query_namespace_with_the_stage_locations" {
  command = plan

  assert {
    condition = (
      helm_release.pod.namespace == "olf-dev-query"
      && yamldecode(helm_release.pod.values[0]).image == "duckdb-query:test"
      && yamldecode(helm_release.pod.values[0]).clusterIssuer == "local-ca"
      && yamldecode(helm_release.pod.values[0]).allowedDirectories == ["s3://olf-dev-silver/", "http://polaris.olf-system:8181/api/catalog"]
    )
    error_message = "the template names the stage's image, issuer and the only locations the pod may read"
  }
}

run "the_small_size_is_256Mi_to_2Gi" {
  command = plan

  assert {
    condition = (
      yamldecode(helm_release.pod.values[0]).memoryRequest == "256Mi"
      && yamldecode(helm_release.pod.values[0]).memoryLimit == "2Gi"
    )
    error_message = "spec.query.size small is a 256Mi request and a 2Gi limit"
  }
}

run "no_issuer_is_refused" {
  command = plan

  variables {
    cluster_issuer_name = null
  }

  expect_failures = [var.cluster_issuer_name]
}

run "no_location_is_refused" {
  command = plan

  variables {
    allowed_directories = []
  }

  expect_failures = [var.allowed_directories]
}
