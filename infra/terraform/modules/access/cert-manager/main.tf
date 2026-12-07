locals {
  chart      = var.chart_package_path != null ? var.chart_package_path : "cert-manager"
  repository = var.chart_package_path != null ? null : var.chart_repository
  version    = var.chart_package_path != null ? null : var.chart_version
  # Fixed: renaming it would orphan the CA Secret users already trust.
  issuer_name = var.issuer == "acme" ? "acme" : "local-ca"
}

resource "helm_release" "cert_manager" {
  name       = var.release_name
  repository = local.repository
  chart      = local.chart
  version    = local.version
  namespace  = var.namespace

  wait    = true
  timeout = 600

  values = [file(var.base_values_file)]
}

# A release of its own: the issuers are cert-manager CRD kinds, which Helm
# cannot map until the release above has installed the CRDs.
resource "helm_release" "local_ca" {
  count = var.issuer == "local-ca" ? 1 : 0

  name      = "local-ca"
  chart     = "${path.module}/local-ca"
  namespace = var.namespace

  values = [yamlencode({
    issuerName = local.issuer_name
    baseDomain = var.base_domain
  })]

  depends_on = [helm_release.cert_manager]
}

# Keeps a deployed local CA release from being replaced by the count above.
moved {
  from = helm_release.local_ca
  to   = helm_release.local_ca[0]
}

# ACME HTTP-01: cert-manager answers the challenge itself through a temporary
# Ingress on Traefik's class, so no chart, DNS API key or Secret value is
# needed. cert-manager creates the account key Secret named in the issuer.
resource "helm_release" "acme" {
  count = var.issuer == "acme" ? 1 : 0

  name      = "acme-issuer"
  chart     = "${path.module}/acme"
  namespace = var.namespace

  values = [yamlencode({
    issuerName       = local.issuer_name
    server           = var.acme_server
    email            = var.acme_email
    ingressClassName = var.ingress_class_name
  })]

  depends_on = [helm_release.cert_manager]
}
