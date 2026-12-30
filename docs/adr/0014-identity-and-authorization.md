# ADR 0014: Identity and authorization — canonical roles, issuer and perimeter

| | |
| --- | --- |
| Status | Binding |
| Built | local ✔ (Dex for `issuer: github`, #384; perimeter, #176) · on-prem ✔ (k3d lab) · Scaleway, OVHcloud ✔ (published access) · AWS, Azure: role model only, no issuer or perimeter (#180) |

## Context

A person signs in, and their role decides which services they reach. The
platform runs on providers whose identity systems share nothing, and its team
already lists who works there in a GitHub organisation ([ADR
0018](0018-github-is-the-forge.md)). So the role model, the issuer and the
perimeter are three separate seams, each with its own adapter (ADR 0003).

## Decision

**D1. Canonical OpenLakeForge roles are the only vocabulary, and the role model
is `release/identity-roles.yaml`.** Every provider-specific thing is a mapping
keyed by a canonical role, never the reverse. The file is fixed, not
deployment-configurable, and every root renders it into `shared.identity.roles`
unchanged. Its grants are keyed by the service name the access routes use, and a
grant's value is the in-service role it maps to. No grant means the perimeter
denies, and grants are monotonic, so several held roles equal the highest. An
authenticated person with no recognised role is denied everywhere with a "no
OpenLakeForge role assigned" answer. A grant applies on every enabled stage.
`identity` and `portal` carry no grant; `query_api`, Trino's `/v1` path, is a
grant row with no route of its own, at the `viewer` floor with GitHub sign-in.
`olf` fails closed on roles that are absent, invalid or differ from the release
file ([rules](../architecture/provider-contracts.md#sharedidentity)).
`data_access` is [ADR 0019](0019-data-plane-authorization-deferral.md)'s.
Enforced by: `release/identity-roles.yaml`,
`tools/olf/olf/common/provider_contracts/_v3.py`,
`docs/schema/provider-contracts.schema.json`.

**D2. The issuer is reached only through the `identity.oidc` contract, and the
profile names it as `issuer: github` or `issuer: external`, with no default.**
The contract carries the issuer, its role claim, a `role_mapping` keyed by
canonical role, and exactly four `clients`: `perimeter`, `superset`,
`openmetadata` and the public `olf-cli` ([fields and
rules](../architecture/provider-contracts.md#sharedidentity)). Nothing in it is
issuer-specific: there is no free-form block, a secret is only ever a
`secret_ref`, and `issuer_url` is https except with `tls: none` on
`*.localhost`. `capabilities` let an issuer say what it lacks, so consumers
degrade rather than break. A `spec.identity` block without an issuer is
rejected. `external` deploys no issuer, and the operator provides the client
Secrets. Secrets an adapter generates are created in-cluster, never in Terraform
state, outputs, the contract, logs or CI. A new issuer is [a
checklist](../architecture/identity/identity-perimeter-and-adapter.md#adding-an-issuer-adapter),
not a schema change. Enforced by:
`tools/olf/olf/common/provider_contracts/_v3.py`,
`tools/olf/olf/common/profile.py`.

**D3. Every published route except the login surface sits behind the perimeter,
which enforces the role floor before a request reaches the service.** The floor
is the lowest role holding the service's grant in `release/identity-roles.yaml`.
The protected set is derived, never listed: every route except
`shared/identity`, and `olf` rejects a contract whose `protected_routes`
differs. Exempt, exhaustively: `auth.<base_domain>` and
`oauth2.<base_domain>/oauth2/*`. No session means a redirect for a browser and
401 on an API path, never an HTML login page; a role not permitted gets 403. The
perimeter fails closed: it extends no session it cannot refresh, and with the
proxy down Traefik answers an error, never the service. It protects ingress
only; internal Services are [ADR 0017](0017-local-network-policy-and-rbac.md)'s.
For Dagster it is the only human access control.
[Mechanics](../architecture/identity/identity-perimeter-and-adapter.md#the-perimeter).
Enforced by: `infra/terraform/modules/access/perimeter`, `e2e/_perimeter.py`.

**D4. User and role administration is GitHub organisation and team membership;
OpenLakeForge has no administration seam.** Inviting, re-roling and offboarding
someone are GitHub changes that need no `olf` command and no apply. The first
`platform-admin` is whoever is in the team mapped to it. Only mapped teams
count: being an organisation owner or a repository admin grants nothing. Why
GitHub, and why Dex rather than GitHub OAuth in each service, is [ADR
0018](0018-github-is-the-forge.md)'s. Steps: [manage
members](../guides/identity/manage-members.md). Enforced by: the Dex connector's
`orgs` in `infra/terraform/modules/identity/dex/main.tf`; there is no user
command in `tools/olf/olf/cli.py`.

**D5. Authentication is off only where nothing is published beyond the
operator's machine.** A profile with no `spec.identity` deploys no issuer and no
perimeter. That is allowed on `local` with no `spec.access` or a `*.localhost`
base domain, on `aws` or `azure` with no `spec.access`, and on `scaleway` and
`ovhcloud` with a `*.localhost` base domain, which refuse `spec.identity` (ADR
0013 D9). Every other cloud `spec.access` requires `spec.identity`, and on
`local`, `spec.identity` requires `spec.access`. Superset then signs every
visitor in as its local admin, and `olf` shows OpenMetadata's default admin
login, since it has no anonymous mode. The contract still carries and validates
`shared.identity.roles`, with `implementation: identity.none` on `local` (and
`identity.kubernetes_service_account` on an unpublished `scaleway` or
`ovhcloud`, whose roots emit no `identity.none`) and no issuer fields, and
`shared.access` has no `perimeter`; a consumer treats `identity.none` as
"unauthenticated, local only", and the catalog bootstrap grants its anonymous
role on it (`polaris_bootstrap.py`), which a cloud's Polaris is not set up for.
Enforced by: `tools/olf/olf/common/profile.py`.

**D6. OpenLakeForge roles are never cloud IAM.** Canonical roles govern which
platform services a person uses, identically on every provider; cloud IAM
governs what a workload may call in a cloud API and is the provider roots'.
A workload never holds a canonical role. A person's data access reaches
Polaris catalog roles through `data_access` instead (ADR 0019). Enforced by:
`infra/terraform/environments/*/contracts.tf`, which render the release file
and map no role to IAM.

**D7. The perimeter accepts a bearer token only for the `olf-cli` audience, and
the role floor still decides.** A token is checked for issuer, audience,
signature and expiry, then meets the role floor like a session. A token issued
to any other client gets 401; the perimeter's own client is accepted as well,
which oauth2-proxy cannot exclude. An `external` issuer's bearer token is
accepted only when `role_claim` is `groups`; otherwise it gets 401. With Dex,
`olf-cli` lists `perimeter` in `trustedPeers` and the perimeter requests its
audience (cross-client trust), so Trino, Polaris and the platform API accept it,
and `azp`, not `aud`, names the client that asked.
[Mechanics](../architecture/identity/identity-perimeter-and-adapter.md#the-perimeter).
Enforced by: `infra/terraform/modules/access/perimeter/main.tf`,
`tests/browser_token.tftest.hcl`.

**D8. Identity headers are stripped before the perimeter decides, and only the
platform API's route receives the ID token.** The `olf-strip-identity`
middleware deletes every inbound `X-Forwarded-*` and `X-Auth-Request-*`
identity header, and `olf-auth-<floor>` copies only the proxy's own
`X-Auth-Request-*` headers upstream, so the decision is the proxy's, from its
own cookie. The proxies put `Authorization: Bearer <ID token>` on the auth
response, and the one middleware that copies it upstream is attached only to
the platform API's `/api` route ([ADR 0021](0021-platform-api.md), decision
1). Superset, OpenMetadata, Dagster, Trino and the portal never receive it.
Enforced by: `infra/terraform/modules/access/perimeter/main.tf`;
`tests/browser_token.tftest.hcl`.

**D9. For `issuer: github` the issuer is Dex with its GitHub connector, which
admits only members of the mapped teams.** The root renders `role_mapping` as
`<organisation>:<slug>` with `role_claim: groups`. Team slugs are lowercased;
the organisation is kept exactly as written, because Dex compares its case. A
user in no mapped team is refused before any token exists. The perimeter,
Superset and OpenMetadata request `groups` and `offline_access`. The upstream
app's credentials live only in the `oauth_app_secret_ref` Secret. Dex stores its
tokens and keys in its own `dex` database and needs no Kubernetes API access.
[Mechanics](../architecture/identity/identity-perimeter-and-adapter.md#the-github-adapter-through-dex).
Enforced by: `infra/terraform/modules/identity/dex`,
`tools/olf/olf/common/profile.py`.

**D10. Dex's token lifetimes are pinned to the session policy, sign-out ends the
perimeter session only, and the person's GitHub session is GitHub's.** ID tokens
last 5 minutes, refresh tokens 30 minutes unused and 10 hours absolute, and team
membership is re-read at every login and refresh. A new refresh chain starts
without a prompt while the GitHub session is valid, so re-authentication and 2FA
are GitHub's. Sign-out is the perimeter's `/oauth2/sign_out`, which lands on the
unprotected `/signed-out.html`; Superset's Logout ends its own session first. It
guarantees only that the next request to a protected route needs a new sign-in:
Dex's refresh token, native sessions (D12) and the GitHub session (Dex has no
end-session endpoint) [survive
it](../architecture/identity/identity-sessions-and-recovery.md#logout). On a
shared browser the next sign-in therefore silently
reuses the GitHub account still signed in there. With `issuer: external`
there is no sign-out address and the portal shows no Sign out link.
Mechanics:
[reference](../architecture/identity/identity-sessions-and-recovery.md#logout).
Enforced by: `expiry` in `infra/terraform/modules/identity/dex/main.tf`;
`sign_out_url` in `infra/terraform/environments/local/contracts.tf`;
`LOGOUT_REDIRECT_URL` in `infra/terraform/modules/analytics/superset/olf_superset.py`
(`tools/olf/tests/infra/test_superset_oidc.py`); the adapter's e2e, including
parallel refreshes. No runtime test covers sign-out.

**D11. OpenMetadata roles follow GitHub teams through a role-sync CronJob, only
for `issuer: github`, and the sync changes nothing when a mapped team has child
teams.** `openmetadata-role-sync` runs every 5 minutes. It sets `isAdmin` for
`platform-admin`, the `DataSteward` role for `data-engineer`, and neither for
anyone else; `admin`, `olf-automation` and bots are left alone. A hand-made
OAuth App, an `external` issuer or authentication off gets no sync, and users
stay at the read baseline. With sign-in on, `adminPrincipals` is empty and the
local `admin` is demoted, so an issuer login named `admin` is not an
administrator.
[Mechanics](../architecture/identity/identity-perimeter-and-adapter.md#openmetadata-role-sync).
Enforced by: `tools/olf/olf/infra/openmetadata/_role_sync.py`,
`role_sync_script.py`.

**D12. Four policy documents bind the identity implementation.**
[Credentials](../architecture/identity/identity-credentials.md): identity
secrets are generated in-cluster and never read by Terraform.
[Sessions](../architecture/identity/identity-sessions-and-recovery.md):
perimeter cookie 30 minutes idle and 10 hours absolute, access token 5 minutes,
revocation within 5 minutes at the perimeter and 15 in native sessions, fail
closed on an issuer outage, and recovery with the issuer down.
[Callers](../architecture/identity/identity-callers.md): every path is human
(class 1), in-cluster or automation workload (class 2) or cloud workload (class
3), and automation never goes through the perimeter or acts as a person.
[Service permissions](../architecture/identity/identity-service-permissions.md):
what each role may do in Superset and OpenMetadata. Enforced by: the four
documents, and the e2e checks each one names.

## Consequences

- A grant cannot be configured per deployment or per stage. Grafana has no
  column until it is integrated (#210).
- The first activation after an upgrade reads as a binding change, because the
  binding digest covers `shared.identity`.
- A role limits people, not cluster access: a kubeconfig reaches every service.
  Anyone admitted to Dagster has its full capability.
- Users need a GitHub account in the mapped organisation, and the cluster must
  reach GitHub (flow F28). Whether child-team members count at sign-in is not
  verified, so map direct teams.
- The local Dex's footprint is not measured (#171).
- AWS and Azure have no issuer or perimeter yet (#180;
  `docs/technical-debt.md`).

## Boundaries

| Not decided here | Where |
| --- | --- |
| What a person reads and writes in the lakehouse (`data_access`, Polaris grants, people's queries) | [ADR 0019](0019-data-plane-authorization-deferral.md) |
| Whether Polaris authenticates with the issuer | [ADR 0019](0019-data-plane-authorization-deferral.md) D7, D13 |
| Trino workload authentication and its Web UI user | [ADR 0016](0016-trino-workload-authentication.md) |
| Why GitHub and Dex | [ADR 0018](0018-github-is-the-forge.md) |
| Ingress, routes, TLS, in-cluster resolution of the issuer | [ADR 0013](0013-service-access-and-ingress.md) |
| NetworkPolicy and flows (F28 Dex egress, F30 role sync) | [ADR 0017](0017-local-network-policy-and-rbac.md), `release/network-flows.yaml` |
| The platform API's role matrix and its service principals | [ADR 0021](0021-platform-api.md) |
| Which identity class each `olf` command uses | [ADR 0020](0020-infrastructure-common-and-platform-cli-surfaces.md) |
| What each role opens, by service | [Roles and permissions](../reference/roles-and-permissions.md) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| Roles defined inside the issuer adapter (#24 as first scoped) | Consumers would depend on the implementation (ADR 0003) |
| End-user roles expressed in cloud IAM | Not portable across providers |
| A deployment-configurable authorization matrix | Can follow once the fixed model is proven |
| Keycloak as the issuer, with SMTP invitations, `olf users` and an admin seam (#331) | A second user directory beside GitHub (#383, ADR 0018) |
| Lowercasing the organisation name (#388) | Dex compares case and refused every member (#397) |
| Dex storage as Kubernetes custom resources | Outside the Secret inventory and the exposure scan |
| Traefik `Middleware` CRDs for the perimeter | Cannot be planned before Traefik installs the CRD |
| A second Secret reference and an `olf` command for the role sync | The App's credentials are already in `oauth_app_secret_ref` |
| The project-code image for the role sync | Stage-scoped, and exists only with user code |

## History

- 2026-10-13 (#175): New record. D12's credentials gate added (#181).
- 2026-10-14 (#24): D2: the `identity.oidc` fields and `spec.identity`, with a
  Keycloak adapter.
- 2026-10-16 (#383): D4: administration is GitHub's; `olf users` and the admin
  contract are removed (ADR 0018).
- 2026-10-16 (#397): D9: the organisation's case is kept.
- 2026-10-18 (#403): D2: an http issuer is allowed with `tls: none`. D5 added.
- 2026-10-19 (#419): D2: Keycloak is removed; the issuer is `github` or
  `external`.
- 2026-10-21 (#384): D9, D10: Dex with the GitHub connector is the local issuer.
- 2026-10-22 (#515): D5 extends to `aws` and `azure` with no `spec.access`.
- 2026-10-22 (#25): D11 added: OpenMetadata signs in through the issuer.
- 2026-10-23 (#176): D3 built for local; D12 gains the sessions and callers
  gates.
- 2026-11-01 (#536): D7 added; `olf-cli` joins D2's clients.
- 2026-11-04 (#799): D7, D8: the Dex audience and the ID token on `/api` only.
- 2026-11-09 (#983): D2: the Dex `trino` client is removed.
- 2026-11-11 (#991): D2 gains `internal_url`; D7's verification uses it.
- 2026-12-30 (#1092): Superset uses `internal_url`: it is given the issuer's
  endpoints instead of discovering them.
- 2026-11-23: D10: sign-out ends the perimeter session only.
- 2026-12-08 (#1673): D5: an unpublished `*.localhost` access on `scaleway` and
  `ovhcloud` needs no `spec.identity`.
- 2026-12-21 (#1949): D10: a static server serves the signed-out page when the
  portal is off.
- 2026-12-21: D10: Superset's sign-out is its own `LOGOUT_REDIRECT_URL`, set in a
  ConfigMap file; no decision changed.
