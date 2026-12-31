# Caller and credential inventory

Every authentication path on the local stack, classified into exactly one class
(#178). Written from the tree before the v0.5 identity work and updated for
what it built: Dex with GitHub, the perimeter (#176), Superset and OpenMetadata
sign-in with role sync (#25), the Trino Web UI (the fixed user `olf-web` behind
the perimeter), per-class workload credentials,
default-deny network policy (#46), and `olf infra break-glass` with its drills. Rows
state what the code does. Where a fact was not checked on a running cluster the
cell says **to verify**.

## Classes

| Class | Who | Governed by | Never |
| --- | --- | --- | --- |
| 1. Human | A person reaching a service UI through the issuer | Canonical roles, enforced at the perimeter (ADR 0014) | Used by an automated path |
| 2. Workload / automation, no cloud API | A pod calling another component, or `olf` and CI calling the cluster | A service credential from a Secret, or Kubernetes RBAC | A human account; routed through the perimeter; a member of a canonical role |
| 3. Cloud workload | A pod calling a cloud API (S3, Glue, Secrets Manager) | Cloud IAM through Pod Identity / workload identity (#45) | A canonical role |

Classification rule: the class belongs to the operation. A caller that reaches
a service **through the issuer** is class 1. A caller that authenticates with a
service credential or Kubernetes RBAC is class 2, whether it runs in a pod or
on a workstation, and even when a person started it. `olf infra` commands and CI
are therefore class 2 with Kubernetes RBAC as their identity; `olf` commands
that need no permissions (`init`, `check`, `project validate`) have none. The
platform commands sign a person in through Dex and are class 1: `olf query` is
the one that reaches data
([ADR 0020](../../adr/0020-infrastructure-common-and-platform-cli-surfaces.md)).
`olf infra query` runs the same SQL as the stage's workload user and stays
class 2.
The command paths in the rows below are the earlier top-level ones, which still
work as hidden aliases of `olf infra ...`. (Interpretation of #178 for
out-of-cluster callers; confirm.)

Class 3 is inventoried for clarity only. Exercising cloud credentials or their
rotation is outside this milestone.

## Paths

Columns: caller location; endpoint and transport; credential or RBAC boundary;
principal and stage scope; Secret reference; rotation.

### Class 1

| Path | Caller | Endpoint / transport | Credential | Scope | Secret | Rotation |
| --- | --- | --- | --- | --- | --- | --- |
| Browser through the perimeter (#176) | Person's browser | `https://<service>.<base_domain>` via Traefik, forwardAuth to oauth2-proxy | Issuer login, perimeter cookie | Canonical role against `shared.identity.roles`, every enabled stage | None (cookie secret in [identity-credentials.md](identity-credentials.md)) | Session policy in [identity-sessions-and-recovery.md](identity-sessions-and-recovery.md) |
| Browser to Superset / OpenMetadata native OIDC (#25, built) | Person's browser | Same route; the app redirects to the issuer | Issuer login, native session | Role claim mapped by the role model | Client Secrets `dex-client-superset` / `-openmetadata` | Client rotation runbook |
| A person's own queries (`olf query`, [ADR 0019](../../adr/0019-data-plane-authorization-deferral.md)) | Workstation | `https://trino-<stage>.<base_domain>/v1/statement` via Traefik (the `query_api` route at the `viewer` floor), where the perimeter checks the token; Trino has no authentication of its own, and the stage's `lakehouse_<stage>` catalog passes the token to Polaris | Dex ID token for the public `olf-cli` client, from `olf login`, as the bearer and as the `token` extra credential | Trino user is the token's e-mail, the stage catalogs only; Polaris grants the role's `data_access` row, and storage reads use credentials it vends per table, or the stage's key on a store without STS ([D4](../../adr/0019-data-plane-authorization-deferral.md)) | None: a mode-0600 session file under `OLF_HOME` | ID token 5 min, refreshed from the session |

### Class 2: `olf`, CI and workstation

| Path | Caller | Endpoint / transport | Credential / boundary | Scope | Secret | Rotation |
| --- | --- | --- | --- | --- | --- | --- |
| Platform and bootstrap (`olf infra deploy`, `destroy`, `check`, `diagnostics`) | Workstation or CI runner | Kubernetes API through kubeconfig; Terraform, Helm, kubectl | Kubernetes RBAC; the local kind kubeconfig is cluster-admin | Whole cluster | None | Kubeconfig lifecycle belongs to the cluster |
| Revision and activation store (`olf infra project build`, `deploy`, `status`, `revision inspect\|verify`) | Workstation or CI | `kubectl port-forward` to the SeaweedFS Service (`s3.port_forward_client`); credentials read by `k8s.secret_value` | RBAC (`secrets` get, `pods/portforward`) plus an S3 key | The ops-bucket Secret named by the contract, default `seaweedfs-s3-creds`: the SeaweedFS S3 admin key, not a stage key (**to verify** against the contract) | `seaweedfs-s3-creds`, keys `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Terraform-generated; residual debt |
| Catalog reconciliation (`olf infra catalog sync-namespaces`) | Workstation or CI | `kubectl port-forward` to Polaris | OAuth client credentials of the Polaris `deployer` principal | Deployer principal's catalog roles: `CATALOG_MANAGE_METADATA` on its stage catalog, plus `CATALOG_MANAGE_ACCESS` when people sign in, to grant `olf-gold-read` on Gold namespaces (ADR 0019) | `polaris-deployer-creds` (name from the contract) | `olf`'s Polaris bootstrap |
| Metadata reconciliation (`olf infra openmetadata deploy-metadata`) | Workstation or CI | `access.service_url`: the ingress route when the contract has routes (the local default), a port-forward otherwise, with `OLF_PORT_FORWARD=1`, or for a route behind an enabled perimeter | The admin bot `olf-automation`, JWT in Secret `openmetadata-automation-bot`, with sign-in on or off; the native admin login (`OPENMETADATA_ADMIN_EMAIL`, default `admin@open-metadata.org`; the password is read from Secret `openmetadata-admin` unless `OPENMETADATA_ADMIN_PASSWORD` is set) is used by the bootstrap to create the bot, and by this command only while the Secret does not exist yet. It stops working once sign-in is on | Instance-wide admin | `openmetadata-automation-bot`, key `OPENMETADATA_AUTOMATION_JWT` | None |
| Superset report deployment (`olf infra report import`) | Workstation or CI | Same `access.service_url` | Superset native admin login; the password is read from Secret `superset-credentials` in the stage namespace unless `SUPERSET_ADMIN_PASSWORD` is set | Instance-wide admin | None; generated per stage | None |
| Workstation e2e (`olf infra e2e run`) | Workstation | kubectl exec and run, and port-forwards (Trino CLI pod, Dagster, portal) | RBAC; the Trino CLI runs in the stage's coordinator pod as `--user olf-<stage>-runtime` on the plain HTTP listener, with the stage processing principal's client id and secret on stdin, from which it mints the Polaris token it sends as the `token` extra credential; its isolation probes send no token and another stage's token ([ADR 0016](../../adr/0016-trino-workload-authentication.md)). The perimeter check uses the ingress hostnames and signs in through Dex's GitHub connector against a stub GitHub the e2e runs in `olf-system`, as one stub user per mapped role | Creates and deletes the stub pod, Service and certificate; no real account | None: the stub accepts any code | None |
| CI (`.github/workflows/local-full-e2e.yml`) | GitHub runner | The same `olf` commands against a kind cluster created on the runner | The ephemeral cluster's kubeconfig. The only GitHub secret the workflow uses is `GITHUB_TOKEN`, for the registry | Ephemeral cluster | None for platform credentials | Cluster is discarded |

### Class 2: in-cluster

| Path | Caller | Endpoint / transport | Credential / boundary | Scope | Secret | Rotation |
| --- | --- | --- | --- | --- | --- | --- |
| Superset to Trino | Superset pod, stage namespace | `trino:8080` ClusterIP, plain HTTP | No Trino credential: the SQLAlchemy URI carries no user and no password (`trino://<host>:<port>/lakehouse_<stage>`). Each viewer's own Dex token, from Superset's per-user Trino sign-in, is sent as the `token` extra credential ([ADR 0019](../../adr/0019-data-plane-authorization-deferral.md) D11) | Polaris grants the viewer's role its `data_access` row | None | The viewer's token, refreshed by Superset |
| dbt to Trino (Dagster run pod) | Run pod | Same Trino Service, plain HTTP | `OPENLAKEFORGE_DBT_TRINO_USER` is `olf-<stage>-runtime`, with no password; the stage's Polaris token is sent as the `token` extra credential (`X-Trino-Extra-Credential`) | Polaris grants the stage processing principal | `floe_credentials_secret_name`, for the Polaris token | Rotate the Polaris principal |
| Trino to Polaris | Trino pod | Polaris REST in the shared namespace | Every table request carries the caller's own Polaris token, the `token` extra credential; the catalog's own OAuth client credentials, principal `trino-catalog-<stage>`, serve only the configuration call ([ADR 0019](../../adr/0019-data-plane-authorization-deferral.md) D9) | None: `trino-catalog-<stage>` holds no catalog role. With authentication off it serves every request and holds `CATALOG_MANAGE_CONTENT` on its stage catalog | `trino_credentials_secret_name` (`polaris-<stage>-trino-catalog-creds`), keys `POLARIS_CLIENT_ID` / `_SECRET`, in Trino's namespace | Rotate the Polaris principal; `olf`'s bootstrap then restarts Trino. Where Trino runs in the stage namespace (local), a missing Secret is rewritten by rotating the principal; on a shared coordinator the bootstrap stops until it is restored. A create interrupted before its Secret was written (a `-bootstrap-pending` marker) is rotated |
| Floe runner to Polaris | Floe Job | Polaris REST | OAuth client credentials of the stage's processing principal | One stage catalog | `floe_credentials_secret_name`, keys `POLARIS_PROCESSING_CLIENT_ID` / `_SECRET`, in the stage namespace (the Secret dbt reads) | Rotate the Polaris principal. A stage namespace recreated on re-enable has lost the Secret, so `olf`'s bootstrap rotates the principal and writes a new one |
| Floe to SeaweedFS | Floe Job | S3 API on the in-cluster Service | Per-stage S3 key ([ADR 0019](../../adr/0019-data-plane-authorization-deferral.md) D4) | One stage's buckets | Stage S3 Secrets | Terraform-generated |
| Trino to SeaweedFS | Trino pod | S3 API on the in-cluster Service | No key: the credentials Polaris vends for the table through STS `AssumeRole`, scoped to its location ([ADR 0019](../../adr/0019-data-plane-authorization-deferral.md) D4) | One table, read-only or writable by the caller's Polaris grant | None | Vended credentials last 15 minutes |
| OpenMetadata to the catalog | The OLF-owned `openmetadata-trino-ingestion` and `openmetadata-trino-profiler` Jobs and their CronJobs | The crawl: Polaris; the profiler, and the crawl on AWS Glue: Trino as user `openmetadata` | On Polaris, each Job mints a Polaris token from the `openmetadata` principal's client credentials. The crawl sends it to Polaris, the profiler to Trino as the `token` extra credential, over plain HTTP with no password ([ADR 0016](../../adr/0016-trino-workload-authentication.md)). The bootstrap grants that principal `TABLE_READ_DATA` and the property reads on every stage catalog. On AWS Glue, neither Job mints or sends a Polaris token | All stage catalogs, read | On Polaris, `polaris-om-creds` in the shared namespace, copied beside each governed stage's coordinator, where the Job runs | On Polaris, rotate the Polaris principal |
| OpenMetadata quality writer (`olf-quality-writer-<stage>`) | The stage's `quality-reconciler-<stage>` CronJob pod, `olf-system`, and `olf infra openmetadata quality-sync` | OpenMetadata API, test definitions, cases and results | Bot JWT, sent as a bearer token | One role: `ViewBasic`, `ViewTests`, `CreateTests` and `EditTests` on tables, `Create` and `EditAll` on test definitions; no other edit ([ADR 0007](../../adr/0007-governance-and-lineage.md) D13) | `openmetadata-quality-writer-<stage>`, key `OPENMETADATA_QUALITY_WRITER_JWT`, in `olf-system` | The OpenMetadata bootstrap mints a token only when the stored one stops working, and deletes the bot and Secret of a stage that loses governance. With governance off for every stage, `olf infra deploy` deletes every stage's Secret, and the bots too while OpenMetadata still answers; a bot OpenMetadata comes back with is rotated or deleted by the next governed bootstrap |
| OpenMetadata ingestion bot | Floe and Dagster pods, governed stages | OpenMetadata API (OpenLineage) | Bot JWT, sent as `OPENLINEAGE_API_KEY` / Floe `secret_name` | Governed stages only | `openmetadata-ingestion-bot`, key from the contract | The OpenMetadata bootstrap keeps a token that still works and mints one otherwise; with governance off for every stage, `olf infra deploy` deletes the Secret and every stage copy. **To verify** that the bot token keeps validating once OIDC is enabled (#25) |
| Alert evaluator to the platform API (F44) | The `alert-evaluator` CronJob pod, `olf-system` | The API's Service, `platform-api:8080`, `GET /api/v1/stages/{stage}/health/services` | A projected ServiceAccount token for the audience `openlakeforge-platform-api` (ten minutes, refreshed by the kubelet), which the API checks with a TokenReview and accepts only for `system:serviceaccount:olf-system:alert-evaluator`. The principal has no canonical role; the permission matrix lists it on that one route, which makes no Dagster read ([ADR 0021](../../adr/0021-platform-api.md), decision 3). A TokenReview that cannot be made refuses the call | Every stage's health, read-only | None; the token is projected, not stored | The kubelet rotates it |
| Dagster | Pods, `olf e2e`, and anyone who can reach the Service | Dagster webserver, ClusterIP port 80, and its GraphQL API | **No native authentication or per-user authorization.** None is configured in `infra/helm/values/local/dagster.yaml`, and Dagster OSS has none. The ingress route is protected by the perimeter (#176); this in-cluster path is protected by the stage namespace's default-deny NetworkPolicy, which admits only the stage's own namespace and Traefik ([ADR 0017](../../adr/0017-local-network-policy-and-rbac.md)), and by Kubernetes RBAC for `pods/portforward` and `exec`. See [Dagster boundary](#dagster-boundary) | n/a | None | n/a |
| Dagster run launcher | Dagster pod | Kubernetes API, creating run Jobs | The pod's ServiceAccount | Jobs and pods in its own stage namespace only, and `create` on Secrets for the Floe Job's profile Secret: exception E3 in [ADR 0017](../../adr/0017-local-network-policy-and-rbac.md) | None | n/a |
| Issuer back-channel | oauth2-proxy, Superset, OpenMetadata pods | Dex's Service (`internal_url`); an `external` issuer at its public URL. OpenMetadata's code exchange still uses `https://auth.<base_domain>` through Traefik, trusting the local CA (`in-cluster-resolution` module) | Client secret at the token endpoint; JWKS is public | One client each | `dex-client-<consumer>` | Client rotation runbook |
| Datastores | Dex, Polaris, Superset, OpenMetadata | PostgreSQL | Per-service database user | Own database | `postgresql-*-creds` | Terraform-generated; residual debt |

### Class 3

| Path | Caller | Boundary | Status |
| --- | --- | --- | --- |
| AWS pods to S3, Glue | Trino, Floe, Dagster | EKS Pod Identity (`identity.aws_pod_identity`) | Contract only; not exercised here |
| Azure pods | Workload pods | `identity.azure_workload_identity_ready` | Contract only; not exercised here |

## A person's query through Polaris

How `olf query` reaches data
([ADR 0019](../../adr/0019-data-plane-authorization-deferral.md) D6, D7, D9).
The perimeter checks the token and the role floor; Trino checks nothing and
forwards the token; Polaris decides from it and vends credentials for the table
only. This path and the `olf query` row above are Trino's; with the DuckDB query
engine, `olf query` goes through the platform API instead
([CLI reference](../../reference/cli.md#query-as-yourself)).

```mermaid
sequenceDiagram
    actor P as Person
    participant O as olf query
    participant D as Dex
    participant X as Perimeter (query_api)
    participant T as Trino (stage)
    participant C as Polaris
    participant S as Object store
    P->>O: olf login, then olf query --stage prod "SELECT ..."
    O->>D: authorization code with PKCE, client olf-cli
    D-->>O: ID token (email, groups, federated_claims), refresh token
    O->>X: POST trino-prod.<base_domain>/v1/statement, Bearer and extra credential token
    X->>T: forwarded after the token and role-floor check
    T->>C: loadTable on lakehouse_prod, Bearer = the person's token
    C->>C: mixed auth: principal github, roles from groups, olf-signed-in
    C->>S: STS AssumeRole, session policy = this table's location
    C-->>T: table metadata and vended credentials, or 403
    T->>S: read the data files with the vended credentials
    T-->>O: rows, or the Polaris denial
```

Every other caller takes the same path from Trino on, with its own Polaris
token as the `token` extra credential: Superset's viewer's Dex token, the
stage processing principal's for dbt and `olf infra query`, the
`openmetadata` principal's for the profiler.

## Decision: how workstation and CI automation reach services

`olf`, `olf e2e` and CI are not pods and not people. They reach services for
functional checks (deploy a dashboard, reconcile metadata, query Trino, launch
a pipeline) by one of two paths:

1. an **RBAC-authorized `kubectl port-forward`** from the runner to the
   internal ClusterIP Service, bound to loopback; or
2. **in-cluster execution** (`kubectl exec` or a Job) that calls the Service
   by its internal name.

Never through the public hostnames and their browser redirects, and never
authenticated as a human or service-administrator account. Who may
automate is who holds `pods/portforward` and the Secret reads in RBAC; a
claimed user name (`X-Trino-User`, a login) is not proof of identity and
is not the control.

Two cases differ:

- A test of the **perimeter or issuer itself** (redirects, role refusal,
  logout) has to use the public hostnames. It signs in through Dex's real GitHub
  connector against a stub GitHub Enterprise Server (`e2e/github_stub.py`), a
  throwaway pod that serves the e2e's **per-role test logins** and is removed
  afterwards (`e2e/_identity_github.py`). A login is a name mapped to the
  profile's `role_mapping` teams (one per mapped role, plus one in no mapped
  team who must be refused); no account is created at an issuer. They hold
  canonical roles through those teams and are never used by a deploy or pipeline
  path.
- The cloud and `issuer: external` cases are unchanged: the runner needs the
  Kubernetes RBAC and the operator-provided Secrets.

**Built.** `access.service_url` port-forwards to every route in
`shared.access.perimeter.protected_routes` when the perimeter is enabled, so
`olf infra openmetadata deploy-metadata`, `olf infra report import` and the e2e assertions
reach the internal Service and never meet forwardAuth. Only the ingress drills
in `olf e2e` pass `through_ingress=True`.

**Superset and OpenMetadata callers.** `olf` and its bootstrap use the
admin bot `olf-automation`, with sign-in on or off: once OpenMetadata accepts
issuer login, its basic login answers 403. Superset's REST `db` login is read from source to
survive; **to verify** on a running stack
([`identity-service-permissions.md`](identity-service-permissions.md)).

## Dagster boundary

Dagster OSS has no native authentication and no per-user authorization (#26).
The tree configures none. Three paths reach the same webserver and GraphQL API:

| Path | Who | What stops everyone else |
| --- | --- | --- |
| `https://dagster-<stage>.<base_domain>` through Traefik | A person | The perimeter (ADR 0014 D3): only `platform-admin` and `data-engineer` hold the `orchestration` grant in `release/identity-roles.yaml`; every other role and an unauthenticated request is refused before the request reaches Dagster. `olf infra e2e run --env local` asserts this per route (`e2e/_perimeter.py`) |
| `kubectl port-forward` to the `dagster-dagster-webserver` Service | `olf infra e2e run` (`infra/dagster_jobs.py`) and an operator | Kubernetes RBAC: `pods/portforward` in the stage namespace. The forward binds loopback, and the caller needs no session |
| The Service by its in-cluster name | Any pod | Default-deny NetworkPolicy: only Traefik and the stage's own namespace are allowed ([network policy and RBAC](identity-network-policy-and-rbac.md)) |

The two internal paths are class 2 (a workload or operator acting through
Kubernetes RBAC), not an authentication bypass that is reachable from outside
the cluster: the Service is `ClusterIP`, the only route out of the cluster is
the perimeter-protected ingress, and the kind ingress listens on `127.0.0.1`
(ADR 0013). The OpenMetadata Dagster connector is deferred
(`technical-debt.md`), so OpenMetadata does not call Dagster today.
The stage namespace's default-deny policy, not a probe, is what limits the
in-cluster path: the negative probes of `olf infra e2e run --env local`
(`e2e/_network.py`) cover PostgreSQL, Polaris, Trino, OpenMetadata and Dex, not
Dagster.

Consequence. Whoever is admitted to Dagster, by either path, has the full
Dagster capability: launching jobs with run configuration, terminating and
deleting runs, reloading code locations and toggling schedules (general
Dagster capabilities, not re-checked against the pinned 1.13.7). The pods
that run user code and runs hold the stage's storage and Polaris (Floe)
Secrets, and the OpenMetadata ingestion-bot Secret when governance is enabled
(`runtime_env_secrets` in `modules/orchestration/dagster`). Holding
`data-engineer` therefore means holding all of that, and the role should be
assigned on that basis. Canonical roles do not narrow it: the grant maps both
roles to `full`.

## Known limitations

- **Shared service accounts.** Every class-2 credential is shared by all
  users of the component it fronts. Data access no longer rests on one:
  Superset sends each signed-in viewer's own token to Trino and Polaris grants
  that person's role
  ([ADR 0019](../../adr/0019-data-plane-authorization-deferral.md) D11).
  What stays shared is what has no person behind it: dbt and Floe write as the
  stage's processing principal, and the OpenMetadata crawl reads as the
  `openmetadata` principal.
- **Trino principal is a claim.** Trino has no authentication of its own and
  accepts any `X-Trino-User`. On the local root it has no access rules either:
  every caller sends its own Polaris token as the `token` extra credential, and
  Polaris decides each table access
  ([ADR 0016](../../adr/0016-trino-workload-authentication.md)). AWS's shared
  coordinator keeps claim-based rules for Glue.
- **Polaris keeps its own client credentials.** Workloads authenticate to
  Polaris with Polaris's own client credentials, never through the issuer, so
  pipelines keep running with the issuer down
  ([ADR 0019](../../adr/0019-data-plane-authorization-deferral.md) D13).
- **Static `admin` password for Superset.** `olf infra report import` authenticates
  with it; OpenMetadata moved to the `olf-automation` bot.
- **Unattended automation with human SSO on** (ingestion, Superset to Trino,
  Floe and dbt to the catalog) is exercised by `olf infra e2e run --env local`.
