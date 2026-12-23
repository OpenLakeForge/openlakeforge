# spec.storage.storage_class (#1729): a named class reaches the master, filer and volume claims, and none leaves the
# rendered values exactly as before.

variable "network_flows_file" {
  type    = string
  default = "../../../../../release/network-flows.yaml"
}

mock_provider "helm" {}
mock_provider "kubernetes" {}

variables {
  identities = run.identities

  namespace               = "olf-system"
  base_values_file        = "tests/values.yaml"
  storage_sizes_file      = "tests/sizes.yaml"
  bucket_names            = ["ops"]
  region                  = "us-east-1"
  credentials_secret_name = "seaweedfs-s3-creds"
}

# The root hands the store what the identities module returns, so each file computes it the same way first.
run "identities" {
  command = plan

  module {
    source = "../identities"
  }
}

run "no_class_sets_no_storage_class" {
  command = plan

  assert {
    condition = (
      !can(yamldecode(helm_release.seaweedfs.values[1]).master.data.storageClass)
      && !can(yamldecode(helm_release.seaweedfs.values[1]).filer.data.storageClass)
      && !can(yamldecode(helm_release.seaweedfs.values[1]).volume.dataDirs[0].storageClass)
    )
    error_message = "with a null class no claim names one, so the cluster default applies as today"
  }
}

run "a_named_class_reaches_master_filer_and_volume" {
  command = plan

  variables {
    storage_class_name = "olf-test"
  }

  assert {
    condition = (
      yamldecode(helm_release.seaweedfs.values[1]).master.data.storageClass == "olf-test"
      && yamldecode(helm_release.seaweedfs.values[1]).filer.data.storageClass == "olf-test"
      && yamldecode(helm_release.seaweedfs.values[1]).volume.dataDirs[0].storageClass == "olf-test"
      && yamldecode(helm_release.seaweedfs.values[1]).volume.dataDirs[0].type == "persistentVolumeClaim"
    )
    error_message = "the chart's master, filer and volume claim templates all take the named class"
  }
}
