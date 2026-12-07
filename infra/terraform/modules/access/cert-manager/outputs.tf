output "cluster_issuer_name" {
  description = "ClusterIssuer that signs route certificates (the local CA, or the ACME issuer), available once it is applied."
  value       = local.issuer_name
  depends_on  = [helm_release.local_ca, helm_release.acme]
}
