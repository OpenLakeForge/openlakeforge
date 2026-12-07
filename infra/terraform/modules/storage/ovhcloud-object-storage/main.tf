# OVHcloud Object Storage behind the object-store seam (#1619): the same ten outputs as modules/storage/seaweedfs.
#
# Terraform holds no key and no bucket here. The `ovh` provider would put a key in state, and ADR 0014 keeps a secret
# an adapter generates in the cluster. A create-if-missing Job makes the buckets and one Public Cloud user per
# identity, imports the user's policy, and only then writes its Secret. identities.tf computes who gets which policy;
# this file holds what the Job and the outputs both read.
locals {
  labels = {
    "app.kubernetes.io/name"       = "ovhcloud-object-storage"
    "app.kubernetes.io/managed-by" = "terraform"
    "openlakeforge.io/component"   = "storage"
  }

  endpoint = "https://s3.${var.region}.io.cloud.ovh.net"
}
