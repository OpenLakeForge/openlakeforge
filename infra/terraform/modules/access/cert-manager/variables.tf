variable "namespace" {
  description = "Kubernetes namespace where cert-manager and the local CA Secret live."
  type        = string
}

variable "release_name" {
  description = "Helm release name."
  type        = string
  default     = "cert-manager"
}

variable "chart_repository" {
  description = "cert-manager Helm chart repository."
  type        = string
  default     = "https://charts.jetstack.io"
}

variable "chart_version" {
  description = "cert-manager Helm chart version."
  type        = string
  default     = "v1.21.3"
}

variable "chart_package_path" {
  description = "Optional local cert-manager Helm chart package path. When set, Terraform installs this package instead of downloading from chart_repository."
  type        = string
  default     = null
}

variable "base_values_file" {
  description = "Path to the non-secret base Helm values file."
  type        = string
}

variable "base_domain" {
  description = "Deployment Profile spec.access.base_domain; the probe certificate is issued for probe.<base_domain>."
  type        = string
}

variable "issuer" {
  description = "Route certificate issuer: local-ca (self-signed chain, the local default) or acme (an ACME ClusterIssuer with an HTTP-01 solver on the Traefik ingress class)."
  type        = string
  default     = "local-ca"

  validation {
    condition     = contains(["local-ca", "acme"], var.issuer)
    error_message = "issuer must be local-ca or acme."
  }
}

variable "acme_server" {
  description = "ACME directory URL, for example Let's Encrypt staging or production. Required when issuer is acme."
  type        = string
  default     = null

  validation {
    condition     = var.issuer != "acme" || try(startswith(var.acme_server, "https://"), false)
    error_message = "acme_server must be an https:// URL when issuer is acme."
  }
}

variable "acme_email" {
  description = "Contact email registered with the ACME account. Required when issuer is acme."
  type        = string
  default     = null

  validation {
    condition     = var.issuer != "acme" || can(regex("^[^@\\s]+@[^@\\s]+$", coalesce(var.acme_email, "")))
    error_message = "acme_email must be an email address when issuer is acme."
  }
}

variable "acme_dns01" {
  description = "Solve ACME challenges with DNS-01 through Cloudflare instead of HTTP-01. The Secret (secret_name, secret_key) holds the Cloudflare API token; the operator creates it in `namespace`, and it is only named here."
  type = object({
    provider    = string
    secret_name = string
    secret_key  = string
  })
  default = null

  validation {
    condition     = var.acme_dns01 == null || (var.issuer == "acme" && var.acme_dns01.provider == "cloudflare")
    error_message = "acme_dns01 needs issuer acme and provider cloudflare."
  }
}

variable "ingress_class_name" {
  description = "IngressClass the HTTP-01 solver's temporary Ingress uses: Traefik's."
  type        = string
  default     = "traefik"
}
