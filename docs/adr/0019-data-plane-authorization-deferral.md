# ADR 0019: Data-plane authorization — Polaris decides for every caller

| | |
| --- | --- |
| Status | Binding |
| Built | local ✔ (people #674, every caller #960) · keyed mode (D4, #1611): contract, Polaris, Trino catalog and local proof ✔ (an external store: #336, #337) · AWS ✘: Glue, no per-person path, until Polaris (#681) · Azure: keyless shared coordinator; no person path until a Dex adapter (#180) |

## Context

A canonical role ([ADR 0014](0014-identity-and-authorization.md)) decides which
services a person reaches, not what they read once inside. Trino cannot read
groups from a token (seen on 480), while Polaris reads roles from a token claim
and keeps one catalog per stage, so a grant on a catalog is a grant on a stage.
A second engine (DuckDB, #888) has no rules of its own. So Polaris decides,
every caller presents its own Polaris identity, and an engine only forwards it.

## Decision

**D1. A person's data access is a matrix of canonical role, stage and medallion
layer.** `platform-admin` writes every layer of every stage; `data-engineer`
writes DEV and reads UAT and PROD; `analyst` reads Gold on every stage; `viewer`
reads UAT and PROD Gold. `uat` takes the PROD column for every role. Bronze is
not in the matrix: it is raw files with no catalog namespace, and its isolation
is the stage's own object-store identity. "Write" is DML and DDL on tables,
views and namespaces (Polaris `CATALOG_MANAGE_CONTENT`), never grant management:
no role administers Polaris access through SQL, and the matrix changes only by a
deploy. The matrix is monotonic, so a person in several mapped teams holds the
highest role's row. The table is in [Roles and
permissions](../reference/roles-and-permissions.md#what-each-role-reads-and-writes).
Enforced by: `release/identity-roles.yaml`.

**D2. The matrix is the `data_access` section of `release/identity-roles.yaml`,
validated fail-closed.** It is product-level and fixed, keyed by canonical role,
stage and layer (`read` or `write`; absent is none), and rendered into
`shared.identity.roles` by every root. Besides the closed role, stage and layer
vocabulary (`silver` and `gold`, never `bronze`) and monotonicity, `olf` admits
only the three stage rows Polaris catalog roles express (D5): every layer
`write`, every layer `read`, or `gold: read` alone. A fourth shape is a new
catalog role, added when a role needs it.
[Rules](../architecture/provider-contracts.md#sharedidentity). Enforced by:
`tools/olf/olf/common/provider_contracts/_v3.py`,
`docs/schema/provider-contracts.schema.json`.

**D3. Polaris is the only authority for data access, for every caller, and no
engine carries roles.** Canonical roles and the matrix exist only as Polaris
grants. An engine's configuration never names a canonical role, a team or a
layer, and a keyless catalog has no engine access rules at all, so an engine
can be added or replaced without moving any policy. Every caller, person or
workload, presents its own Polaris identity on every table request. Enforced
by: `infra/terraform/modules/query/trino/main.tf` (no rules on a keyless
catalog), ADR 0016 D2.

A catalog is *keyless* when the engine holds no Polaris grant of its own: each
request carries the caller's token (`session=USER`, D9), the catalog's own
credential holds no privilege, and the engine has no access rules. The word is
about who Polaris answers, not about storage keys: a catalog is keyless in
both storage modes of D4.

**D4. How an engine reaches data files depends on whether the object store has
STS: credentials Polaris vends with it, one key per stage without it.** Polaris
decides who may read or write a table in both modes; only the storage-level
fence differs. The mode is derived from the provider contract, never chosen by a
separate switch.

With STS (SeaweedFS; Ceph and AWS when they qualify), Trino holds no storage key
and reaches data files only with credentials Polaris vends through the store's
STS `AssumeRole`, scoped to the table's location and only when the active roles
hold the data privilege: read-only for `TABLE_READ_DATA`, writable for
`CATALOG_MANAGE_CONTENT`. Trino pods carry no AWS or storage key, in their
environment or through a service-account annotation, and have no route to an
instance metadata endpoint. The fence is per table, enforced by the store.

Without STS (the generic adapter with no `sts_endpoint`: Scaleway, OVHcloud, a
customer store), Trino reads and writes with the stage's own S3 key. The fence
is per stage, not per table: a Polaris denial binds only the callers that go
through Polaris. A key never reaches another stage's namespace.

The in-pod compute engines (Polars, DuckDB, Spark) follow the same two modes,
with one logic for all three: the activation sets their mode from the contract,
by Trino's rule, and refuses a revision whose image cannot follow it. Floe and
the stage's other Dagster runs read with the stage's key in both modes. Trino's
key is an interim until Polaris remote signing restores the per-table fence
(#1630).

A stage never falls back to keyed mode silently: only the generic adapter may
omit `sts_endpoint`. A catalog never changes mode in place (Polaris refuses to
add a role ARN to an existing one) and no command drops a catalog, so the
recovery is `olf infra destroy` and a new deploy. Mechanics: [How each mode
works](../reference/storage-identities.md#how-each-mode-works). Enforced by:
`modules/query/trino/tests/keyless.tftest.hcl`,
`environments/local/tests/wiring.tftest.hcl`,
`tools/olf/olf/common/provider_contracts/_v3.py`.

**D5. Polaris holds the matrix as three catalog roles per stage catalog, and
Gold grants follow the namespaces.** The roles are `olf-write`, `olf-read` and
`olf-gold-read`, the last granting reads on Gold namespaces only. Each principal
role `olf-<role>` gets the catalog role its `data_access` row needs, and the
bootstrap revokes one a narrowed row no longer names. `olf infra catalog
sync-namespaces` grants on the descriptors' Gold namespaces in the artifacts
phase; a pruned namespace takes its grants with it. Only when people sign in,
the stage deployer gains `CATALOG_MANAGE_ACCESS` on its own stage catalog to
make those grants. [Objects and
privileges](../reference/roles-and-permissions.md#how-polaris-holds-it).
Enforced by: `tools/olf/olf/infra/polaris_bootstrap.py`,
`tools/olf/olf/infra/catalog.py`.

**D6. A person queries as themself with `olf query`, through the stage's
`query_api` route, with their Dex token.** `olf query` signs in with `olf login`
(PKCE on the public `olf-cli` client, asking also for `federated:id`) and sends
the ID token to Trino's `/v1` path both as the bearer and as the `token` extra
credential. The perimeter admits it at the `viewer` floor for the `olf-cli`
audience (ADR 0014 D7); the Web UI route keeps the `data-engineer` floor. With
no `spec.identity`, or `issuer: external`, `olf query` refuses and names `olf
infra query`. A refusal [names its
cause](../reference/cli.md#query-as-yourself). `olf infra query` stays the
operator's workload and break-glass path, as the stage processing principal, for
whoever holds `pods/exec`. Enforced by: `tools/olf/olf/platform/query.py`,
`e2e/_person_access.py`.

**D7. Every person's token names the Polaris principal `github`, its groups
decide the active roles, and `olf-signed-in` keeps the active set from ever
being empty.** With `issuer: github` Polaris authenticates `mixed`, accepts Dex
tokens for the audience `olf-cli`, takes the principal from the connector id and
the roles from `groups` through a mapper rendered from `role_mapping`. Polaris
activates every granted role when a token maps to none, platform-admin included,
so mapping the connector id to `olf-signed-in`, which holds no catalog role, is
mandatory. A person removed from a team is refused at their next refresh, within
5 minutes, with no Polaris change.
[Mapper](../reference/roles-and-permissions.md#how-polaris-holds-it). Enforced
by: `infra/terraform/modules/catalog/polaris/person_access.tf`, `olf infra e2e
run --env local`.

**D8. Each stage has its own Trino coordinator, holding only its own stage's
catalog.** A coordinator is reachable only from its stage namespace, Traefik,
the platform API and the OpenMetadata crawl Job (ADR 0017). Stage isolation
rests on the Polaris grant of the token each caller presents and on that
NetworkPolicy; there is no fallback credential. AWS and Azure keep one shared
coordinator until their cloud milestone. Enforced by: `module "trino"` in
`infra/terraform/environments/{local,s3-cloud}/main.tf`,
`release/network-flows.yaml`.

**D9. Every Trino catalog is one `lakehouse_<stage>` per stage, `session=USER`,
and a catalog credential with no grant.** The catalog never reuses another
query's session (`session-timeout=0s`) and never refreshes an expired token into
its own credential (`oauth2.token-refresh-enabled=false`). Vended credentials
are on with STS and off without it (D4), where the stage's key comes from a
Secret-backed variable, never the rendered configuration; it is keyless (D3) in
both modes. Its credential, `trino-catalog-<stage>`, holds no catalog role and
serves only the configuration call. Every caller sends its own Polaris token as
the `token` extra credential, so a request without one fails closed. One
exception: with authentication off (no `spec.identity`, ADR 0021 decision 8) the
catalog takes `session=NONE` and `trino-catalog-<stage>` holds
`CATALOG_MANAGE_CONTENT`. Enforced by: `infra/terraform/modules/query/trino`,
`tools/olf/olf/infra/polaris_bootstrap.py`.

**D10. Each stage has one Polaris writer, `olf-<stage>-processing`, used by
dbt and Floe.** It holds `CATALOG_MANAGE_CONTENT` on its own stage catalog
only, never manages grants and has no grant on another stage, so DEV's
pipeline cannot write PROD. Its one Secret, `polaris-<stage>-processing-creds`,
lives in the stage namespace. dbt and Gold maintenance mint its token once per
dbt invocation, one invocation per Gold generation, and Gold models are
`view_security: invoker`. The deployer is not a data writer: it keeps
`CATALOG_MANAGE_METADATA`, and `CATALOG_MANAGE_ACCESS` only under D5.
`--allow-stage-removal` deletes a removed stage's processing, deployer and
people principals. Enforced by: `tools/olf/olf/infra/polaris_bootstrap.py`,
`olf check dbt`.

**D11. Superset queries as each viewer.** The imported database points at the
stage's `lakehouse_<stage>` on the stage's Trino with no user and no password,
`impersonate_user`, `per_user_caching`, and no background queries: cache
warm-up, alerts, reports and thumbnails stay disabled, because their executors
hold no Dex token. The sign-in token response seeds one per-user OAuth2 token
row for that database, and the access token is dropped from FAB's session
cookie. The local `admin` and the platform API's service user hold no Dex
token and administer, import and export only. Enforced by:
`infra/terraform/modules/analytics/superset/olf_superset.py`, `tools/olf/olf/infra/superset.py`,
`e2e/_superset_person.py`.

**D12. OpenMetadata governs its own users, and its crawler reads with its own
`openmetadata` principal.** OpenMetadata never queries data for the person
signed in to it; its own roles decide what a person sees there (ADR 0014
D11). The crawler mints the `openmetadata` token at start and sends it to
Polaris; the profiler sends it as Trino's `token` extra credential. That
principal reads every stage catalog and writes nothing, and the crawl's
workflow enables no profiler, sampler, data-quality or usage feature that
would read rows. Enforced by:
`tools/olf/olf/infra/openmetadata/_ingestion.py`,
`tools/olf/olf/infra/polaris_bootstrap.py`.

**D13. Workloads authenticate to Polaris with Polaris's own client
credentials, never through the issuer.** Polaris runs `internal`
authentication, or `mixed` when people sign in (D7), so its own token endpoint
keeps serving the bootstrap, the deployer, the processing principals, the
crawler and the catalog credential, and pipelines keep running with the issuer
down. `external` is not used. Enforced by:
`infra/terraform/modules/catalog/polaris/person_access.tf`.

**D14. AWS moves to Polaris instead of Glue, and gets no per-person path
before it does.** Polaris RBAC and Glue IAM or Lake Formation share no
securables or principals, so table policy written against Polaris does nothing
on Glue. Until #681, `olf infra query` refuses the `aws` provider and `olf
query` needs `issuer: github`, which AWS has no adapter for. Enforced by:
`tools/olf/olf/infra/commands/query.py`; `docs/technical-debt.md`.

## Consequences

- People's queries depend on Dex; pipelines, dashboards' imports and `olf infra
  query` do not.
- Polaris records the principal `github` and the active roles, not the person;
  Trino's query log names the person, but that user is a claim (ADR 0016).
- The bearer is the authority: a client holding another person's token gets
  their grants. Trino keeps extra credentials out of `system.runtime.queries`
  and the UI.
- A write that commits after the person's 5-minute token expires fails at the
  commit; loads belong to pipelines.
- A person removed from a team keeps reading tables already loaded for up to 15
  minutes.
- `analyst` and `viewer` see Bronze and Silver namespace names in `SHOW
  SCHEMAS`, not their tables, and can query `information_schema.tables` only
  filtered to a Gold schema.
- On a store without STS a compromised Trino pod reads the buckets of every
  stage whose key it holds, all of them on a shared coordinator, and rotating a
  stage key restarts its consumers. Floe, dlt and dbt runs hold the stage key in
  both modes. No key enters Terraform state (ADR 0014).
- A Gold statement must finish within the processing token's lifetime, which
  follows `spec.jobs.size` (one hour at `small`).
- Polaris denials reach a Superset chart as Trino's generic error.
- One coordinator per stage costs about 2 Gi requested per extra stage at
  `small`.

## Boundaries

| Not decided here | Where |
| --- | --- |
| Canonical roles, the issuer, the perimeter and the `olf-cli` client | [ADR 0014](0014-identity-and-authorization.md) |
| Trino authentication and its Web UI user | [ADR 0016](0016-trino-workload-authentication.md) |
| Flows to and from each stage's Trino | [ADR 0017](0017-local-network-policy-and-rbac.md), `release/network-flows.yaml` |
| The platform API's queries and the authentication-off exception | [ADR 0021](0021-platform-api.md) |
| Which surface `olf query` and `olf infra query` belong to | [ADR 0020](0020-infrastructure-common-and-platform-cli-surfaces.md) |
| How each caller reaches Trino and Polaris, and the request path | [Caller inventory](../architecture/identity/identity-callers.md#a-persons-query-through-polaris) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| Trino file-based rules keyed by canonical role (this record's first decision, #179) | Needs a group file synced from GitHub, rewritten per engine |
| The engine reads a person's tables with its own storage key | Polaris would decide only metadata; kept only without STS (D4) |
| A fallback credential with a grant on Trino's catalog (#964) | A missing token would read with it |
| One Polaris principal per person | Needs a job copying GitHub membership into Polaris |
| One Polaris principal per role, chosen by Trino | A Trino catalog has one credential |
| Polaris `external` authentication (#26) | Disables the token endpoint workloads use |
| Workloads on issuer client credentials through `mixed` (#26) | Puts the issuer in every pipeline's availability path |
| A workload principal impersonating the person (`X-Trino-User`) | Trino would trust the client's claim |
| `kubectl exec`, mapping Kubernetes RBAC to roles | Needs a kubeconfig per person (ADR 0014) |
| A metadata-only grant for the OpenMetadata crawler (#963) | A vending catalog refuses `LOAD_TABLE` without `TABLE_READ_DATA` |
| A nested `gold` parent namespace with one grant | Re-lays every Gold namespace |
| Regexes quoted with `\Q...\E` | The backslash is dropped, so every token activated every role |

## History

- 2026-10-21 (#179): New record: per-user policy deferred.
- 2026-10-31 (#674): D1 to D7: Polaris grants reached through Dex tokens replace
  the planned Trino rules; AWS is left out (D14). D7's regexes use character
  classes, because with backslashes every token activated every role.
- 2026-11-08 (#979): D1, D2: Bronze removed. D12: the crawler's grant is
  read-only.
- 2026-11-08 (#1011): D9 sets `oauth2.token-refresh-enabled=false`.
- 2026-11-10 (#960): D3, D4 extended to workloads; D8 to D12 added.
- 2026-11-11 (#1052): D9: one catalog per stage, `lakehouse_<stage>`.
- 2026-11-12 (#1061): D10 mints one token per Gold generation.
- 2026-11-18 (#1278): D9 gains the authentication-off exception.
- 2026-11-23: D13 added, absorbing ADR 0015.
- 2026-12-05 (#1611): D3, D4, D9: two storage modes, vended credentials with STS
  and one key per stage without it.
- 2026-12-06 (#1613): D4: `endpoint` is required with `sts_endpoint`; bootstrap
  stops on a catalog in the other storage mode.
- 2026-12-06 (#1630): D4: the engine key without STS is an interim until Polaris
  remote signing.
- 2026-12-07 (#1621): Consequences: a store module mints the keys in the
  cluster, not the foundation's Terraform.
- 2026-12-08: D4: a stage named in `stage_storage_secrets` reads with its own
  Secret; one without an entry keeps the storage contract's key.
- 2026-12-16: D12: the crawler sends its token to Polaris; the profiler still
  sends it to Trino.
- 2026-12-18: D4 covers the Polars, DuckDB and Spark compute engines; with one
  of them on a store without STS, activation refuses a revision older than
  runtime contract 2.
- 2026-12-21: D11: Superset's per-user Trino settings are a ConfigMap file
  (`olf_superset.py`) instead of modules in the image; no decision changed.
