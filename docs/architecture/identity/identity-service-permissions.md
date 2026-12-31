# Superset and OpenMetadata: role permissions and session alignment

The specification #25 implements. It fixes, per canonical role, what each
service must allow and deny, the native objects that implement
`release/identity-roles.yaml`, how roles reach each service, and how each
service meets the session policy in
[`identity-sessions-and-recovery.md`](identity-sessions-and-recovery.md).
Built in v0.5: the Superset sign-in (issuer client, role mapping, registration
role, 15 min bound), the OpenMetadata sign-in with its 5 minute role sync, and
the demotion of OpenMetadata's local `admin`. Runtime claims that were not
exercised on a running stack stay marked **T**; the v0.5 exit demo (#522) runs
the role and denial paths end to end.

OpenMetadata sign-in as built (#25 slice b), with what reading 1.13.6 changed
in the design below:

- **The stored copy of the security configuration wins.** `SettingsCache` writes
  `authenticationConfiguration` and `authorizerConfiguration` from the environment
  only when the database has none, and `SecurityConfigurationManager` reads the
  database first. Helm values cannot switch an existing install to SSO. The
  `olf infra openmetadata deploy-metadata` therefore applies SSO through
  `PUT /api/v1/system/security/config` in the dynamic phase, once the issuer's
  discovery URL answers from inside the cluster (its host resolves only after
  Traefik exists, and the server never retries a failed discovery, #432), then
  restarts the server so the handler is built from the stored configuration. The
  release stays `provider: basic`. This replaces "install with basic, then
  upgrade the release to custom-oidc" (decision 6); Terraform publishes the
  configuration in the ConfigMap `openmetadata-sso-config` without the client
  secret, which `olf` adds from its Secret reference, so it is neither in Helm
  values nor in Terraform state.
- **Automation identity.** `olf`'s bootstrap, run after the platform apply,
  creates an admin bot `olf-automation`, with sign-in on or off (with sign-in
  on, while basic login still works), and stores its JWT in the Secret `openmetadata-automation-bot` (key
  `OPENMETADATA_AUTOMATION_JWT`). Later bootstrap runs,
  `olf infra openmetadata deploy-metadata` and `olf e2e` use it. `ingestion-bot`
  is unchanged (it is replicated into stage namespaces, so it must not be an
  admin); OpenMetadata's own JWKS stays first in `publicKeyUrls` so both bots
  validate.
- **Principal.** `jwtPrincipalClaims: [preferred_username]`: the GitHub login,
  lower-cased by OpenMetadata, with email `<login>@open-metadata.org`
  (`principalDomain`, unchanged). A claim mapping would need a non-empty `email`
  claim, which Dex does not always have.
- **Admin mapping gap.** 1.13.6 has no claim-based admin mapping. The only
  claim-driven admin is `useRolesFromProvider` reading a claim named `roles`
  whose value is `Admin`, which Dex cannot emit. `adminPrincipals` is empty, and
  `olf infra openmetadata deploy-metadata` clears `isAdmin` on the local `admin` user (kept, not deleted) after
  every restart, so a GitHub login named `admin` resolves to it and stays at the read baseline (OM-11,
  closed); every sign-in starts there until the role sync grants more.
- **Removing identity restores basic login** (#1276). When `spec.identity` is
  gone, Terraform no longer publishes `openmetadata-sso-config`, and
  `olf infra openmetadata deploy-metadata` (the artifacts phase of
  `olf infra deploy`) writes the release's basic `authenticationConfiguration`
  and `adminPrincipals` back through `PUT /api/v1/system/security/config` with
  the automation bot's token, then restarts OpenMetadata so the handler is built
  from them. After the restart it reconciles the built-in `admin` password with
  Secret `openmetadata-admin` (`reconcile_admin_password`, #1281): if that
  password does not log in, it is set through
  `PUT /api/v1/users/changePassword`, so a stack first deployed with identity
  does not come back with `admin` / `admin`. A server already on basic login
  gets the password check alone, and a stack with no automation bot Secret yet
  is left to the release's basic login.
- **Not done.** The bootstrap removes the `Organization`
  default roles and `NoOwner-Rule` before it enables SSO (OM-12); the payloads are
  unverified at runtime.

Built for Superset: `modules/analytics/superset/olf_superset.py` (settings
derived from the contract, user info from `role_claim`, the session bound),
mounted in every Superset pod as a ConfigMap, `modules/analytics/superset`
(client Secret copy, wiring), and the exact `/oauth-authorized/olf` redirect
URI. The image holds no OpenLakeForge code.
Also built: the `olf_data_access` schema grants. `olf infra report import` adds
`schema_access` on `[<database>].[<schema>]` for every dataset in the imported
bundle (`superset.bundle_schema_perms`, `SupersetClient.grant_permissions`),
unioned with what the role holds, so a re-import changes nothing. The endpoints
(`roles/search`, `permissions-resources`, `roles/<id>/permissions`) are
unverified against the pinned Superset until the runtime check: SS-1 and SS-3
must show the Gold dashboards to an analyst and a viewer, and no other schema.
Not yet built for Superset: the auto-redirect login view, the native 403 page,
and a dedicated automation user (OpenMetadata's `olf-automation` bot is built).

| Mark | Meaning |
| --- | --- |
| **V** | Read in the source or docs of the version listed below (source named) |
| **T** | To verify on the running stack; the test plan names the check |
| **D** | Design decision proposed here; maintainer to confirm |

The current pins are in
[`release/component-catalog.yaml`](../../../release/component-catalog.yaml).
Read for the **V** marks: Superset 6.1.0
`superset/security/manager.py`, `config.py`, `dashboards/filters.py`,
`requirements/base.txt` (Flask-AppBuilder 5.0.2, Flask 2.3.3); Flask-AppBuilder
5.0.2 `security/{manager,views,api}.py`; Flask 2.3.3 `sessions.py`; chart
`superset-helm-chart-0.15.5`; OpenMetadata `1.13.6-release` `conf/openmetadata.yaml`,
`security/{JwtFilter,AuthenticationCodeFlowHandler,DefaultAuthorizer}`,
`policyevaluator/SubjectContext`, `util/UserUtil`, `jdbi3/TeamRepository`,
`OpenMetadataApplication`, `json/data/{role,policy}/*`; chart
`openmetadata-1.13.6` `values.yaml`, `templates/secrets.yaml`.

## Findings that change the plan

| # | Finding | Source | Consequence |
| --- | --- | --- | --- |
| 1 | Superset has no read-only dashboard role. `Gamma` can create and edit its own charts and dashboards | **V** `manager.py` `_is_gamma_pvm` | `viewer` is a custom role: Superset's own `Public` permission set under another name |
| 2 | `superset init` rewrites `Admin`, `Alpha`, `Gamma` and `sql_lab` permissions from code. Data-access grants (`schema_access`) added by hand to `Gamma` are dropped | **V** `set_role`, `_is_user_defined_permission` | Data scope for `analyst` and `viewer` lives in a separate custom role |
| 3 | `Alpha` has no SQL Lab. SQL Lab permissions belong to the `sql_lab` role only | **V** `_is_alpha_pvm` excludes `_is_sql_lab_only` | The yaml maps `data-engineer` to `Alpha`, so data engineers have no SQL Lab. Decision 1 |
| 4 | Flask-AppBuilder's built-in provider for one named issuer reads the `groups` claim by name | **V** `get_oauth_user_info` | Unusable: it is specific to that issuer and a claim the contract forbids. A custom user-info method reads `role_claim` |
| 5 | The login page waits for a click: FAB's `AuthOAuthView.login` lists providers, and Superset registers its own `SupersetAuthView` at `/login/` unless a subclass sets `register_superset_auth_view = False` | **V** `AuthOAuthView`, `views/auth.py`, `register_views` | Silent renewal needs a small auth-view subclass registered through `authoauthview` |
| 6 | OpenMetadata has no roles named `read` or `write`; `Admin` is a user flag. `DataConsumer`, which every user inherits, is not read-only | **V** `UserUtil`, `TeamRepository.initOrganization`, seed policies | `read` and `write` are defined below; the default baseline must be tightened |
| 7 | OpenMetadata's provider role sync reads a claim literally named `roles` whose values are OpenMetadata role names. It grants `Admin` but never removes it, and an empty claim changes nothing | **V** `JwtFilter`, `UserUtil.reSyncUserRolesFromToken` | Cannot consume the canonical claim, and cannot demote. The fix to remove roles is on `main` after 1.13.6 |
| 8 | With `custom-oidc`, `POST /api/v1/users/login` answers 403 | **V** `registerAuthenticator`, `NoopAuthenticator` | `admin@open-metadata.org` / `admin` stops working by construction; every `olf` and bootstrap path that uses it must move to a bot token |
| 9 | OpenMetadata's HTTP session lifetime has a floor of 1 h and is an idle timeout | **V** `OpenMetadataApplication.registerAuthServlets` | The 15 min non-sliding session cannot be set. Section "Sessions" shows why the session is not what carries authority |

## Superset

### Native roles in 6.1.0

| Native role | What it is | Source |
| --- | --- | --- |
| `Admin` | Every permission except per-object data grants. Role name is `AUTH_ROLE_ADMIN` | **V** `_is_admin_pvm`, `is_admin` |
| `Alpha` | Everything not admin-only and not SQL Lab, including `all_datasource_access` and `all_database_access`. Writes datasets, imports and exports, alerts and reports, CSV upload | **V** `_is_alpha_pvm`, `ALPHA_ONLY_*` |
| `Gamma` | `Alpha` minus alpha-only items. Writes charts and dashboards, reads datasets, sees only data granted to it | **V** `_is_gamma_pvm`, `GAMMA_READ_ONLY_MODEL_VIEWS` |
| `sql_lab` | SQL Lab only (`SQLLAB_ONLY_PERMISSIONS`) | **V** |
| `Public` | With `PUBLIC_ROLE_LIKE = "Public"` (Superset 7): read dashboards and charts, dashboard filter state, chart data. Excludes SQL Lab, saved queries, security, import, annotation layers, CSS templates, alerts. Held by `viewer` | **V** `PUBLIC_ROLE_PERMISSIONS`, `PUBLIC_EXCLUDED_VIEW_MENUS` |
| `olf_data_access` (custom) | Only `schema_access` grants for the product Gold schemas. Held by `analyst` and `viewer` | **D**, built |
| `olf_no_access` (custom) | No permissions. The registration role, so a user with no recognised role signs in and sees nothing, and `AUTH_ROLE_PUBLIC`, so an anonymous visitor holds nothing. FAB creates it at startup | **V** `create_db` |

`Admin` and `Alpha` see all data. `Gamma` and `Public` see a dashboard only
if it is published and the user can access its datasets, or the user owns it
(`DashboardAccessFilter`, **V**). The imported dashboards are `published: true`
(`lakehouse_code/dashboards/superset/*/dashboards`).

### Creating the viewer role and the data scope (D)

| Piece | How |
| --- | --- |
| Viewer role | Superset 7's own `Public`, filled by `superset init` (`sync_role_definitions`, which runs in the chart init Job on every install and upgrade) when `PUBLIC_ROLE_LIKE = "Public"`, so the role is declarative and re-created after drift. No security-manager subclass. Because FAB also gives `Public` to anonymous visitors, `AUTH_ROLE_PUBLIC` names `olf_no_access` instead, and `Public` has only the signed-in viewers as holders |
| Data scope | The init script creates `olf_data_access` empty with `fab import-roles`. It holds `schema_access` on `[<database>].[<schema>]` (**V** `get_schema_perm` format when no catalog is set). `olf infra report import` already holds an Admin client; after importing it ensures each imported dataset's schema is in the role through the FAB role-permission REST API (`FAB_ADD_SECURITY_API` is on by default, **V** `config.py`; the exact endpoint is **T**). The schema list comes from the imported dataset files, not from a list in code (AGENTS rule 5) |
| Why not `DASHBOARD_RBAC` | It would need a per-dashboard role assignment at import; schema scope is one grant per schema. Revisit if per-dashboard audiences are wanted |
| Anonymous role | `AUTH_ROLE_PUBLIC` is `olf_no_access`, which holds nothing, so unauthenticated access stays impossible although `Public` carries permissions. A change to that setting would show dashboards to anyone, which is why `tests/infra/test_superset_oidc.py` asserts it |

### Allowed and denied actions

Columns are the canonical role and the native roles its users hold (**V** from
`release/identity-roles.yaml` plus the table above). Cells are the target; the
basis is the source rule named on the right.

| Action | platform-admin (`Admin`) | data-engineer (`Alpha`) | analyst (`Gamma` + `olf_data_access`) | viewer (`Public` + `olf_data_access`) | Basis |
| --- | --- | --- | --- | --- | --- |
| View published dashboards | Allow, all | Allow, all | Allow, granted schemas | Allow, granted schemas | `DashboardAccessFilter`, `can_access_all_datasources` |
| Create and edit own charts and dashboards | Allow | Allow | Allow, on granted datasets | **Deny** | `can_write Chart/Dashboard` in Admin, Alpha, Gamma; not in `PUBLIC_ROLE_PERMISSIONS` |
| Create and edit datasets | Allow | Allow | **Deny** | **Deny** | `Dataset` in `GAMMA_READ_ONLY_MODEL_VIEWS` |
| SQL Lab | Allow | **Deny** | **Deny** | **Deny** | `SQLLAB_ONLY_PERMISSIONS` only in Admin and `sql_lab`; `PUBLIC_EXCLUDED_VIEW_MENUS` |
| Add, edit, delete database connections | Allow | **Deny** | **Deny** | **Deny** | `Database` in `READ_ONLY_MODEL_VIEWS`: non-read permissions admin-only |
| Import and export dashboards, alerts and reports, CSV upload | Allow | Allow | **Deny** | **Deny** | `ALPHA_ONLY_VIEW_MENUS`, `ALPHA_ONLY_PMVS` (upload also needs the database's `allow_file_upload`) |
| Row-level security rules | Allow | **Deny** | **Deny** | **Deny** | `ADMIN_ONLY_VIEW_MENUS` |
| User and role administration, access requests, action log | Allow | **Deny** | **Deny** | **Deny** | `ADMIN_ONLY_VIEW_MENUS`, `ADMIN_ONLY_PERMISSIONS` |

Data scope is not enforced below Superset: every Superset query reaches Trino
as the stage runtime principal ([`identity-callers.md`](identity-callers.md),
known limitations). `schema_access` limits what the Superset UI offers, not
what a connection can read.

### Claim to role (D, mechanism **V** from FAB 5.0.2)

| Setting | Value |
| --- | --- |
| `AUTH_TYPE` | `AUTH_OAUTH`, one provider named `olf`. With an `internal_url` (Dex) Authlib is given `issuer` and the authorize URL on `issuer_url`, and the token, keys and userinfo URLs on `internal_url`; an `external` issuer is discovered (`server_metadata_url`). `authlib` comes with the base image |
| Client secret | `secretKeyRef` env, `configOverrides` reads `os.environ`, nothing inline. Superset runs per stage but the contract Secret is in the shared namespace and a `secretKeyRef` cannot cross namespaces (**V** `environments/local/main.tf`), so the Secret is replicated into each analytics stage namespace, as the ingestion-bot Secret is. OpenMetadata runs in the shared namespace and needs no copy |
| User info | Register an `oauth_user_info_getter` from `FLASK_APP_MUTATOR` (FAB's own providers read only `groups`): read the claim named by `role_claim` from the ID token, string or list, and return it as `role_keys`. No claim name appears in Superset code except through the contract. The username is namespaced (`oidc-<preferred_username>`): `auth_user_oauth` finds a user by username and, with sync on, rewrites its roles (**V**), so an issuer user named `admin` must not resolve to the local `admin` account |
| `AUTH_ROLES_MAPPING` | Expanded from the contract: every claim value of `role_mapping[r]` maps to the grant of `r`: `platform-admin` to `["Admin"]`, `data-engineer` to `["Alpha"]`, `analyst` to `["Gamma", "olf_data_access"]`, `viewer` to `["Public", "olf_data_access"]`. Several roles give the union (**V** `get_roles_from_keys`), consistent with monotonic grants |
| `AUTH_ROLES_SYNC_AT_LOGIN` | `True`: a returning user's roles are replaced at every login, so a removed role is removed (**V** `auth_user_oauth`) |
| `AUTH_USER_REGISTRATION` | `True`; `AUTH_USER_REGISTRATION_ROLE = "olf_no_access"`. FAB adds this role on top of mapped ones for every user (**V** `_oauth_calculate_user_roles`), so it must carry nothing. A user with no mapped role therefore signs in with no permission instead of being refused |
| No recognised role | The perimeter answers first with the role-restricted 403 (ADR 0014), and Dex's GitHub connector refuses a user in no mapped team. Superset itself no longer refuses: such a user signs in holding only `olf_no_access`, so every Superset page answers with its native 403 |

### Local administrator and automation (class 2)

| Item | Today | Target |
| --- | --- | --- |
| `admin` login form | Chart `init.createAdmin`, with the password from Secret `superset-credentials` (#400) | Under `AUTH_OAUTH` the browser path has no password handler: `SupersetAuthView` serves GET only and `AuthOAuthView` has no password route (**V**); that the page shows no form is **T**. Keep a database user only for automation |
| REST login used by `olf infra report import`, e2e, and the OpenMetadata Superset connection | `provider: "db"` on `/api/v1/security/login` | **V** `api.py` selects the `db` provider without checking `AUTH_TYPE`, so it keeps working. **T** on the running stack |
| Identity | `admin` | A dedicated `olf-automation` Admin user for import and e2e; a separate Alpha user for the OpenMetadata connection (read-only endpoints; **T** which role suffices). Passwords from a Secret created by the bootstrap Job (#181), referenced by `secretKeyRef`. The chart's `create-admin ... \|\| true` does not change an existing password, so the init script must use `fab reset-password` or a new user (**T**) |
| Collision | n/a | Role sync never touches database users (**V** it runs only in `auth_user_oauth`), and the namespaced OIDC username keeps the two apart |

### Sessions (D, mechanism **V**, behaviour **T**)

The cookie is a signed Flask session. Flask 2.3.3 rejects any session cookie
older than `PERMANENT_SESSION_LIFETIME`, permanent or not, and re-signs the
cookie whenever the session is modified or, for permanent sessions, on every
request when `SESSION_REFRESH_EACH_REQUEST` is true (**V** `open_session`,
`should_set_cookie`). Superset does not set either option, so the default
lifetime is 31 days.

| Setting | Value | Why |
| --- | --- | --- |
| `PERMANENT_SESSION_LIFETIME` | 15 min | Upper bound on cookie age |
| `SESSION_REFRESH_EACH_REQUEST` | `False` | Stops the every-request refresh |
| Absolute-age check | A `flask_login.user_logged_in` handler stores `olf_login_at` in the session at an issuer login; a `before_request` hook logs the user out when older than 15 min | Re-signing on any session write (CSRF token, flash message) would otherwise slide the bound. The stored value is inside the signed cookie, so replaying an old cookie fails the check. This is what makes the bound non-sliding |
| Login page | Superset 7's own, with one provider button | Expiry sends the user to the login page; one click goes through the issuer, which answers silently while the SSO session lives, and `AUTH_ROLES_SYNC_AT_LOGIN` re-reads the claim |
| Logout | `/logout/` is in the platform logout chain (#176) | Policy: platform-wide |

Bounds for Superset: role **change** (demotion) takes effect within 15 min
(forced re-login). **Disable** and role **removal**: the perimeter refuses within
5 min, before the native session matters. **T**: that continuous activity does
not extend the session, and that expiry and re-login are invisible to the user.

## OpenMetadata

### Native roles and policies in 1.13.6

| Canonical grant | Native implementation | Source |
| --- | --- | --- |
| `Admin` | The user flag `isAdmin`. Not a role row. `authorizeAdmin` checks `subject.isAdmin()`; authorization reads the database user (`roles`, `teams`, `isAdmin`), never the token | **V** `DefaultAuthorizer`, `SubjectContext` |
| `write` | Built-in role `DataSteward`, policy `DataStewardPolicy`: `ViewAll`, `EditDescription`, `EditDisplayName`, `EditLineage`, `EditOwners`, `EditTags`, `EditTier`, `EditGlossaryTerms`, `EditCertification`, `Trigger`. No `Create`, no `Delete` | **V** seed `DataSteward.json`, `DataStewardPolicy.json` |
| `read` | **No built-in role.** `DataConsumer` is not read-only: it adds `EditDescription`, `EditTags`, `EditGlossaryTerms`, `EditTier`, `EditCertification` to `ViewAll`. Read-only is the Organization baseline with the two changes below, and no user-level role | **V** `DataConsumerPolicy.json`, `OrganizationPolicy.json` |

Baseline: every user belongs to team `Organization`, created with policy
`OrganizationPolicy` and **default role `DataConsumer`**, so every user
inherits `DataConsumer` (**V** `TeamRepository.initOrganization`). The policy
also lets anyone set the owner of an unowned entity (`NoOwner-Rule`), and an
owner holds every operation on the entity (`Owner-Rule`). Left alone, an
`analyst` or `viewer` can edit descriptions, tags and tiers on all assets and
take ownership of any unowned one, which is not `read`. The bootstrap must
therefore (**D**; that the system team and policy accept the patch is **T**):

1. set `Organization` default roles to empty;
2. remove `OrganizationPolicy-NoOwner-Rule`.

With those, `read` is exactly `OrganizationPolicy-ViewAll-Rule`.

### Allowed and denied actions

| Action | platform-admin (`isAdmin`) | data-engineer (`DataSteward`) | analyst (baseline) | viewer (baseline) | Basis |
| --- | --- | --- | --- | --- | --- |
| Discovery: search, browse, view assets and lineage | Allow | Allow | Allow | Allow | `ViewAll` in `OrganizationPolicy` |
| Edit description, tags, glossary terms, tier, certification | Allow | Allow | **Deny** | **Deny** | `DataStewardPolicy-EditRule`; denied only after baseline change 1 |
| Edit display name, lineage; run ingestion pipelines (`Trigger`) | Allow | Allow | **Deny** | **Deny** | Same rule and `TriggerRule` |
| Change owners | Allow | Allow | **Deny** | **Deny** | `EditOwners` in `DataStewardPolicy`; denied for others only after baseline change 2 |
| Create or delete entities (services, domains, glossaries, tables) | Allow | **Deny** | **Deny** | **Deny** | No `Create` or `Delete` outside admin and bot policies. Decision 3 |
| Roles, policies, teams, users, bots, settings | Allow | **Deny** | **Deny** | **Deny** | No role grants `Create` on these; `authorizeAdmin` endpoints need the flag |

Known path outside the roles: `Owner-Rule` gives an entity's owner `All` on it
whatever the owner's role. A data engineer demoted to `analyst` who still owns
assets keeps full control of them until ownership is reassigned (decision 4).

### Claim to role: the native mechanism cannot be used (D)

| Mechanism in 1.13.6 | Why it fails |
| --- | --- |
| `useRolesFromProvider` | Reads the `roles` claim only; values must be OpenMetadata role names, and `Admin` for the flag. Canonical values (`data-engineer`) are not those names, so an issuer-side mapper would translate them: issuer-specific configuration. `reSyncUserRolesFromToken` never clears `isAdmin` and ignores an empty claim (**V**), so an admin-to-lower-role demotion and a stale role both survive. It runs only when the UI calls `/users/loggedInUser`, no bound (**V** `UserResource`, **T** how often) |
| Team claim mapping | Adds team membership, never removes it (**V** `assignTeamsFromClaim`), and `conf/openmetadata.yaml` exposes no setting for the claim name |
| `defaultOAuthRole` | Applies once, to a new user (**V**); the chart does not expose it |

**As built (#25): OpenMetadata authenticates through the issuer and a CronJob
assigns roles.** The browser flow creates the user at first login
(`enableSelfSignup: true` is required, **V** `getOrCreateOidcUser`) with the
baseline only; `useRolesFromProvider` stays `false`.

| Step | Detail |
| --- | --- |
| Job | `openmetadata-role-sync`, every 5 minutes, applied by `olf infra openmetadata deploy-metadata` (ADR 0014 D11; design and image choice in [the perimeter and identity adapter page](identity-perimeter-and-adapter.md#openmetadata-role-sync)). It sets `isAdmin` for `platform-admin`, the `DataSteward` role for `data-engineer`, and neither for `analyst` and `viewer` or for a user in no mapped team |
| Source | the members of the mapped GitHub teams, read with the GitHub App's installation token; the join key is the lower-cased `login` |
| Identity | the class-2 OpenMetadata automation bot, over the in-cluster Service |
| Gap | A role change in GitHub reaches OpenMetadata at the next run, at most 5 minutes plus the run (test OM-7); this is the normal path, not an exception |
| External issuer, authentication off | no sync. OIDC alone does not enumerate users, so `platform-admin` and `data-engineer` users of an `external` issuer stay at the read baseline. Parity is outside v0.5 qualification (#25) |
| Observe | `kubectl -n olf-system get cronjob openmetadata-role-sync`; the last Job's log lists the logins changed, never a token |

### Local administrator and automation (class 2)

| Item | Target |
| --- | --- |
| `admin@open-metadata.org` / `admin` | Unusable under `custom-oidc` (**V**, finding 8). The `admin` user stays in the database with no credential and is demoted (`isAdmin` cleared by `deploy-metadata`); `adminPrincipals` is empty, because the principal is derived from claims and listed users are re-flagged admin on every start (**V** `UserUtil.createOrUpdateUser`; the exact claim derivation is **T**) |
| Bot tokens | `publicKeys` keeps OpenMetadata's own JWKS URL beside the issuer's (**V** `MultiUrlJwkProvider`), so bot JWTs, which are signed by OpenMetadata, keep validating. `ingestion-bot` should keep working for Floe and Dagster (**T**, acceptance item of #25) |
| `olf` and its bootstrap | Replace email and password login with a dedicated admin automation bot (`olf-automation`) whose JWT is stored in a Secret created in cluster if missing (#181). `IngestionBotPolicy` denies `EditDisplayName`, so `ingestion-bot` is not a drop-in (**V**). The bot exists only after OpenMetadata starts, and creating it needs an admin token, which basic login no longer provides. **Prerequisite (T):** OpenMetadata's own JWKS stays trusted, and the local values point `jwtTokenConfiguration` at `./conf/private_key.der`, files the image provides; if they are the image's shared defaults, anyone holding them can sign a token for any user, including this admin bot. Generate a per-deployment RSA keypair in cluster (#181) and mount it before the bot is made admin. **Decided (decision 6):** install with `provider: basic`, let the Job create the bot and Secret, then upgrade the release to `custom-oidc`. Sequencing on a fresh install is the main implementation risk (**T**) |
| OpenMetadata to Superset | The service connection stores a Superset username and password; it moves to the Superset ingestion user above |

### The quality-writer bots

Each governed stage publishes its quality results as its own bot,
`olf-quality-writer-<stage>` (ADR 0007 D13). Every bot holds one role,
`OlfQualityWriterRole` (`tools/olf/olf/infra/openmetadata/_quality_writer.py`),
whose policy grants what the publisher's routes are authorized against on
2.1.2 and nothing else:

| Resource | Operations |
| --- | --- |
| Tables | `ViewBasic`, `ViewTests`, `CreateTests`, `EditTests` |
| Test definitions | `Create`, `EditAll` |

On 2.1.2 `CreateTests` on the table creates a new test case and `EditTests`
updates one and adds its results. The role has no other edit on a
table, so a description, tag or lineage edit answers 403; the Full e2e
(`tools/olf/olf/infra/e2e/_quality_writer.py`) asserts the description and
lineage refusals with the stage's own token. It has no `ViewAll`, which would
match a table's sample data and a case's failed rows. A bot that OpenMetadata
creates also gets `DefaultBotRole`, whose `DataConsumerPolicy` allows
description and tag edits on every resource, so the bootstrap removes that
role. Policies cannot match a table's FQN, so the role does not keep stages
apart: the stage boundary is the stage's ops-bucket key and its pass's
database root.

The bootstrap reconciles the bots on every deploy and keeps a token that still
works. With governance off for every stage, `olf infra deploy` deletes every
stage's quality-writer Secret and the ingestion-bot Secret and its copies, and
the bots only while OpenMetadata still answers; the next governed bootstrap
rotates or deletes a bot left without a Secret.

### Sessions (V from source, T on the stack)

OpenMetadata authenticates API calls with the **issuer's ID token** as bearer
(`JwtFilter` verifies it against the issuer's JWKS and rejects an expired one).
The server-side HTTP session holds only the refresh credentials; every
`/auth/refresh` and every login that finds credentials calls the issuer's
refresh-token grant (**V** `getUserCredentialsFromSession`, `renewOidcCredentials`).

| Setting | Value | Why |
| --- | --- | --- |
| `oidcConfiguration.sessionExpiry` | Leave default. Values under 3600 are ignored and the 7-day default applies (**V**). It is an idle timeout (**V** `setMaxInactiveInterval`) | 15 min is not reachable here, and the session holds no authority of its own |
| `oidcConfiguration.tokenValidity` | `"900"` | Only used when a refresh response has no `id_token`, when OpenMetadata mints a token itself (**V**). Default is 3600 s, which would exceed 15 min |
| `oidcConfiguration.maxAge` | `""` | Default `"0"` is sent as `max_age=0` (**V** `buildLoginParams`), which asks the issuer to re-authenticate every time (OIDC Core 3.1.2.1), defeating silent renewal |
| `oidcConfiguration.promptType` | `""` | Default `consent`; **T** the issuer ignores it for a client without consent (Dex shows no approval screen, `skipApprovalScreen`) |
| `authentication.enableAutoRedirect` | `true` (env `AUTHENTICATION_ENABLE_AUTO_REDIRECT`, via `extraEnvs`) | No provider button |
| Client secret | `oidcConfiguration.clientSecret.secretRef/secretKey` from the contract | **V** chart renders `OIDC_CLIENT_SECRET` from a Secret |

Bounds for OpenMetadata: **disable** or session end: the next refresh at the
issuer is refused, and the ID token (5 min) and perimeter (5 min) expire first,
so at most 5 min. **T**: that Dex refuses the refresh for a user no longer in a
mapped team and that its refresh response includes `id_token` (the perimeter side was measured, see `identity-sessions-and-recovery.md`). Role **change**: bounded by
the role sync, not by the session (above). This is the documented exception to the 15 min native bound, and the
reason is that authorization lives in the OpenMetadata database, not in the
token.

## Test plan

Each case signs in as the role, acts through the service's own API with that
session, and asserts the status (2xx or 403). `Checked by` says what covers it
today; no check carries these ids. The `check_*` functions are part of
`olf infra e2e run --env local`. Those that sign a person in run only where Dex
points at the throwaway GitHub stub (`e2e/_identity_github.py`). `test_*` are
unit tests against fakes, not a running service.

| ID | Actor | Action | Expect | Checked by |
| --- | --- | --- | --- | --- |
| SS-1 | viewer | List and render a published dashboard; chart data call | Allow | Partly: `check_native_sso` (viewer may read dashboards), `check_person_chart_data` (chart data as viewer on UAT and PROD, as analyst on DEV). Nothing renders one |
| SS-2 | viewer | Create a chart; open SQL Lab; add a database; list users | Deny each | Partly: `check_native_sso` (no dashboard or dataset write) |
| SS-3 | analyst | Create a chart on a granted dataset; create a dataset; open SQL Lab | Allow, deny, deny | Partly: `check_native_sso` (no dataset write) |
| SS-4 | data-engineer | Create a dataset; import a dashboard; open SQL Lab; add a database | Allow, allow, deny, deny | No automated check |
| SS-5 | platform-admin | Open SQL Lab; add a database; list users | Allow each | No automated check |
| SS-6 | Each role | Read the role set Superset stored for the user | Equals the table row (catches a mapped-but-wrong role) | Partly: `check_native_sso` (analyst and viewer: dashboard and dataset permissions, not the stored role set) |
| SS-7 | platform-admin demoted to viewer, session open | Admin-only call after the session age passes 15 min; and with continuous activity throughout | Deny; the activity must not extend it | Partly: `test_the_session_ends_fifteen_minutes_after_login_however_active_it_is` (the session bound). No automated check of the demotion |
| SS-8 | data-engineer role removed | Request through the perimeter; then the stale native session | Perimeter 403 within 5 min; native cookie refused by 15 min | No automated check |
| SS-9 | An identity Dex admits that carries no Superset role, perimeter bypassed by port-forward. No current fixture provides it: the stub's no-team login is refused by Dex at its callback (`e2e/_perimeter.py`), so it never reaches Superset | Complete the Superset login | Native 403 page, no redirect loop; the session holds only `olf_no_access` and every Superset page is denied | No automated check |
| SS-10 | Two users on one browser, logout between | Second user reads first user's data | Deny (no surviving session) | No automated check |
| SS-11 | Automation | `olf infra report import` and the OpenMetadata Superset ingestion run with SSO on | Succeed unattended | Partly: `check_superset_dashboards` finds the dashboards the deploy imported. Nothing checks the ingestion run |
| OM-1 | viewer, analyst | Search and read an asset | Allow | Partly: `check_platform_reads` lists domains and data products with each role's token. No search |
| OM-2 | viewer, analyst | Edit description, tags, tier; set owner on an unowned asset | Deny each (proves baseline change 1 and 2) | No automated check |
| OM-3 | data-engineer | Edit description, tags, owner, lineage; create a service; create a role | Allow, allow, allow, allow, deny, deny | No automated check |
| OM-4 | platform-admin | Create a role; read a setting | Allow | No automated check |
| OM-5 | platform-admin moved to an `analyst` team, then the role sync | Admin-only call, immediately and after 15 min | Deny both | Role change only: unit test `test_reconcile_grants_demotes_and_revokes`. Full path: by hand, not yet run |
| OM-6 | data-engineer moved to a `viewer` team, then the role sync | Edit a description | Deny, with no new login | Role change only: unit test `test_reconcile_grants_demotes_and_revokes`. Full path: by hand, not yet run |
| OM-7 | Role changed in GitHub, before the role sync runs | Read the user's OpenMetadata roles before and after the role sync | Stale before, correct after; exposure recorded | Role after the sync only: unit test `test_reconcile_grants_demotes_and_revokes`. Stale before it: by hand, not yet run |
| OM-8 | User disabled | Any call after the ID token expires | Refused within 5 min; refresh logged as refused | No automated check |
| OM-9 | Anyone | `POST /api/v1/users/login` with `admin@open-metadata.org` / `admin` | 403 | No automated check |
| OM-10 | Automation | `olf infra openmetadata deploy-metadata`, `olf infra openmetadata bootstrap`, ingestion-bot run, Dagster and Floe lineage with SSO on | Succeed unattended | Partly: `check_openmetadata_redeploy_is_idempotent` (metadata deploy), `check_openmetadata_crawled_descriptions` (crawl), `check_openmetadata_assets` (Gold lineage) |
| OM-11 | Issuer user whose principal is `admin` | Sign in | Not an admin | Partly: `test_the_local_admin_is_demoted_once`. Nothing signs in as that principal |
| OM-12 | Anyone | Read `Organization` default roles and `OrganizationPolicy` rules | Default roles empty, no `NoOwner-Rule` (fails after an upgrade that re-seeds them) | `test_removes_every_default_role_and_each_no_owner_rule`. No check reads a running stack |

**SS-7** can be produced with the stub. Sign in to Superset as platform-admin,
then replace the stub with one that has the same login in the viewer team only
(starting `github_stub()` with that map replaces the pod). The open session
keeps `Admin`, and activity does not extend it: Superset ends it 15 minutes
after its sign-in. The change shows at the next sign-in, which reads the teams
again and stores the viewer role.

**OM-5 to OM-7** cannot be produced with the stub. OpenMetadata's roles come
from the `openmetadata-role-sync` CronJob, which reads team members as a GitHub
App, and the stub serves only what Dex calls. The e2e's `github-oauth-app`
Secret has no `app-id`, so its deploy installs no CronJob. The full path needs
a stack signed in against a real GitHub organization with the App installed.

## Decisions

Maintainer decisions for v0.5-alpha.

1. **SQL Lab is Admin-only.** `sql_lab` is not added to `data-engineer`;
   `release/identity-roles.yaml` and ADR 0014 stay unchanged. Revisit through
   the matrix in a later milestone.
2. **`olf` assigns OpenMetadata roles.** The role sync does it, a CronJob that
   the deploy installs. With roles in GitHub (ADR 0018) there is no `olf` command at
   the moment of a change, so a scheduled in-cluster run is needed to bound how
   long a changed role is stale (OM-7); its interval and the GitHub credential
   it reads teams with are open, decided with the Dex adapter. An OpenMetadata
   upgrade that reads a configurable claim would remove the sync.
3. **`write` cannot create or delete entities.** `DataSteward` edits metadata
   only; accepted, to keep the grant a built-in role.
4. **Ownership outlives a role.** `Owner-Rule` stays for v0.5. Demotion and
   offboarding must reassign owned assets; the procedure belongs to the #177
   "owned objects" deliverable.
5. **The bootstrap patches `Organization` and `OrganizationPolicy`.**
   Acceptable for local qualification. With sign-in on, every bootstrap applies it again,
   so the next deploy repairs an upgrade that re-seeds them. No check reports
   it (OM-12).
6. **First-boot automation credential: option (a).** Install with
   `provider: basic`, let the bootstrap create the automation bot and its Secret,
   then flip the release to `custom-oidc`. **Superseded by #25 slice b:** the
   release stays `basic` and `deploy-metadata` applies `custom-oidc` through the security
   configuration API (top of this file). Decrypting the seeded bot token with
   `fernetkey` is rejected.

## Not claimed

Marked **V** items were read in the named source at the pinned version, not
executed, and **T** items were not run on a stack when this was written; the
test plan above says which of its cases are checked. The OpenMetadata role-sync
decision record on `main` (2026-10-13) was read for context only, because it
postdates 1.13.6. The Dex side for these consumers (returning `id_token` on
refresh, emitting the role claim in the ID token the way each client reads it)
is unverified; only the perimeter revocation bound was measured, in the
session policy.
