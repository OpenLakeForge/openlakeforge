# Prometheus and kube-state-metrics pass Pod Security `restricted` (#1727). The provider sends run_as_non_root = false
# when a container's security_context omits it, which overrides the pod's true, so each container sets it itself.

mock_provider "kubernetes" {}

variables {
  namespace        = "olf-system"
  retention_days   = 7
  volume_size      = "4Gi"
  retention_size   = "3GB"
  stage_namespaces = { dev = "olf-dev" }
  trino_targets    = { dev = "trino.olf-dev.svc:8080" }
  object_store_targets = {
    master = "seaweedfs-master.olf-system.svc:9327"
    volume = "seaweedfs-volume.olf-system.svc:9327"
    filer  = "seaweedfs-filer.olf-system.svc:9327"
    s3     = "seaweedfs-s3.olf-system.svc:9327"
  }
  bucket_stages = { olf-dev-bronze = "dev" }
}

run "containers_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for deployment in [kubernetes_deployment_v1.prometheus, kubernetes_deployment_v1.kube_state_metrics] : (
        deployment.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
        && tonumber(deployment.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
        && deployment.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
        && deployment.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
        && deployment.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
        && contains(deployment.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      )
    ])
    error_message = "Prometheus and kube-state-metrics must run non-root with seccomp, no escalation and every capability dropped"
  }
}
