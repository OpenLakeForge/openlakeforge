# Superset's Redis holds the cache, the Celery queue and query results, and
# the AWS and Azure roots render no NetworkPolicy in front of it, so it
# requires a password. The password is generated in-cluster into the
# credentials Secret, never into values or Terraform state.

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
}

run "redis_requires_the_generated_password" {
  command = plan

  assert {
    condition = anytrue([
      for doc in helm_release.superset.values :
      try(yamldecode(doc).redis.auth.enabled, false)
      && try(yamldecode(doc).redis.auth.existingSecret, "") == "superset-credentials"
      && try(yamldecode(doc).redis.auth.existingSecretPasswordKey, "") == "redis-password"
    ])
    error_message = "Redis must require the password kept in superset-credentials"
  }

  assert {
    condition = anytrue([
      for doc in helm_release.superset.values :
      contains(try(yamldecode(doc).redis.master.args, []), "$(REDIS_PASSWORD)")
    ])
    error_message = "redis-server must be started with the password the subchart puts in REDIS_PASSWORD"
  }

  assert {
    condition     = strcontains(kubernetes_job_v1.credentials.spec[0].template[0].spec[0].container[0].args[0], "redis-password")
    error_message = "the credentials Job must create the redis-password key"
  }
}

run "every_superset_pod_reads_the_password_from_the_secret" {
  command = plan

  assert {
    condition = anytrue(flatten([
      for doc in helm_release.superset.values : [
        for entry in try(yamldecode(doc).extraEnvRaw, []) :
        entry.name == "REDIS_PASSWORD" && try(entry.valueFrom.secretKeyRef.name, "") == "superset-credentials"
        && try(entry.valueFrom.secretKeyRef.key, "") == "redis-password"
      ]
    ]))
    error_message = "the Superset pods must read REDIS_PASSWORD from superset-credentials"
  }
}
