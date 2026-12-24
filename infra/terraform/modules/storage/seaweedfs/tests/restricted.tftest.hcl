# SeaweedFS and its Jobs pass Pod Security `restricted` (#1727): the base values give master, volume, filer and the S3
# gateway a non-root uid with seccomp and no privileges (the chart applies a context only when `enabled` is true), and
# the bucket, retention and credentials Jobs run non-root too.

# The flow table the admission check reads, as in object_retention.tftest.hcl.
variable "network_flows_file" {
  type    = string
  default = "../../../../../release/network-flows.yaml"
}

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  identities = run.identities

  namespace = "olf-system"
  # `olf check` runs module tests on a copy under .tmp/, one level deeper than the tree, so look for the file at both depths.
  base_values_file        = fileexists("../../../../infra/helm/values/local/seaweedfs.yaml") ? "../../../../infra/helm/values/local/seaweedfs.yaml" : "../../../../helm/values/local/seaweedfs.yaml"
  storage_sizes_file      = "tests/sizes.yaml"
  bucket_names            = ["ops"]
  region                  = "us-east-1"
  credentials_secret_name = "seaweedfs-s3-creds"
  pod_security_restricted = true
  object_retention = {
    bucket         = "ops"
    days_by_prefix = { "platform/logs/v2/" = 30 }
  }
}

# The root hands the store what the identities module returns, so each file computes it the same way first.
run "identities" {
  command = plan

  module {
    source = "../identities"
  }
}

run "chart_components_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for component in ["master", "volume", "filer", "s3"] : (
        yamldecode(helm_release.seaweedfs.values[0])[component].podSecurityContext.enabled == true
        && yamldecode(helm_release.seaweedfs.values[0])[component].podSecurityContext.runAsNonRoot == true
        && yamldecode(helm_release.seaweedfs.values[0])[component].podSecurityContext.runAsUser == 1000
        && yamldecode(helm_release.seaweedfs.values[0])[component].podSecurityContext.seccompProfile.type == "RuntimeDefault"
        && yamldecode(helm_release.seaweedfs.values[0])[component].containerSecurityContext.enabled == true
        && yamldecode(helm_release.seaweedfs.values[0])[component].containerSecurityContext.allowPrivilegeEscalation == false
        && yamldecode(helm_release.seaweedfs.values[0])[component].containerSecurityContext.capabilities.drop == ["ALL"]
      )
    ])
    error_message = "every SeaweedFS component must run non-root with seccomp, no escalation and every capability dropped"
  }
}

run "jobs_run_restricted" {
  command = plan

  assert {
    condition = alltrue([
      for job in [kubernetes_job_v1.bucket["ops"], kubernetes_job_v1.object_retention[0], kubernetes_job_v1.credentials] : (
        job.spec[0].template[0].spec[0].security_context[0].run_as_non_root == true
        && tonumber(job.spec[0].template[0].spec[0].security_context[0].run_as_user) > 0
        && job.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault"
        && job.spec[0].template[0].spec[0].container[0].security_context[0].allow_privilege_escalation == false
        && job.spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root == true
        && contains(job.spec[0].template[0].spec[0].container[0].security_context[0].capabilities[0].drop, "ALL")
      )
    ])
    error_message = "the SeaweedFS Jobs must run non-root with seccomp, no escalation and every capability dropped"
  }
}

# Off on-prem, an upgraded stack's data was written by root, so the chart's contexts are switched off again (the
# Jobs stay restricted: they touch no volume).
run "chart_components_keep_root_off_onprem" {
  command = plan

  variables {
    pod_security_restricted = false
  }

  assert {
    condition = length(helm_release.seaweedfs.values) == 3 && alltrue([
      for component in ["master", "volume", "filer", "s3"] : (
        yamldecode(helm_release.seaweedfs.values[2])[component].podSecurityContext.enabled == false
        && yamldecode(helm_release.seaweedfs.values[2])[component].containerSecurityContext.enabled == false
      )
    ])
    error_message = "off on-prem, every SeaweedFS component must keep the image's root user"
  }
}
