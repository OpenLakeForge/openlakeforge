# Provider Contracts

OpenLakeForge platform modules exchange provider-neutral contracts instead of
allowing runtime code or project descriptors to select infrastructure directly.
The contract is the portability boundary: the same project can use Polaris and
SeaweedFS locally or on Azure, Polaris and the provider's object storage on
Scaleway and OVHcloud, and Glue and S3 on AWS.

Terraform remains the source of physical provider values. `olf` parses those
values, validates them against the resolved Deployment Profile topology, and
derives the environment consumed by Floe, dbt, Dagster, Superset, and metadata
reconciliation. Product-owned descriptors contain logical identities only.

## Versions and deployment phases

Every Terraform root (local, `s3-cloud`, AWS, Azure) emits native `3.0.0` contracts, and
`olf` parses `3.0.0` only (`SUPPORTED_SCHEMA_VERSIONS` in
`tools/olf/olf/common/contract_validation.py`, ADR 0003 D7). A `2.0.0`
contract, left in state by a pre-v0.3 deploy, is refused with the remedy:
migrate the shared services' data out of the old `lakehouse` namespace by
hand, or start over with `--allow-stage-removal`, before redeploying the
platform phase. Unknown versions fail closed. The flat `2.0.0` shape survives
only as an export: `StageContract.as_v2_environment_contract` renders one
selected stage of a parsed v3 contract into the environment the runtimes
read.

`3.0.0` is the binding stage-aware shape, represented by strict schema, typed
parser, and fixtures in `tools/olf/tests/fixtures`. A native v3 runtime must select a
stage explicitly. No profile or project descriptor receives a bucket, catalog,
provider adapter, credential, or generated endpoint.

`olf infra deploy` has three ordered phases:

1. Foundation creates the cluster and registry.
2. Platform creates static Terraform-managed services.
3. Artifacts deploys data-project-derived images, manifests, reports, and
   metadata.

The static/dynamic boundary is between platform and artifacts. A code commit
runs artifacts only; platform never waits for project artifacts.

`olf` reads the contract from the platform root's Terraform output. A job that
deploys a project revision without that state (a CI runner, say) uses a copy
instead: `olf infra platform contract -f openlakeforge.yaml > contract.json` prints
it where the platform was applied, and `OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE`
points `olf infra project build`, `deploy` and `status` at the copy. (`olf infra e2e run`
still reads the Dagster service and code-location names from the platform's
Terraform outputs, so it needs that state.) The contract names Secrets and
their keys, never their values. A file that is named but missing or malformed fails
the command rather than reading as "not applied yet".

The file replaces the platform contract only. On AWS and Azure, `olf` also
reads the foundation's Terraform outputs (cluster, region, registry), so until
remote state lands (#132) a job there must run where the foundation state is
available, for example a self-hosted runner or a restored `OLF_HOME/state`.

## v3 contract shape

Every v3 document has these top-level fields:

- `deployment`: logical profile name, provider, and region, verified against
  `DeploymentTopology`.
- `shared`: foundation, cluster, metadata database, query, optional catalog or
  governance service, registry, ops storage, secrets, identity/access, and
  observability.
- `stages`: one entry for every enabled DEV/UAT/PROD stage, and no disabled
  stages.

A stage whose catalog is Polaris names its object store's STS endpoint in
`stages.<name>.storage.sts_endpoint`, or runs keyed (ADR 0019 D4). With an
endpoint, Trino's catalogs hold no storage key and read only with the
credentials Polaris vends through STS `AssumeRole`; SeaweedFS serves STS on its
S3 port (local, on-prem and Azure). Without one, Polaris creates the catalog with
`stsUnavailable: true` and the stage's engines read with the stage key named by
`credentials_secret_name`. The parser admits the second shape only for
`storage.s3_compatible.generic`, so a SeaweedFS stage that loses its endpoint
is refused rather than downgraded. The mode is this one field, never a
separate switch; each stage carries its own STS settings, so Polaris stages may
differ. AWS on Polaris (#681) is not qualified yet.

`storage.s3_compatible.generic` (ADR 0010 D8) is the storage binding for an S3
endpoint OLF does not run. It requires `endpoint`, `credentials_secret_name`,
`access_key_id_key` and `secret_access_key_key` (Secret references, never key
values) and `path_style_access: true`, and declares `sts_endpoint` and
`sts_role_arn` together or neither. The `s3-cloud` root emits it, keyed, for
Scaleway and OVHcloud, and the local root for your own store on on-prem. The
local root also emits it with `storage_adapter = "s3_compatible"` in its tfvars, against the in-cluster
SeaweedFS endpoint. With `storage_sts = false` as well it omits `sts_endpoint` and
`sts_role_arn`, which runs keyed mode (ADR 0019 D4) against the same endpoint.

Each stage owns its namespace, distinct Bronze/Silver/Gold storage bindings,
catalog and query bindings, orchestration, capability-dependent reporting and
governance bindings, runtime identity, activation prefix, and endpoint
references. Stage-scoped bindings (storage identity, orchestration, reporting,
governance endpoints, and the stage's own catalog endpoint) may reference only
`shared/*` or the issuing stage's own `stage/<name>/*`; a DEV binding cannot
reference PROD's. Query follows the same rule. `stages.<name>.query` carries
either its own `stage/<name>/query` service and endpoint (one Trino per stage)
or `shared/query` and the shared endpoint (AWS, Azure, Scaleway and
OVHcloud). A reference to another stage's query service is rejected, and
stage-scoped endpoints must differ between stages. A stage that deploys no
Trino adds `coordinator: none` to its query binding: the endpoint stays, and
the Polaris bootstrap removes the Trino credential an earlier deploy left and
waits for no Trino. The local root emits the stage-scoped shape (#976);
`shared.query` stays in the document until the cloud roots leave the shared one,
and the local root points it at the selected stage's coordinator.

`stages.<name>.orchestration.code_locations` carries the stage's Dagster
user-code deployments as `{name, definitions_module}` entries — the same list
every root passes to the Dagster module, which renders the webserver's
`workspace.yaml` from it. Because `dagster-user-deployments` names each Service
after its deployment, a code-location name is also an in-cluster host, so the
parser requires an RFC 1035 label -- a Service name must start with a letter,
which DNS-1123 does not require -- and a dotted Python module path, and rejects a
name declared twice within one stage. Two stages may share a name; they run in
different namespaces.

The field is optional. A `3.0.0` contract emitted before it existed resolves to
the single merged location ADR 0006 documents, which is what such a platform's
Dagster release is running; requiring it would make a code commit demand a
platform apply, across the lifecycle boundary ADR 0002 draws.

### `shared.artifact_registry`

The registry binding may offer an `image_repository`: a lowercase OCI
repository with an explicit host, without a tag, digest or credentials. The
field is optional so existing contracts remain readable. A project image
repository selected by the Deployment Profile or environment takes precedence;
the provider-owned repository is the fallback for a project with no explicit
repository. Its adapter owns publishing and making that digest available to
workloads. Descriptors and project revisions do not select an adapter.

### `shared.observability`

Carries the resolved `spec.observability` block (#332) next to the
implementation. The local root passes the applied log retention from it to the
platform API, and the e2e log-retention and metrics checks read it.

```json
"observability": {
  "ref": "shared/observability",
  "implementation": "observability.object_log_archive",
  "logs": {
    "archive": {"enabled": true, "retention_days": 30, "retention_supported": true, "supported": true},
    "search": {"enabled": false, "supported": false}
  },
  "metrics": {"enabled": false, "retention_days": 7, "retention_supported": false, "supported": false, "query_api": null, "query_url": null},
  "grafana": {"enabled": false, "supported": false},
  "alerts": {"receivers": [], "supported": false}
}
```

`enabled` is what the profile asks for; `supported` is whether the provider has
an adapter that can honour it. The local and `s3-cloud` roots (local, on-prem,
Scaleway, OVHcloud) deploy Prometheus when metrics are enabled
([ADR 0024](../adr/0024-metrics-prometheus-reference-and-read-path.md)); on AWS
and Azure a Full profile reads as `metrics.enabled: true, supported: false`. The
archive is always enabled. `alerts.supported` is `true` on those two roots,
whose alert evaluator CronJob notifies webhook receivers ([ADR 0023](../adr/0023-alert-evaluation-and-webhook-delivery.md)),
and `false` on AWS and Azure; the example above is one without receivers. `retention_days` is the retention the profile asks
for; `retention_supported` is whether anything applies it to the stored data.
`logs.archive.retention_supported` is `true` on local, and on on-prem with
SeaweedFS, where the object store expires collector archives after
`retention_days` ([ADR 0022](../adr/0022-pod-log-collection-and-archive-format.md)).
It is `false` on on-prem with your own S3 store, on Scaleway and OVHcloud, and
on AWS and Azure: nothing there sets a lifecycle rule.
`metrics.retention_supported` is `true` where Prometheus is deployed, which
deletes blocks past the retention itself. Only the archive and
metrics carry the two retention fields. `metrics` also carries the optional `query_api` and `query_url`, the endpoint the
platform API reads metrics from (ADR 0024, D10). `query_api` names the protocol, never the product; the only value
is `prometheus-http-v1` (the Prometheus HTTP API's `/api/v1/query` and
`/api/v1/query_range` with PromQL). The two are set together or both `null`, and
only when `supported` is `true`. The local and `s3-cloud` roots fill them with the
Prometheus Service, `http://prometheus.olf-system.svc:9090`, when metrics are
enabled, and render `null` when they are not; AWS and Azure render `null`. Alert receivers carry a name and a type, never
their Secret reference. The four capability fields appear together or not at all, so
contracts already in state stay readable.

### `shared.access`

The AWS and Azure roots emit `{ref, implementation: "access.kubectl_port_forward"}`.
With `spec.access`, the local and `s3-cloud` roots emit the ingress shape (ADR
0013), whose four extra fields are all present or all absent:

```json
"access": {
  "ref": "shared/access",
  "implementation": "access.ingress",
  "base_domain": "olf.localhost",
  "tls": "local-ca",
  "tls_mode": "ingress-terminated",
  "routes": {
    "stage/dev/orchestration": {"url": "https://dagster-dev.olf.localhost", "enabled": true, "exposure": "user-facing"},
    "shared/portal": {"url": "https://olf.localhost", "enabled": true, "exposure": "user-facing"},
    "shared/catalog_service": {"url": "https://polaris.olf.localhost", "enabled": true, "exposure": "internal"}
  }
}
```

| Rule | Why |
| --- | --- |
| `base_domain` and `tls` equal the profile's `spec.access` (a contract already in state may say `issuer`, the v1alpha1 name of `tls`) | contract and profile cannot diverge |
| a route key is an existing shared or enabled-stage service ref | a disabled capability exposes no route |
| `user-facing` only for orchestration, reporting, governance, query, identity, portal | databases, storage admin, catalog, registry stay internal; code servers have no ref |
| `url` is `<scheme>://<host>.<base_domain>`, unique across routes, with no port or path; a stage route's host is `<service>-<stage>`, a shared route's `<service>`, and the portal's is `<base_domain>` | one host, one service, and a stage backend never answers on another stage's host |
| `tls_mode` is `none` for `tls: none`, `ingress-terminated` for `local-ca`, `edge-terminated` for `external` | one mode per TLS setting (ADR 0013 D3) |
| `<scheme>` is `http` when `tls_mode` is `none`, `https` otherwise | routes, callback and cookies follow who terminates TLS |
| optional `perimeter` is `{implementation, enabled, protected_routes, callback_url}` and needs the ingress fields | what sits behind authentication (ADR 0014 D3) |
| `protected_routes` is exactly the enabled user-facing routes except `shared/identity` (empty when `enabled` is false) | a user-facing route left out is an open door, so `olf` rejects it |
| `callback_url` is `<scheme>://<host>.<base_domain>/oauth2/callback` | the one redirect URI of the `perimeter` client |

The local and `s3-cloud` roots emit `perimeter` when `spec.identity` is set; the
AWS and Azure roots do not. A published domain requires `spec.identity`: the
profile and the `s3-cloud` root refuse one without it. `olf` does not check the
contract for this, because no contract field says a route is public.

`olf` port-forwards to every route in `protected_routes` of an enabled
perimeter instead of using its URL, because the ingress answers a request with
no session by redirecting to login.

### `shared.identity`

Every root emits `{ref, implementation, roles}`. `implementation` is whatever
the provider already used; `roles` is the canonical role model (ADR 0014),
identical on every provider because each root renders it with
`yamldecode(file("<repo>/release/identity-roles.yaml"))`:

```json
"identity": {
  "ref": "shared/identity",
  "implementation": "identity.oidc",
  "roles": {
    "precedence": ["platform-admin", "data-engineer", "analyst", "viewer"],
    "grants": {
      "reporting": {"platform-admin": "Admin", "data-engineer": "Alpha", "analyst": "Gamma", "viewer": "read-only"},
      "query": {"platform-admin": "yes", "data-engineer": "yes"}
    },
    "data_access": {
      "analyst": {"dev": {"gold": "read"}, "uat": {"gold": "read"}, "prod": {"gold": "read"}},
      "viewer": {"uat": {"gold": "read"}, "prod": {"gold": "read"}}
    }
  }
}
```

(`grants` and `data_access` are abbreviated here; the full matrices are in the
ADRs and the release file.)

| Rule | Why |
| --- | --- |
| `roles` is present and equals `release/identity-roles.yaml` | one source for the matrix; a contract rendered from another file is rejected |
| every role named in `grants` is in `precedence` | the role vocabulary is closed |
| every `grants` key is a service a route can publish (`orchestration`, `reporting`, `governance_service`, `query`) | the perimeter resolves route ref, to service, to roles |
| grants are monotonic across `precedence` | multi-role union equals the highest role |
| `data_access` names only roles in `precedence`, stages `dev`, `uat`, `prod`, layers `silver`, `gold`, and `read` or `write` | the same closed vocabulary; an absent role, stage or layer is no access |
| each `data_access` stage row is every layer `write`, every layer `read`, or `gold: read` alone | the only rows Polaris catalog roles express ([ADR 0019](../adr/0019-data-plane-authorization-deferral.md) D2, D5) |
| `data_access` is monotonic across `precedence` on every stage and layer | as for `grants`: a person in several mapped teams holds the highest role's row, since Polaris activates every role the token maps to ([ADR 0019](../adr/0019-data-plane-authorization-deferral.md) D1, D5) |

With `implementation: identity.oidc` (ADR 0014 D2, #24) the binding also
carries the issuer. No field is issuer-specific; everything is keyed by a
canonical role or a consumer, and a credential is only ever a Secret
reference:

```json
"identity": {
  "ref": "shared/identity",
  "implementation": "identity.oidc",
  "roles": {"...": "as above"},
  "issuer_url": "https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_Example",
  "role_claim": "cognito:groups",
  "role_mapping": {"platform-admin": ["olf-admins"], "viewer": ["olf-viewers"]},
  "clients": {
    "perimeter": {"client_id": "olf-perimeter", "secret_ref": {"name": "oidc-perimeter-client", "key": "client-secret"}}
  }
}
```

(`clients` must name all of `perimeter`, `superset`, `openmetadata` and `olf-cli`, which has a `client_id` and no `secret_ref`.)

| Rule | Why |
| --- | --- |
| the four issuer fields appear together, only with `identity.oidc` | other implementations stay unchanged |
| `issuer_url` is https with a host and no userinfo, query or fragment (the schema only checks `^https://`; the Python check is the authority) | tokens and redirects must not cross plaintext |
| `adapter` is `dex` when the profile selects `github` | provenance for consumers, but the validator needs it to correlate the profile with its binding; external profiles omit it |
| `role_mapping` keys are canonical roles; each value is a non-empty list of claim values | an unknown role fails closed; the claim values are the issuer's vocabulary (GitHub `<org>:<team>` values, Cognito groups, Entra object IDs) |
| each client is `client_id` plus `secret_ref{name,key}`, except the public `olf-cli`, which has `client_id` only | a literal secret is an unsupported field; the #181 secret-value check also covers it |
| `issuer_url` is http only with `spec.access.tls: none` on `*.localhost` | the one plain-HTTP development mode (ADR 0013) |
| optional `internal_url` is set only for an issuer OpenLakeForge deploys (Dex's in-cluster Service); in-cluster consumers fetch `/keys` and redeem codes at `/token` there and still compare the token's `iss` with `issuer_url` as a string | an `external` issuer is reached at `issuer_url` |
| optional `capabilities` holds booleans `groups_in_token`, `logout_endpoint`, `email_delivery`; absent means not declared | an issuer that lacks something says so, and consumers degrade rather than break |

The `identity.oidc` contract is parsed and schema-checked here. The local and
`s3-cloud` roots emit it (adapter `dex`, `role_claim: groups`, the
`role_mapping` of each role to its `<org>:<team-slug>` values); the AWS and Azure
roots do not yet. With `spec.identity.issuer: external` they emit
the profile's issuer fields and names the client Secrets
`oidc-client-<consumer>` (key `client-secret`) for the operator to provide. The perimeter fields are in `shared.access`.

The local and `s3-cloud` roots also emit an optional `shared.portal` binding
(`{ref: "shared/portal", implementation: "portal.static_page"}`), which is what
the `shared/portal` route resolves to.

Ops artifacts are shared storage with a stage-specific activation prefix,
`activations/<stage>`. They do not define the revision manifest or promotion
workflow, which belong to #154 and #115.

## Logical and physical identity

Logical SQL is invariant across providers:

```text
lakehouse_<stage>.<owner>_<layer>.<table>
```

For example, every provider exposes DEV sales orders as
`lakehouse_dev.sales_silver.orders`. Business asset keys and descriptors do not
gain a stage prefix.

- Local: shared Polaris service, one physical Polaris catalog per stage, and
  distinct SeaweedFS Bronze, Silver, and Gold buckets per stage.
- On-prem: as local; with your own S3 store, the buckets are yours.
- Scaleway and OVHcloud: shared Polaris service, one physical Polaris catalog
  per stage, and distinct buckets per stage in the provider's object storage.
- Azure: shared Polaris service on AKS, one physical Polaris catalog per
  stage, and distinct SeaweedFS-on-AKS buckets per stage.
- AWS: every stage shares the account's one default Glue catalog (this
  account's Glue service rejects `CreateCatalog`, confirmed directly against
  the account — a native catalog per stage is not available), exposed through
  Trino's native Glue adapter, and distinct S3 buckets per stage.

Because every AWS stage shares one Glue catalog, `lakehouse_<stage>` is a
*logical* alias only there, not a distinct physical catalog: Trino's stage
catalog ID is the bare 12-digit AWS account ID, identical across stages.
Physical isolation instead comes from a `namespace_prefix` on every physical
Glue database/schema name —
`resolve_physical_names(namespace_prefix=f"{catalog_name}_")` renders
`sales_silver` as `lakehouse_dev_sales_silver` for DEV and
`lakehouse_prod_sales_silver` for PROD, so both stages' physical databases
coexist in the one shared catalog without colliding. Every consumer that
resolves a physical Glue name (`olf infra catalog sync-namespaces`, dbt
profile/source schema config, and Floe once Silver runs on Glue) must apply this
same prefix — IAM scopes each stage's role to `database/<prefix>_*` regardless,
so an unprefixed name is simply denied rather than silently reading the wrong
stage's data. Trino's file-based access control adds a second, defense-in-depth
layer on top of that IAM scoping: a `tables` rule grants a stage's identity
full privileges only on its own `<prefix>_.*`-matching schemas within the
shared catalog, since the `catalogs` rule alone only gates which catalog a
client may use, not which schemas it can see once inside one.

`query.catalog_name` doubles as the name of the Trino catalog properties file
Terraform renders. v2 kept this separate from the Iceberg catalog name as
`trino_catalog_name`, deployed as the fixed value `iceberg` before #114. v3
collapses the two into one field, requiring it to equal `lakehouse_<stage>`;
every root now provisions the Trino catalog as `lakehouse_<stage>` rather than
`iceberg`.

The AWS adapter keeps native Glue rather than introducing another catalog
technology. It supplies the (shared) catalog ID, region, and
workload-identity reference; it never supplies credentials.

## Validation and migration

`tools/olf/tests/common/test_provider_contracts.py` validates the local, on-prem,
Azure and AWS fixture contracts against the published v3 JSON Schema and the
typed parser on every test run (`olf check contracts` covers the Terraform HCL
surface and rendered profile/Floe output; it does not re-run the fixture
suite). The parser rejects unknown fields and versions, missing or extra
topology stages, incomplete capability bindings, cross-stage storage/catalog
endpoint/identity references, duplicate stage storage/catalog/identity values,
unknown or mismatched catalog type/provider pairs, and provider/region/topology
mismatches.

Contracts carry Secret names and keys, never values (#181). `olf check
contracts` rejects, without needing applied state, a sensitive or unwrapped
output in any root `.tf` file and a secret-named field in a root's
`contracts.tf` that holds a literal value or reads a generated password. It
applies the same field rule to an applied contract, and the fixture suite
applies it to every fixture.

There is no v2 reader: a `2.0.0` contract fails with the remedy above. A v3
contract is not permitted to choose DEV implicitly: callers must select the
stage they are configuring.

## Where stage bindings reach a workload

A project revision and its image name no stage (ADR 0012). Each workload reads
its stage's values from its own pod's environment, set when that stage is
activated.

| Workload | Receives | From | Missing value |
| --- | --- | --- | --- |
| Code-location server | The contract values the runtime reads (`_RUNTIME_ENV` in `tools/olf/olf/infra/deployment/activation.py`), `OPENLAKEFORGE_STAGE`, and the storage, Floe-catalog and lineage Secrets | The stage's provider contract, through the activation's Helm release | The value is absent. The allowlist test fails when runtime code reads a name nothing sets. |
| Run pod | Everything the server has (`includeConfigInLaunchedRuns`), plus the source bindings of its job | The release, plus the job's `dagster-k8s/config` tag | Kubernetes does not start a pod whose ConfigMap or Secret key is absent |
| Floe Job | The contract values the run pod forwards to it | dagster-floe | `openlakeforge_runtime/floe_profile.py` raises naming the variable |
| dbt in a run pod | `OPENLAKEFORGE_QUERY_TRINO_*`, `OPENLAKEFORGE_DBT_TRINO_*`, `OPENLAKEFORGE_CATALOG_NAME` and `_SCHEMA_PREFIX` | The run pod's env, through the profile's `env_var()` | dbt fails to render the profile |
| dlt loader in a run pod | `SOURCES__<ID>__<KEY>` for each key in `source.yaml` `runtime`, and the stage's Bronze bucket and S3 settings | ConfigMap `olf-source-<id>` and Secret `olf-source-<id>-credentials` in the stage namespace | dlt raises its missing-config error; `bronze_pipeline` raises if the stage or bucket is unset |

**Precedence.** A source binding is the only source of its `SOURCES__*` name.
The project and the image set none. A loader's code default never applies
either, because the key is required (`dlt.config.value` / `dlt.secrets.value`).
For dlt's S3 credentials, a key the stage sets wins. An unset key falls back to
the pod's default AWS credential chain, which is how a cloud workload identity
is picked up.

**Fail closed.** `olf infra deploy` refuses to activate a revision whose sources the
stage has not bound. It names each missing ConfigMap, Secret or key, and
reads Secret key names only, never values. A binding removed after
activation stops the next run pod from starting. No workload falls back to
another stage's value.

**Rotation.** Each run pod resolves its ConfigMap and Secret references when
it starts. Editing a source binding therefore applies to the next run, with
no rebuild and no redeploy. Changing a provider-contract value, such as a
bucket or catalog, means activating the same revision again: the digest is
unchanged, and the release carries the new value.

**Limits.**

- A run pod hosts every step of its run, so each loader in a job sees every
  source binding that job carries.
- A Bronze asset materialized outside its product job gets no source
  binding.
- Per-source isolation within one job would need a pod per step, and is not
  enforced.
- Run-pod sizing is not a stage binding yet (#323, #325).

## Ops bucket layout

The ops bucket (`shared.ops_storage`, `<prefix>-ops`; suffixed on AWS) sits
outside the medallion split ([ADR 0004](../adr/0004-medallion-layout-and-catalog-namespaces.md) D13).
Everything a stage writes lives under its activation prefix,
`stages.<name>.activation.prefix`, which the parser requires to be
`activations/<stage>`; a stage's storage identity is scoped to that prefix, so
the runtime's `OPENLAKEFORGE_ARTIFACT_BASE_URI`, `_LOG_BASE_URI` and
`_RUN_ARTIFACT_BASE_URI` are all derived from it
(`StageContract.as_v2_environment_contract`). The other prefixes sit at the
bucket root, outside every stage's grant.

| Prefix | Holds | Written by |
| --- | --- | --- |
| `project/revisions/sha256/<digest>/` | Published project revisions ([ADR 0012](../adr/0012-project-revisions-and-promotion.md)) | `olf infra project build`, with the shared ops identity |
| `activations/<stage>/revisions/sha256/<digest>/ACTIVATION.json`, `activations/<stage>/ACTIVE.json` | Activation records and the stage's pointer | `olf infra project deploy` |
| `activations/<stage>/floe/reports/<domain>/` | Floe run reports, keyed by domain | Floe Jobs |
| `activations/<stage>/run-artifacts/dbt/<domain>/<product>/` | dbt run artifacts | The product's run pod |
| `activations/<stage>/run-artifacts/quality/<domain>/<product>/<run>/manifest.json` | Quality evidence | The product's run pod |
| `activations/<stage>/quality-sync/` | The quality publisher's state and `summary.json` | The quality reconciler ([ADR 0007](../adr/0007-governance-and-lineage.md)) |
| `activations/<stage>/logs/` | Dagster compute logs (`dagster/compute`), archived pod logs, and the collector's `v2/` archive | Dagster, the log archiver, the log collector ([ADR 0022](../adr/0022-pod-log-collection-and-archive-format.md)) |
| `platform/logs/v2/` | `olf-system` pod logs | The log collector |
| `audit/platform-api/` | Platform API audit records | The platform API's audit identity ([ADR 0021](../adr/0021-platform-api.md)) |
| `alerts/` | Alert evaluator state | The alert evaluator ([ADR 0023](../adr/0023-alert-evaluation-and-webhook-delivery.md)) |

The prefixes are derived in one place each: `openlakeforge_core.inventory`
(Floe reports, dbt artifacts), `openlakeforge_core.project_revision` and
`project_activation`, `openlakeforge_core.quality`, and the `locals` of each
environment root (logs, audit, alerts), which share each prefix with the
identity whose grant it bounds.

## Stable capability interfaces

Consumers depend on fields such as storage URI and bucket, catalog type and
logical name, query endpoint, Secret reference, identity reference, and
artifact activation prefix. They do not depend on SeaweedFS, S3, Polaris, Glue,
kind, AKS, EKS, or a physical catalog name. See ADR 0003 for the binding
decision and ADR 0010 for the provider mappings.
