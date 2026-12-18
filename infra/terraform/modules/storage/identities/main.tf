# The identities of docs/reference/storage-identities.md as data: no provider and no resource, so the Scaleway and
# OVHcloud store modules read the same rows and translate each into their own policy language. A row is one identity,
# the Secret that receives its key, the namespaces that Secret lands in and its grants. A grant is a bucket, a key
# prefix and the verbs on it: `Read` and `Write` act on the objects under the prefix, `List` on the bucket's listing
# narrowed to the prefix. A prefix ends in `/` (variable validation), so it never reaches a sibling, or is "" for the
# whole bucket; the one exception is the key of an ACTIVE.json pointer, which names the object itself. A row's
# `workload` is the pod that holds its key: the platform API's container mounts all five of its keys, so a store whose
# policy language runs short (Scaleway, #1947) may let them share the widest grant without widening that pod's reach.
locals {
  all_verbs = ["Read", "Write", "List"]

  platform_namespaces = distinct(concat([var.namespace], var.workload_namespaces))

  rows = concat(
    # The page's `Admin` is object access to every bucket here, so a store reads `admin` to add what its own
    # provider needs on top (OVHcloud adds bucket creation). The grants say what the key may do to objects.
    [{
      name       = "openlakeforge-platform"
      workload   = "openlakeforge-platform"
      secret     = var.credentials_secret_name
      namespaces = local.platform_namespaces
      admin      = true
      grants     = [for bucket in var.bucket_names : { bucket = bucket, prefix = "", verbs = local.all_verbs }]
    }],
    # A stage's namespaces are built with a `for` so they stay a tuple like the other rows' `[namespace]`, which the
    # store tests compare them with.
    [for stage, binding in var.stage_credentials : {
      name       = "openlakeforge-${stage}"
      workload   = "openlakeforge-${stage}"
      secret     = binding.credentials_secret_name
      namespaces = [for namespace in distinct(concat([binding.namespace], binding.extra_namespaces)) : namespace]
      admin      = false
      # Bronze/Silver/Gold are stage-exclusive buckets. The ops bucket is shared by every stage's activation
      # artifacts, so the grant stops at the stage's own prefix; the trailing slash keeps `dev` from reaching `dev2`.
      grants = concat(
        [for bucket in [binding.bronze_bucket_name, binding.silver_bucket_name, binding.gold_bucket_name] : { bucket = bucket, prefix = "", verbs = local.all_verbs }],
        [{ bucket = binding.ops_bucket_name, prefix = "activations/${stage}/", verbs = local.all_verbs }],
      )
    }],
    var.log_reader_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-logs"
      workload   = "openlakeforge-platform-api"
      secret     = var.log_reader_credentials.credentials_secret_name
      namespaces = [var.log_reader_credentials.namespace]
      admin      = false
      grants     = [for prefix in var.log_reader_credentials.prefixes : { bucket = var.log_reader_credentials.ops_bucket_name, prefix = prefix, verbs = ["Read", "List"] }]
    }],
    [for stage, reader in var.quality_reader_credentials : {
      name       = "openlakeforge-platform-api-quality-${stage}"
      workload   = "openlakeforge-platform-api"
      secret     = reader.credentials_secret_name
      namespaces = [reader.namespace]
      admin      = false
      grants     = [{ bucket = reader.ops_bucket_name, prefix = "activations/${stage}/run-artifacts/quality/", verbs = ["Read", "List"] }]
    }],
    [for stage, writer in var.quality_sync_credentials : {
      name       = "openlakeforge-quality-sync-${stage}"
      workload   = "openlakeforge-quality-sync-${stage}"
      secret     = writer.credentials_secret_name
      namespaces = [writer.namespace]
      admin      = false
      grants = [
        { bucket = writer.ops_bucket_name, prefix = "activations/${stage}/run-artifacts/quality/", verbs = ["Read", "List"] },
        { bucket = writer.ops_bucket_name, prefix = "activations/${stage}/quality-sync/", verbs = local.all_verbs },
      ]
    }],
    var.alert_state_reader_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-alerts"
      workload   = "openlakeforge-platform-api"
      secret     = var.alert_state_reader_credentials.credentials_secret_name
      namespaces = [var.alert_state_reader_credentials.namespace]
      admin      = false
      grants     = [{ bucket = var.alert_state_reader_credentials.ops_bucket_name, prefix = var.alert_state_reader_credentials.prefix, verbs = ["Read", "List"] }]
    }],
    var.audit_writer_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-audit"
      workload   = "openlakeforge-platform-api"
      secret     = var.audit_writer_credentials.credentials_secret_name
      namespaces = [var.audit_writer_credentials.namespace]
      admin      = false
      grants     = [{ bucket = var.audit_writer_credentials.ops_bucket_name, prefix = var.audit_writer_credentials.prefix, verbs = ["Write"] }]
    }],
    var.log_collector_credentials == null ? [] : [{
      name       = "openlakeforge-log-collector"
      workload   = "openlakeforge-log-collector"
      secret     = var.log_collector_credentials.credentials_secret_name
      namespaces = [var.log_collector_credentials.namespace]
      admin      = false
      grants     = [for prefix in var.log_collector_credentials.prefixes : { bucket = var.log_collector_credentials.ops_bucket_name, prefix = prefix, verbs = ["Write"] }]
    }],
    var.files_credentials == null ? [] : [{
      name       = "openlakeforge-platform-api-files"
      workload   = "openlakeforge-platform-api"
      secret     = var.files_credentials.credentials_secret_name
      namespaces = [var.files_credentials.namespace]
      admin      = false
      grants     = [for bucket in var.files_credentials.bucket_names : { bucket = bucket, prefix = "", verbs = local.all_verbs }]
    }],
    var.alerts_credentials == null ? [] : [{
      name       = "openlakeforge-alerts"
      workload   = "openlakeforge-alerts"
      secret     = var.alerts_credentials.credentials_secret_name
      namespaces = [var.alerts_credentials.namespace]
      admin      = false
      grants = concat(
        [{ bucket = var.alerts_credentials.ops_bucket_name, prefix = var.alerts_credentials.prefix, verbs = local.all_verbs }],
        [for prefix in var.alerts_credentials.quality_prefixes : { bucket = var.alerts_credentials.ops_bucket_name, prefix = prefix, verbs = ["Read", "List"] }],
        # The alert policy (ADR 0023, decision 10): each stage's pointer and activation records and the frozen
        # revisions, Read only. The ACTIVE.json prefix has no trailing slash so the `*` matches the object itself.
        flatten([
          for stage in var.alerts_credentials.policy_stages : [
            { bucket = var.alerts_credentials.ops_bucket_name, prefix = "activations/${stage}/ACTIVE.json", verbs = ["Read"] },
            { bucket = var.alerts_credentials.ops_bucket_name, prefix = "activations/${stage}/revisions/", verbs = ["Read"] },
          ]
        ]),
        length(var.alerts_credentials.policy_stages) == 0 ? [] : [{ bucket = var.alerts_credentials.ops_bucket_name, prefix = "project/revisions/", verbs = ["Read"] }],
      )
    }],
  )
}
