output "probe_url" {
  description = "Base URL of the spool probes, one A record per collector pod; null without a probe image."
  value       = local.probe_enabled ? "http://${var.release_name}-probe.${var.namespace}.svc:${local.probe_port}" : null
}
