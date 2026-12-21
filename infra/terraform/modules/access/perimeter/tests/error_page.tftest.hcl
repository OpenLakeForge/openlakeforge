# The access-denied page links back to the portal only when there is one.

mock_provider "kubernetes" {}

variables {
  namespace     = "olf-system"
  base_domain   = "olf.localhost"
  callback_host = "oauth2.olf.localhost"
  identity_roles = {
    precedence = ["platform-admin", "data-engineer", "viewer"]
    grants     = { orchestration = { "platform-admin" = "a", "data-engineer" = "b" } }
  }
  role_mapping      = { "platform-admin" = ["g1"], "data-engineer" = ["g2"], viewer = ["g3"] }
  role_claim        = "groups"
  issuer_url        = "http://auth.olf.localhost"
  client_id         = "perimeter"
  cli_client_id     = "olf-cli"
  client_secret_ref = { name = "s", key = "k" }
  protected_refs    = ["stage/dev/orchestration"]
}

run "portal_url_adds_the_return_link" {
  command = plan

  variables {
    portal_url = "http://olf.localhost"
  }

  assert {
    condition     = strcontains(kubernetes_config_map_v1.templates.data["error.html"], "<a href=\"http://olf.localhost\">Return to the portal</a>")
    error_message = "a portal URL must add the Return to the portal link"
  }
}

run "no_portal_url_drops_only_the_link" {
  command = plan

  assert {
    condition = (
      !strcontains(kubernetes_config_map_v1.templates.data["error.html"], "Return to the portal")
      && strcontains(kubernetes_config_map_v1.templates.data["error.html"], "Access is role-restricted")
    )
    error_message = "without a portal the page must lose the link and keep the rest"
  }
}
