# OVHcloud Object Storage behind the object-store seam: the same ten outputs as modules/storage/seaweedfs.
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

  # Each bucket's S3 lifecycle configuration, which the Job sets.
  lifecycle_configurations = {
    for bucket in var.bucket_names : bucket => {
      Rules = concat(
        # A killed writer's unfinished upload is billed until aborted. The empty prefix removes no object.
        [{
          ID                             = "abort-unfinished-uploads"
          Status                         = "Enabled"
          Filter                         = { Prefix = "" }
          AbortIncompleteMultipartUpload = { DaysAfterInitiation = 7 }
        }],
        [
          for prefix, days in(try(var.object_retention.bucket, null) == bucket ? var.object_retention.days_by_prefix : {}) : {
            ID         = "expire-${prefix}"
            Status     = "Enabled"
            Filter     = { Prefix = prefix }
            Expiration = { Days = days }
          }
        ],
      )
    }
  }
}
