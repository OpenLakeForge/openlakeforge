locals {
  labels = {
    "app.kubernetes.io/name"       = "seaweedfs"
    "app.kubernetes.io/managed-by" = "terraform"
    "openlakeforge.io/component"   = "storage"
  }

  chart      = var.chart_package_path != null ? var.chart_package_path : "seaweedfs"
  repository = var.chart_package_path != null ? null : var.chart_repository
  version    = var.chart_package_path != null ? null : var.chart_version

  base_values = yamldecode(file(var.base_values_file))
  # One row per size, shared with `olf` (its expansion check reads the same file).
  object_store = yamldecode(file(var.storage_sizes_file)).sizes[var.storage_size].object_store

  # Only a named class is set, so a null one leaves the chart's own default and every rendered value as before.
  storage_class = var.storage_class_name == null ? {} : { storageClass = var.storage_class_name }

  s3_service_name     = "${var.release_name}-s3"
  master_service_name = "${var.release_name}-master"
  filer_service_name  = "${var.release_name}-filer-client"
  bucket_job_annotations = {
    "openlakeforge.io/seaweedfs-release-revision" = tostring(helm_release.seaweedfs.metadata.revision)
  }

  # `fs.configure -ttl` in 4.54 takes a count of 1 to 255 and a unit of m, h, d, w, M (30 days) or y (365 days)
  # (weed/shell/command_fs_configure.go, weed/storage/needle/volume_ttl.go). Up to 255 days stays in days. Above
  # that, the TTL is the shortest one of whole weeks, months or years that is at least the asked days, the larger
  # unit on a tie: exact when the days divide (365 is 1y), otherwise rounded up, never down (256 days is 37w, 259).
  retention_days = var.object_retention == null ? {} : var.object_retention.days_by_prefix
  retention_ttl_candidates = {
    for prefix, days in local.retention_days : prefix => [
      for unit in [{ suffix = "y", days = 365 }, { suffix = "M", days = 30 }, { suffix = "w", days = 7 }] : {
        ttl  = "${ceil(days / unit.days)}${unit.suffix}"
        days = ceil(days / unit.days) * unit.days
      } if ceil(days / unit.days) <= 255
    ]
  }
  retention_ttls = {
    for prefix, days in local.retention_days : prefix => (
      days <= 255 ? "${days}d" :
      [for c in local.retention_ttl_candidates[prefix] : c.ttl if c.days == min([for o in local.retention_ttl_candidates[prefix] : o.days]...)][0]
    )
  }
}

resource "helm_release" "seaweedfs" {
  name       = var.release_name
  repository = local.repository
  chart      = local.chart
  version    = local.version
  namespace  = var.namespace

  wait    = true
  timeout = 900

  values = concat([
    file(var.base_values_file),
    yamlencode({
      image = {
        tag = var.image_tag
      }

      master = { data = merge({ size = local.object_store.master }, local.storage_class) }
      filer  = { data = merge({ size = local.object_store.filer }, local.storage_class) }
      # Helm replaces a list rather than merging it, so each entry is the base file's with the sized fields added.
      volume = {
        dataDirs = [
          for dir in local.base_values.volume.dataDirs : merge(dir, local.storage_class, {
            size       = local.object_store.volume
            maxVolumes = local.object_store.max_volumes
          })
        ]
      }

      s3 = {
        port                 = var.s3_port
        domainName           = "${var.namespace}.svc.cluster.local"
        createBuckets        = []
        enableAuth           = true
        existingConfigSecret = local.auth_secret_name
      }
    }),
    ], var.pod_security_restricted ? [] : [
    # The base file is restricted (#1727). Elsewhere the pods keep running as root: an upgraded 0.7 stack's PVCs hold
    # root-owned files that uid 1000 cannot open, and local-path volumes do not apply fsGroup.
    yamlencode({
      for component in ["master", "volume", "filer", "s3"] : component => {
        podSecurityContext       = { enabled = false }
        containerSecurityContext = { enabled = false }
      }
    }),
  ])

  depends_on = [module.credentials]
}

resource "kubernetes_service_v1" "bucket_virtual_host" {
  for_each = toset(var.bucket_names)

  metadata {
    name      = each.key
    namespace = var.namespace
    labels = merge(local.labels, {
      "openlakeforge.io/service-role" = "s3-bucket-virtual-host"
    })
  }

  spec {
    type = "ClusterIP"

    selector = {
      "app.kubernetes.io/component" = "s3"
      "app.kubernetes.io/instance"  = var.release_name
      "app.kubernetes.io/name"      = "seaweedfs"
    }

    port {
      name        = "swfs-s3"
      port        = var.s3_port
      target_port = var.s3_port
      protocol    = "TCP"
    }
  }

  depends_on = [
    helm_release.seaweedfs,
  ]
}

resource "kubernetes_job_v1" "bucket" {
  for_each = toset(var.bucket_names)

  metadata {
    name      = "seaweedfs-bucket-${each.key}-${helm_release.seaweedfs.metadata.revision}"
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        labels = merge(local.labels, {
          "openlakeforge.io/job"       = "bucket-bootstrap"
          "openlakeforge.io/readiness" = "required"
        })
        annotations = local.bucket_job_annotations
      }

      spec {
        restart_policy = "Never"

        # Pod Security restricted (#1727): the image USER is the name `seaweed` (uid/gid 1000), so the kubelet needs the number.
        security_context {
          run_as_non_root = true
          run_as_user     = 1000
          run_as_group    = 1000
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }

        container {
          name  = "create-bucket"
          image = "chrislusf/seaweedfs:${var.image_tag}"

          command = ["/bin/sh", "-ec"]
          args = [<<-SCRIPT
            set -eu

            wait_for_service() {
              url="$1"
              attempt=1
              while [ "$attempt" -le 60 ]; do
                if wget -q --spider "$url" >/dev/null 2>&1; then
                  return 0
                fi
                sleep 5
                attempt=$((attempt + 1))
              done
              echo "Service at $url did not become ready" >&2
              exit 1
            }

            wait_for_service "http://${local.master_service_name}:9333/cluster/status"
            wait_for_service "http://${local.filer_service_name}:8888/"

            export WEED_CLUSTER_DEFAULT=sw
            export WEED_CLUSTER_SW_MASTER="${local.master_service_name}:9333"
            export WEED_CLUSTER_SW_FILER="${local.filer_service_name}:8888"

            bucket_list="$(echo 's3.bucket.list' | /usr/bin/weed shell)"
            if echo "$bucket_list" | awk '{print $1}' | grep -Fxq "${each.key}"; then
              echo "Bucket '${each.key}' already exists."
            else
              echo "Creating bucket '${each.key}'."
              echo 's3.bucket.create --name ${each.key}' | /usr/bin/weed shell
            fi
          SCRIPT
          ]

          security_context {
            run_as_non_root            = true
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
          }

          resources {
            requests = {
              cpu    = "10m"
              memory = "64Mi"
            }
            limits = {
              memory = "128Mi"
            }
          }
        }
      }
    }
  }

  wait_for_completion = true

  timeouts {
    create = "5m"
    update = "5m"
  }

  depends_on = [
    helm_release.seaweedfs,
  ]
}

# A filer path rule gives every object written under the prefix a TTL, and the
# filer stops serving it when that passes. SeaweedFS 4.48 does this for
# `fs.configure -ttl` and not for a lifecycle rule put through the S3 API
# (checked: the rule round-trips, but no path rule exists and nothing expires).
resource "kubernetes_job_v1" "object_retention" {
  count = var.object_retention == null ? 0 : 1

  metadata {
    name      = "seaweedfs-retention-${substr(sha1(jsonencode(var.object_retention)), 0, 8)}-${helm_release.seaweedfs.metadata.revision}"
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    backoff_limit = 3

    template {
      metadata {
        # The bucket Job's identity: both are one-shot `weed shell` Jobs of this module that configure the ops
        # bucket through the master and filer, so the F17 flow that admits one admits the other, and no new reach.
        labels = merge(local.labels, {
          "openlakeforge.io/job"       = "bucket-bootstrap"
          "openlakeforge.io/readiness" = "required"
        })
        annotations = local.bucket_job_annotations
      }

      spec {
        restart_policy = "Never"

        # Pod Security restricted (#1727): the image USER is the name `seaweed` (uid/gid 1000), so the kubelet needs the number.
        security_context {
          run_as_non_root = true
          run_as_user     = 1000
          run_as_group    = 1000
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }

        container {
          name  = "set-retention"
          image = "chrislusf/seaweedfs:${var.image_tag}"

          command = ["/bin/sh", "-ec"]
          args = [<<-SCRIPT
            set -eu

            wait_for_service() {
              url="$1"
              attempt=1
              while [ "$attempt" -le 60 ]; do
                if wget -q --spider "$url" >/dev/null 2>&1; then
                  return 0
                fi
                sleep 5
                attempt=$((attempt + 1))
              done
              echo "Service at $url did not become ready" >&2
              exit 1
            }

            wait_for_service "http://${local.master_service_name}:9333/cluster/status"
            wait_for_service "http://${local.filer_service_name}:8888/"

            export WEED_CLUSTER_DEFAULT=sw
            export WEED_CLUSTER_SW_MASTER="${local.master_service_name}:9333"
            export WEED_CLUSTER_SW_FILER="${local.filer_service_name}:8888"

            %{for prefix, ttl in local.retention_ttls~}
            echo 'fs.configure -locationPrefix=/buckets/${var.object_retention.bucket}/${prefix} -ttl=${ttl} -apply' | /usr/bin/weed shell
            %{endfor~}

            # A rule that was only accepted is not enough: it must be in the filer's configuration.
            rules="$(echo 'fs.configure' | /usr/bin/weed shell | tr -d ' \n')"
            %{for prefix, ttl in local.retention_ttls~}
            case "$rules" in
              *'"locationPrefix":"/buckets/${var.object_retention.bucket}/${prefix}","collection":"","replication":"","ttl":"${ttl}"'*) ;;
              *) echo "No ${ttl} retention rule for ${prefix}" >&2; exit 1 ;;
            esac
            %{endfor~}
          SCRIPT
          ]

          security_context {
            run_as_non_root            = true
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
          }

          resources {
            requests = {
              cpu    = "10m"
              memory = "64Mi"
            }
            limits = {
              memory = "128Mi"
            }
          }
        }
      }
    }
  }

  wait_for_completion = true

  timeouts {
    create = "5m"
    update = "5m"
  }

  depends_on = [
    kubernetes_job_v1.bucket,
  ]
}

# A writer killed during a multipart upload leaves its parts, which are not objects yet, so snapshot expiry and
# orphan cleanup never see them. A TTL on `.uploads/` is no substitute: a completed object can still use the parts'
# chunks. An S3 lifecycle rule needs SeaweedFS's worker, which is not deployed.
resource "kubernetes_cron_job_v1" "upload_cleanup" {
  metadata {
    name      = "seaweedfs-upload-cleanup"
    namespace = var.namespace
    labels    = local.labels
  }

  spec {
    schedule                      = "17 3 * * *"
    concurrency_policy            = "Forbid"
    successful_jobs_history_limit = 1
    failed_jobs_history_limit     = 1

    job_template {
      metadata {
        labels = local.labels
      }

      spec {
        backoff_limit = 3
        # With Forbid, a hung run would otherwise hold off every later one.
        active_deadline_seconds = 900

        template {
          metadata {
            # No readiness label: a failed night must not make the platform unhealthy. The job label is the bucket
            # Job's, so the F17 flow admits these pods.
            labels = merge(local.labels, {
              "openlakeforge.io/job" = "bucket-bootstrap"
            })
            annotations = local.bucket_job_annotations
          }

          spec {
            restart_policy                  = "Never"
            automount_service_account_token = false

            # Pod Security restricted (#1727): the image USER is the name `seaweed` (uid/gid 1000), so the kubelet needs the number.
            security_context {
              run_as_non_root = true
              run_as_user     = 1000
              run_as_group    = 1000
              seccomp_profile {
                type = "RuntimeDefault"
              }
            }

            container {
              name  = "clean-uploads"
              image = "chrislusf/seaweedfs:${var.image_tag}"

              command = ["/bin/sh", "-ec"]
              args = [<<-SCRIPT
                set -eu

                wait_for_service() {
                  url="$1"
                  attempt=1
                  while [ "$attempt" -le 60 ]; do
                    if wget -q --spider "$url" >/dev/null 2>&1; then
                      return 0
                    fi
                    sleep 5
                    attempt=$((attempt + 1))
                  done
                  echo "Service at $url did not become ready" >&2
                  exit 1
                }

                wait_for_service "http://${local.master_service_name}:9333/cluster/status"
                wait_for_service "http://${local.filer_service_name}:8888/"

                export WEED_CLUSTER_DEFAULT=sw
                export WEED_CLUSTER_SW_MASTER="${local.master_service_name}:9333"
                export WEED_CLUSTER_SW_FILER="${local.filer_service_name}:8888"

                out="$(echo 's3.clean.uploads -timeAgo=168h' | /usr/bin/weed shell 2>&1)" || { echo "$out"; exit 1; }
                echo "$out"
                # The command exits 0 when a bucket's cleanup fails or an upload is skipped: it only prints it.
                if echo "$out" | grep -qE '^(failed cleanup|skip )'; then
                  exit 1
                fi
              SCRIPT
              ]

              security_context {
                run_as_non_root            = true
                allow_privilege_escalation = false
                capabilities {
                  drop = ["ALL"]
                }
              }

              resources {
                requests = {
                  cpu    = "10m"
                  memory = "64Mi"
                }
                limits = {
                  memory = "128Mi"
                }
              }
            }
          }
        }
      }
    }
  }

  depends_on = [
    helm_release.seaweedfs,
  ]
}
