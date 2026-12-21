variable "namespace" {
  description = "Kubernetes namespace of the oauth2-proxy instances, their cookie Secret and the Traefik Service they sit behind."
  type        = string
}

variable "release_name" {
  description = "Name prefix of the Deployments and Services (one per role floor, suffixed with the role)."
  type        = string
  default     = "oauth2-proxy"
}

variable "image" {
  description = "oauth2-proxy image, pinned by digest (release/component-catalog.yaml, oauth2_proxy)."
  type        = string
  default     = "quay.io/oauth2-proxy/oauth2-proxy:v7.15.6@sha256:c3415e8660af553f5e18f5d90db050614c02493c0ac6260ac59442f6d9b12048"
}

variable "bootstrap_job_image" {
  description = "Image with kubectl, used by the Job that creates the cookie secret (release/component-catalog.yaml, k8s_bootstrap)."
  type        = string
  default     = "alpine/k8s:1.31.13@sha256:7a319b15cfc99c9aaa27ec9891d6b4ca24632b795908591c7b0ba89b03549e0a"
}

variable "base_domain" {
  description = "Deployment Profile spec.access.base_domain. The session cookie is set on .<base_domain> so one login covers every route."
  type        = string
}

variable "callback_host" {
  description = "Host that receives every login callback (served by the proxy, not behind it). One host keeps the issuer client to one redirect URI."
  type        = string
}

variable "portal_url" {
  description = "Where the role-restricted page sends the user back to. null (no portal) leaves the link out."
  type        = string
  default     = null
}

variable "scope" {
  description = "OIDC scopes oauth2-proxy requests. An issuer that returns the role claim or a refresh token only on request (Dex) adds them here."
  type        = string
  default     = "openid email profile"
}

variable "login_audience" {
  description = "Client id the session's ID token is issued for, when it is not the proxy's own (Dex trustedPeers, ADR 0014): requested with the audience and federated:id scopes and accepted as an extra audience. Null leaves the token's audience as the proxy's client."
  type        = string
  default     = null
}

variable "route_scheme" {
  description = "http (spec.access.tls none, plain HTTP on *.localhost) or https. Fixes the callback URL and whether the session cookie is Secure."
  type        = string
  default     = "https"
}

variable "internal_url" {
  description = "identity.oidc internal_url: the in-cluster base URL of a deployed issuer, from which keys and codes are fetched (issuer_url stays the token's iss and the login page). Null for an external issuer, reached at issuer_url by discovery."
  type        = string
  default     = null
}

variable "identity_roles" {
  description = "release/identity-roles.yaml: `precedence` (highest role first) and `grants` (route service name to role to in-service role). The only place route grants live."
  type = object({
    precedence = list(string)
    grants     = map(map(string))
  })
}

variable "role_mapping" {
  description = "identity.oidc role_mapping: canonical role to the claim values that carry it."
  type        = map(list(string))
}

variable "role_claim" {
  description = "identity.oidc role_claim: the token claim holding the role values."
  type        = string
}

variable "issuer_url" {
  description = "identity.oidc issuer_url."
  type        = string
}

variable "client_id" {
  description = "identity.oidc clients.perimeter.client_id."
  type        = string
}

variable "cli_client_id" {
  description = "identity.oidc clients.olf-cli.client_id: bearer tokens issued to this public client are accepted."
  type        = string
}

variable "client_secret_ref" {
  description = "identity.oidc clients.perimeter.secret_ref: the Secret and key in `namespace` holding the client secret."
  type = object({
    name = string
    key  = string
  })
}

variable "protected_refs" {
  description = "Contract refs of the routes behind the perimeter. Each needs a grant row in identity_roles, except the portal, which any recognised role may open."
  type        = list(string)
}

variable "path_refs" {
  description = "Refs of ingress-only path routes on a protected route's host, with no contract route of their own (ADR 0019: shared/query_api, Trino's /v1). Each gets the floor of its own grant row in identity_roles; protected_routes in the contract does not list them."
  type        = list(string)
  default     = []
}

variable "github_organization" {
  description = "GitHub organisation named on the sign-in failure page; null when the issuer is not GitHub."
  type        = string
  default     = null
}

variable "trust_forward_header" {
  description = "Whether the forward-auth middleware keeps the X-Forwarded-Proto and -Host it received. True only with spec.access.tls external, where the customer's edge sets them and the web entrypoint trusts that edge alone; false otherwise, so a client cannot choose the scheme the proxy redirects back to."
  type        = bool
  default     = false
}
