# ADR 0013: Service access — one ingress, configured by domain and TLS mode

| | |
| --- | --- |
| Status | Binding |
| Built | local ✔ · Scaleway, OVHcloud: unpublished `*.localhost` via forward ✔ (#1673), published with ACME and sign-in ✔ (#1626) · AWS ✘ (#274) · Azure ✘: both emit `access.kubectl_port_forward` and do not read `spec.access` |

## Context

Port-forwards need a cluster credential and give no stable URL or trusted TLS.
Local and on-premises installs need stable URLs without a purchased domain or
certificate, unchanged behind a customer's own HTTPS edge. Sign-in (ADR 0014)
needs known hostnames, and pods must reach the issuer whose public URL is the
token's `iss`.

## Decision

**D1. One ingress everywhere, switched on by the profile's `spec.access`
block.** Installs differ only in that block, whose `tls` is `none`, `local-ca`,
`external` or `acme` (D9). `external`, TLS ended by the customer's edge, is
refused on `*.localhost`. AWS and Azure default to `local-ca`, because they do
not read the block yet. Without the block there is no ingress and
`shared.access` is a port-forward contract; `access: {}` turns the ingress on.
On `local`, `spec.identity` requires `spec.access`. Fields:
[`spec.access`](../reference/deployment-profile.md#specaccess). Enforced by:
`tools/olf/olf/common/profile.py`.

**D2. A route sits one level under the base domain: `<service>-<stage>` for a
stage service, `<service>` for a shared one, and the portal at the apex.** The
stage services are `dagster`, `superset` and `trino` (one Trino per stage, ADR
0019 D8, refs `stage/<stage>/query` and `stage/<stage>/query_api`, the `/v1`
path); a shared service such as OpenMetadata drops the stage suffix. One
`*.<base_domain>` certificate serves every route. Stage names are the fixed set
`dev`, `uat`, `prod`, so no `<service>-<stage>` host can equal a shared or
reserved host (`openmetadata`, `auth`, `oauth2`). Enforced by: the route checks
in `tools/olf/olf/common/provider_contracts/_v3.py` and the routes in
`infra/terraform/environments/local/contracts.tf`.

**D3. The provider contract carries the routes, and consumers read URLs only
from it.** `shared.access` gains `base_domain`, `tls`, `tls_mode` and `routes`,
declared together or not at all, so a port-forward contract still parses.
`tls_mode` follows `tls` one to one: `none` for `none`, `ingress-terminated` for
`local-ca`, `edge-terminated` for `external`. `routes` is keyed by the service's
existing contract ref, so a route for a disabled capability or an unknown
service is rejected. `olf` rejects a contract whose `base_domain` or `tls`
differs from the resolved profile. Consumers never assume fixed ports. Field
reference:
[`shared.access`](../architecture/provider-contracts.md#sharedaccess). Enforced
by: `tools/olf/olf/common/provider_contracts/_v3.py`.

**D4. Internal endpoints cannot be user-facing.** Only orchestration,
reporting, governance, query, identity and portal may be routed with
`exposure: user-facing`. Databases, object-store administration, the catalog
service and the registry may only be `internal`; Dagster code servers have no
ref and cannot be routed at all. Enforced by: `_USER_FACING_SERVICES` in
`tools/olf/olf/common/provider_contracts/_v3.py`.

**D5. Port-forward is an explicit development fallback, not an access path.**
`olf`'s clients (`olf.infra.access.service_url`) use a service's route, and
port-forward only when the contract has none, when `OLF_PORT_FORWARD` is set, or
when the route is behind an enabled perimeter (ADR 0014 D3). Only a caller that
tests the ingress passes `through_ingress=True`. On unpublished Scaleway and
OVHcloud (D9) `olf infra forward` forwards Traefik alone. [Name resolution and
CA](../architecture/provider-contracts.md#sharedaccess). Enforced by:
`tools/olf/olf/infra/access.py`.

**D6. On the local provider Traefik serves the routes and cert-manager issues
their one certificate.** Traefik binds 80 and 443 on `127.0.0.1`. The `local-ca`
root is never rotated by a re-deploy (`olf infra deploy` waits for a probe
certificate), and its one wildcard certificate is Traefik's default, so stage
`Ingress` objects name no Secret. With `external`, Traefik serves only `web`,
with no certificate, and believes forwarded headers only from
`spec.access.trusted_proxies` (required then, refused otherwise, never
`0.0.0.0/0`). Routes are standard `Ingress` objects, one per namespace and floor
(ADR 0014 D3), plus one for that floor's Trino routes, which Traefik buffers so
that it cannot cut an answer short; no other route is buffered, because some
stream. One of them all carries the certificate's issuer.
[Mechanics](../architecture/identity/identity-perimeter-and-adapter.md#the-perimeter).
Enforced by: `infra/terraform/modules/access/traefik`,
`infra/terraform/modules/access/cert-manager`,
`infra/helm/values/local/traefik.yaml`.

**D7. The portal is a page at the base domain listing every enabled user-facing
route.** Stage services sit under their stage and shared ones under "Shared"; it
omits itself and the identity route, and with a GitHub issuer links to the
organisation's teams page. Its links come from the same route data as the
contract, so it cannot list a service the contract does not route. They are not
filtered by role: the portal sits behind the perimeter like every other route.
The pinned
[openlakeforge-portal](https://github.com/OpenLakeForge/openlakeforge-portal)
image serves it from `olf-system` in the platform phase (ADR 0002). With
`spec.access.portal.enabled: false` a pinned static server serves its [two
pages](../reference/deployment-profile.md#specaccess) instead. Enforced by:
`infra/terraform/modules/access/portal`,
`infra/terraform/modules/access/static-pages`.

**D8. Pods reach the issuer at its Service, not at its public URL.** The public
URL is the token's `iss` and is compared as a string. The perimeter proxy,
Polaris, the platform API and Superset fetch keys and redeem codes at the
contract's `internal_url` (ADR 0014), over plain HTTP; an `external` issuer has
none and is reached at its trusted public URL. OpenMetadata still calls the
public URL, so the local root keeps a CoreDNS `rewrite` to Traefik and publishes
its CA to it; with `tls: external` there is no rewrite.
[Mechanics](../architecture/identity/identity-perimeter-and-adapter.md#local-cluster-notes).
Enforced by: `infra/terraform/modules/access/in-cluster-resolution`.

**D9. Plain HTTP on `*.localhost` is the default for local and for an
unpublished cloud stack: `tls: none`.** Only `local`, `scaleway` and `ovhcloud`
accept it, and only for a `base_domain` ending in `.localhost`; public exposure
(#340, #1626) must reject it too. On Scaleway and OVHcloud such a stack
publishes nothing: it is reached through one `olf infra forward` of Traefik on
`127.0.0.1:80` and may omit `spec.identity`. There a public name takes `tls:
acme` with `spec.identity`, resolved by pods through public DNS, except that
OVHcloud points its routed hosts at Traefik's Service (#1790). cert-manager and
the local CA stay deployed with `none` and `external`; with `none` the CA is not
backed up, and a restore keeps the platform's own. A profile that wants browser
HTTPS says `tls: local-ca`, as the conformance profile does.
[Fields](../reference/deployment-profile.md#specaccess). Enforced by:
`tools/olf/olf/common/profile.py`, `tools/olf/olf/infra/backup/_plan.py`.

## Consequences

- Changing `base_domain` changes every user-facing URL.
- The ingress, portal and platform API add pods to `olf-system` ([pod
  census](../architecture/diagrams.md#chart-1--cluster-pod-census)).
- kind maps host ports 80 and 443 for every local profile, so both must be free,
  and a cluster created before the mapping must be recreated. `olf infra deploy`
  checks the ports and the TLS mode before it creates the cluster.
- The CoreDNS rewrite and `olf-local-ca` stay until OpenMetadata (no token-URL
  override) uses `internal_url`.
- Whether cert-manager is still needed with `tls: none` is open (#391).
- AWS and Azure reach services by port-forward until their mapping (#274).

## Boundaries

| Not decided here | Where |
| --- | --- |
| Roles, the issuer and the perimeter in front of the routes | [ADR 0014](0014-identity-and-authorization.md) |
| Which pod may reach which port, including Traefik's flows | [ADR 0017](0017-local-network-policy-and-rbac.md); flow rows in `release/network-flows.yaml` |
| Trino's own authentication and its Web UI sign-in | [ADR 0016](0016-trino-workload-authentication.md) |
| The platform API served at `/api/` on the portal's host | [ADR 0021](0021-platform-api.md) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| `kubectl port-forward` as the access path | See Context; D5 keeps it as a fallback |
| An `access.exposure` field beside the block | Block and field could disagree |
| Two-level hosts, `<service>.<stage>.<base_domain>` (#389) | Most client certificates and edge providers cover one wildcard level only |
| A wildcard certificate per namespace | Traefik's TLS store is global and keyed by SNI, so one copy would serve every route |
| A portal page served by BusyBox from Terraform | Replaced by the pinned openlakeforge-portal image |

## History

- 2026-10-03 (#264): New record: D1 to D5.
- 2026-10-05 (#265): D6 added; D5's clients move onto the routes.
- 2026-10-14 (#24): D8 added: the `shared/identity` route, never behind the
  perimeter.
- 2026-10-18 (#389): D2, D6: hosts are `<service>-<stage>.<base_domain>` under
  one wildcard certificate.
- 2026-10-18 (#399): D1: without the block the contract is port-forward.
- 2026-10-18 (#403): D9 added: plain HTTP on `*.localhost` is the local default.
- 2026-10-21 (#384): D8: Dex replaces Keycloak.
- 2026-10-22 (#330): D7 added: the portal at the apex.
- Undated: D7: the portal links to the GitHub teams for administration, not to
  the identity service.
- 2026-10-23 (#176): D5, D6: every route but identity is behind the perimeter.
- 2026-11-07 (#989): D1: `spec.access.issuer` is renamed `tls` and gains
  `external`; contracts in state keep the `issuer` key.
- 2026-11-08 (#960): D2: Trino is a stage service.
- 2026-11-09 (#983): D9: Trino has no certificate.
- 2026-11-09 (#990): D1, D6, D8: the local adapter for `external`.
- 2026-11-11 (#991): D8: in-cluster callers reach Dex at `internal_url`.
- 2026-12-30 (#1092): D8: Superset reaches Dex at `internal_url` too.
- Undated: D9: the local CA is backed up only with `local-ca`.
- 2026-12-08 (#1673): D5, D9: Scaleway and OVHcloud accept `tls: none` on
  `*.localhost`.
- 2026-12-08 (#1626): D9: Scaleway and OVHcloud publish a public `base_domain`
  with `tls: acme`.
- 2026-12-21 (#1949): D7: the portal is optional; a static server serves its two
  pages when it is off.
- 2026-12-28 (#1366): D6: Trino's routes are buffered, on an `Ingress` of their
  own.
