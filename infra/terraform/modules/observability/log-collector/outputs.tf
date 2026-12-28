output "probe_url" {
  description = "Base URL of the spool probes, one A record per collector pod; null without a probe image."
  value       = local.probe_enabled ? "http://${var.release_name}-probe.${var.namespace}.svc:${local.probe_port}" : null
}

output "daemon_set" {
  description = "The collector DaemonSet as <namespace>/<name>, whose wanted pod count the platform API reads; null without a probe image."
  value       = local.probe_enabled ? "${var.namespace}/${var.release_name}" : null
}
