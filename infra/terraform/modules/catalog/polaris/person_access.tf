# People's Dex tokens (ADR 0019 D7, D13). Polaris authenticates `mixed`:
# its own tokens first, so every workload keeps its credentials and does not
# depend on the issuer, then Dex's. Every person's token names one shared
# principal, the Dex connector id; the token's groups decide which of its
# principal roles are active.
locals {
  person_access_enabled = var.person_access != null

  # An empty role set makes Polaris activate every role, so the connector id maps to olf-signed-in (ADR 0019 D7).
  # Claims match through character classes: the chart's properties file drops backslashes, so `\Q...\E`
  # matches nothing (variables.tf rejects the four characters a class cannot hold).
  person_claim_regex = {
    for claim in distinct(concat(flatten(values(try(var.person_access.role_mapping, {}))), compact([try(var.person_access.principal_name, "")]))) :
    claim => "^${join("", [for ch in split("", claim) : can(regex("^[A-Za-z0-9_:-]$", ch)) ? ch : "[${ch}]"])}$"
  }
  person_role_mappings = concat(
    flatten([
      for role, claims in try(var.person_access.role_mapping, {}) : [
        for claim in claims : { regex = local.person_claim_regex[claim], replacement = "PRINCIPAL_ROLE:olf-${role}" }
      ] if contains(keys(try(var.person_access.data_access, {})), role)
    ]),
    [for name in compact([try(var.person_access.principal_name, "")]) : { regex = local.person_claim_regex[name], replacement = "PRINCIPAL_ROLE:olf-signed-in" }],
  )

  person_values = !local.person_access_enabled ? [] : [yamlencode({
    authentication = { type = "mixed" }
    oidc = {
      authServeUrl    = var.person_access.internal_url
      client          = { id = var.person_access.client_id }
      principalMapper = { nameClaimPath = "federated_claims/connector_id" }
      principalRolesMapper = {
        rolesClaimPath = "groups,federated_claims/connector_id"
        filter         = "^(${join("|", [for mapping in local.person_role_mappings : trimsuffix(trimprefix(mapping.regex, "^"), "$")])})$"
        mappings       = local.person_role_mappings
      }
    }
    advancedConfig = {
      "quarkus.oidc.application-type"  = "service"
      "quarkus.oidc.discovery-enabled" = false
      "quarkus.oidc.jwks-path"         = "keys"
      "quarkus.oidc.token.issuer"      = var.person_access.issuer_url
      "quarkus.oidc.token.audience"    = var.person_access.client_id
    }
  })]
}
