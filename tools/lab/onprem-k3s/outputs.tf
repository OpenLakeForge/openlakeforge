output "operator_public_ip" {
  description = "Public address of the operator VM, the only host reachable from outside."
  value       = [for a in ovh_cloud_project_instance.operator.addresses : a.ip if a.version == 4 && !startswith(a.ip, "10.")][0]
}

output "node_private_ips" {
  description = "Private addresses of the three cluster nodes."
  value       = local.node_ips
}

output "node_instance_ids" {
  description = "Instance ids of the nodes, for the node-loss drill (ovhcloud cloud instance stop <id>)."
  value       = ovh_cloud_project_instance.node[*].id
}

output "profile_name" {
  description = "Use as metadata.name of the deployment profile: the buckets are named after it."
  value       = local.profile_name
}

output "s3_endpoint" {
  description = "S3 endpoint of the buckets."
  value       = "https://s3.${lower(var.storage_region)}.io.cloud.ovh.net"
}

output "state_bucket" {
  description = "Versioned bucket for the platform Terraform state (spec.state.backend: s3)."
  value       = ovh_cloud_project_storage.lab["state"].name
}

output "s3_access_key_id" {
  description = "Access key id of the Object Storage user."
  value       = ovh_cloud_project_user_s3_credential.s3.access_key_id
  sensitive   = true
}

output "s3_secret_access_key" {
  description = "Secret access key of the Object Storage user."
  value       = ovh_cloud_project_user_s3_credential.s3.secret_access_key
  sensitive   = true
}
