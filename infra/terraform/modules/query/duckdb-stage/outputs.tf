output "namespace" {
  description = "The query namespace. Known once it exists, so a policy that names it is created after it."
  value       = kubernetes_namespace_v1.query.metadata[0].name
}

output "gateway_url" {
  description = "The stage's query gateway, over plain HTTP: the Platform API calls it with the key below."
  value       = "http://${kubernetes_service_v1.gateway.metadata[0].name}.${kubernetes_namespace_v1.query.metadata[0].name}.svc.cluster.local:${local.gateway_port}"
}

output "gateway_key_secret_name" {
  description = "The Secret in the shared namespace that holds the gateway's key under `key`, for the Platform API to mount."
  value       = local.gateway_key_shared_secret
}

output "namespace_uid" {
  description = "UID of the query namespace, so a namespace recreated under the same name has the CA published into it again."
  value       = kubernetes_namespace_v1.query.metadata[0].uid
}
