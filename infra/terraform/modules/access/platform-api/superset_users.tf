# The platform API's Superset service user, one per stage with Superset
# (ADR 0021, decision 3). One Job in the API's namespace mints every stage's
# password there and copies it into the stage's namespace, where Superset's init
# script creates the user from it. The API's namespace so holds only Secrets this
# module created; the Job's only reach into a stage namespace is that one copy.
locals {
  superset_username     = "olf-platform-api"
  superset_stage_secret = "platform-api-superset"
  superset_sources      = { for stage, namespace in var.superset_service_users : stage => "platform-api-superset-${stage}" }
  superset_users_labels = merge(local.labels, {
    "app.kubernetes.io/managed-by" = "terraform"
    "openlakeforge.io/component"   = "platform-api"
  })

  superset_users_script = templatefile("${path.module}/templates/superset-users.sh.tftpl", {
    namespace     = var.namespace
    username      = local.superset_username
    stage_secret  = local.superset_stage_secret
    stage_secrets = join(" ", [for stage, source in local.superset_sources : "${source}=${var.superset_service_users[stage]}"])
  })
}

# A new stage or script runs the Job again; it keeps every password that exists.
module "superset_users" {
  source = "../../security/secret-job"
  count  = length(var.superset_service_users) == 0 ? 0 : 1

  name           = "${var.release_name}-superset-users"
  namespace      = var.namespace
  image          = var.bootstrap_job_image
  script         = local.superset_users_script
  container_name = "superset-users"
  job_label      = "platform-api-superset-users"
  labels         = local.superset_users_labels
  roles = merge(
    { source = { namespace = var.namespace, secret_names = values(local.superset_sources) } },
    {
      for stage, namespace in var.superset_service_users :
      stage => {
        namespace    = namespace
        secret_names = [local.superset_stage_secret]
        extra_rules = [
          { api_groups = [""], resources = ["secrets"], resource_names = [local.superset_stage_secret], verbs = ["patch"] },
        ]
      }
    },
  )
}

moved {
  from = kubernetes_service_account_v1.superset_users[0]
  to   = module.superset_users[0].kubernetes_service_account_v1.this
}

moved {
  from = kubernetes_job_v1.superset_users[0]
  to   = module.superset_users[0].kubernetes_job_v1.this
}

moved {
  from = kubernetes_role_v1.superset_users_source[0]
  to   = module.superset_users[0].kubernetes_role_v1.this["source"]
}

moved {
  from = kubernetes_role_binding_v1.superset_users_source[0]
  to   = module.superset_users[0].kubernetes_role_binding_v1.this["source"]
}

moved {
  from = kubernetes_role_v1.superset_users_target["dev"]
  to   = module.superset_users[0].kubernetes_role_v1.this["dev"]
}

moved {
  from = kubernetes_role_binding_v1.superset_users_target["dev"]
  to   = module.superset_users[0].kubernetes_role_binding_v1.this["dev"]
}

moved {
  from = kubernetes_role_v1.superset_users_target["uat"]
  to   = module.superset_users[0].kubernetes_role_v1.this["uat"]
}

moved {
  from = kubernetes_role_binding_v1.superset_users_target["uat"]
  to   = module.superset_users[0].kubernetes_role_binding_v1.this["uat"]
}

moved {
  from = kubernetes_role_v1.superset_users_target["prod"]
  to   = module.superset_users[0].kubernetes_role_v1.this["prod"]
}

moved {
  from = kubernetes_role_binding_v1.superset_users_target["prod"]
  to   = module.superset_users[0].kubernetes_role_binding_v1.this["prod"]
}
