# ADR 0011: Deployment Profile v1beta1 — provider, stage, and preset

| | |
| --- | --- |
| Status | Binding; `aws` and `azure` are preview in v1beta1 |
| Built | local ✔ · AWS ✔ · Azure ✔ (the resolver is provider-neutral; the clouds render one shared Trino, see Consequences) |

## Context

Shared lifecycle stages (`dev`, optional `uat`, `prod`) with exact-revision
promotion between them on one Kubernetes cluster need one versioned,
user-facing description of what a deployment should look like, resolved
before any Terraform, Helm, or Kubernetes object exists. The v0.2 command
line, `olf deploy --provider local --profile slim|full`, conflated separate
concepts behind two flags: where the deployment runs, which lifecycle
boundary it is, which optional capabilities it carries, and which query
engine it uses. `--profile` named a capability preset but read as an
environment. This record gives each concept its own type and fixes how the
project-root `openlakeforge.yaml` resolves. Every field, type and default is
in the [Deployment Profile reference](../reference/deployment-profile.md).

## Decision

**D1. Provider, stage, preset, sizing, query engine and compute engine are
distinct typed concepts.** They stay separate types throughout the resolver:

| Concept | Values (v1beta1) | Lives in |
| --- | --- | --- |
| Provider | `local`, `onprem`, `scaleway`, `ovhcloud`, `aws`, `azure` | `spec.provider.type` |
| Stage | `dev`, `uat` (optional), `prod` | `spec.stages.<name>` |
| Preset | `slim`, `full` | `spec.preset` |
| Sizing | `small`, `medium`, `large` (D6) | `spec.query.size`, `spec.stages.<stage>.query.size`, `spec.storage.size` |
| Query engine | `trino`, `duckdb` (experimental) | `spec.query.engine` |
| Compute engine | `trino`, `polars`, `duckdb`, `spark` | `spec.compute.engine` |

A provider is not a stage. A stage is not a Kubernetes cluster: every stage
runs on one shared cluster. A preset is a default/override set for optional
per-stage capabilities, not a second architecture. What answers queries and
what builds Gold are two choices: `spec.query.engine` accepts `trino`, and
experimentally `duckdb` on the Slim preset on `local` and `onprem` where every
enabled stage's storage vends credentials and people sign in through Dex
(`spec.identity.issuer: github`, #888), and
`spec.compute.engine` accepts `trino` (the default), or `polars`, `duckdb` or
`spark`. Each is one platform-wide value, never per stage, so a
promoted revision is built by the engine that built it in DEV. `polars`,
`duckdb` and `spark` run on `local`, `onprem`, `scaleway` and `ovhcloud`,
with vended credentials or, without STS, the stage's key (ADR 0019 D4); they
are refused on AWS and Azure. Enforced by: `Provider`, `Preset`, `Size`,
`QueryEngine`, `ComputeEngine`, `StageSpec` and `_compute_engine` in
`tools/olf/olf/common/profile.py`.

**D2. `spec.provider.type` selects a deployment target and the default
adapter for each capability; the adapter selectors are reserved and accept
only those defaults, except onprem's Kubernetes and S3 state backends.** `cluster.adapter`, `storage.adapter`,
`catalog.adapter`, `metadata_database.adapter` and `state.backend` exist
before the beta freeze so that external S3, external PostgreSQL and remote
state arrive as additive selections without changing what `provider.type`
means. Existing Kubernetes is a provider, not a selection: `onprem` takes the
operator's cluster by `spec.provider.cluster.context`, with the `existing`
cluster adapter and no foundation. `onprem` also accepts `spec.state.backend:
kubernetes` with a required `namespace` that must be outside the namespaces olf
manages: the platform state lives in a Secret there, olf never creates, labels
or deletes the namespace, and a deployment with a local state is refused rather
than migrated. `onprem` also accepts `spec.state.backend: s3` with a required
`endpoint` and `bucket` (optional `region`): the state is the object
`openlakeforge/<name>/platform.tfstate` in the customer's bucket, locked
S3-natively; the bucket must already exist with versioning enabled, olf never
creates or deletes it, and its keys come from the environment only
(`OLF_STATE_ACCESS_KEY_ID`, `OLF_STATE_SECRET_ACCESS_KEY`). On `onprem` alone, `storage.adapter: s3_compatible` with a
required `endpoint` (and optional `region`) selects the customer's own store:
no SeaweedFS is deployed, the buckets are the customer's and must already
exist, one access key supplied by the operator through the environment (never
the profile, Terraform or state) serves every consumer, and `olf infra destroy`
never deletes a bucket or object; the NetworkPolicy opens egress to the addresses the endpoint host resolves to at deploy. Every other selection that is not the provider's default
fails and names the issue that implements it; it never silently deploys the
default. Explicit defaults resolve identically to omitted selectors, and the
resolver prints the chosen adapters (`adapters` in `olf profile resolve
--json`) either way. The per-provider defaults are in the
[reference](../reference/deployment-profile.md#specprovider). Enforced by:
`_DEFAULT_ADAPTERS` and `_ADAPTER_TRACKERS` in
`tools/olf/olf/common/profile.py`.

**D3. In v1beta1, `aws` and `azure` are preview.** The schema accepts them,
but the beta compatibility promise covers `local`, `onprem`, `scaleway` and
`ovhcloud` only, and `olf profile
validate` prints a notice for a preview provider. Enforced by:
`tools/olf/olf/common/commands/profile.py`.

**D4. The profile is `openlakeforge.io/v1beta1` `DeploymentProfile`, and what
the user wrote is never the same object as what it resolves to.**
`DeploymentProfile` is the desired shape; `DeploymentTopology` is the one
effective, fully defaulted result, and every consumer reads the topology.
Validation is layered as for the descriptors (ADR 0005): a hand-written,
fail-closed parser that gives actionable errors and is the authority, and
`docs/schema/deployment-profile.schema.json` for the versioned,
tool-checkable shape; neither substitutes for the other. A `v1alpha1` file is
not read: validation names `olf project migrate`, which rewrites it and
refuses anything it cannot move safely. Enforced by:
`tools/olf/olf/common/profile.py`, the schema, and `olf check contracts`,
which exercises both.

**D5. An optional block that a profile may omit is added to v1beta1 without a
version bump.** Profiles that omit it resolve as before. `spec.access`,
`spec.identity`, `spec.project`, the sizing blocks and `spec.observability`
were added this way. Enforced by: `PROFILE_API_VERSION` in
`tools/olf/olf/common/profile.py`, which none of them changed.

**D6. Sizing uses only the `small | medium | large` vocabulary, and only a
tier the provider's root deploys is accepted.** Workload sizing (`query`, `jobs`,
`storage`) never carries CPU, memory, worker, heap, timeout or volume
quantities. The one place quantities are allowed is `spec.cluster.nodes`: a node
type, a count and a disk size, because they are cloud products the operator
buys, not tuning knobs (D13). `spec.query.size` is the
default for every stage and `stages.<stage>.query.size` overrides it; jobs
(Dagster runs and Floe Jobs) and storage have one platform-wide size each; all
default to `small`, so a profile without them renders as before. A tier a
provider's root cannot deploy fails validation rather than being accepted as
a promise nothing keeps: `query`, `jobs` and `storage` accept all three, but
`query.size` above `small` is rejected on `aws` and `azure`, whose roots do not
size Trino from the profile yet, `jobs.size` above `small` on every provider
whose root does not pass it on yet, and `storage.size` is rejected on `aws`,
whose managed S3 has no volume to size. A size selects a row of
`release/query-sizes.yaml`, `release/job-sizes.yaml` or
`release/storage-sizes.yaml` and so moves Helm values and the run pods'
environment, never a `ProjectRevision` or the project image. Only Trino scales
with size, so on `scaleway` and `ovhcloud` the largest enabled stage's `query.size` also
selects the foundation's node type and count from `release/node-sizes.yaml`: a
size change can resize or replace the node pool. There is no separate cluster
size. Enforced by: `_UNSIZED_QUERY_PROVIDERS`, `_JOB_SIZED_PROVIDERS` and
`validate_deployment_profile` in `tools/olf/olf/common/profile.py`, and
`load_node_pool` in `tools/olf/olf/common/node_sizes.py`. `spec.cluster.nodes`
is decided here and implemented by #1932.

**D7. A storage volume only grows.** Before any mutation, `olf` refuses a
size below a claim's current request, and a larger size when the claim's
StorageClass does not allow volume expansion. It never deletes and recreates
a volume to apply a size. How it expands, and how to move a deployment that
cannot, is in the
[reference](../reference/deployment-profile.md#changing-the-storage-size).
Enforced by: `tools/olf/olf/infra/deployment/storage_resize.py`.

**D8. `spec.project` holds references, never credentials, and the image
repository resolves in a fixed order.** It declares the source repository
(provenance only: `olf` builds the checked-out directory and never trusts a
ref's mutable head), the image repository (`host[:port]/path`, no tag or
digest) and the name of an out-of-band pull Secret. Unknown fields,
credentials in a URL and a registry-less image are rejected. The image
repository is the profile's, then the `PROJECT_CODE_IMAGE_REPOSITORY`
override, then the provider registry for a declared project, and the public
example only when `spec.project` is absent: a declared project never
resolves to the example, and a local project must name its image because
kind has no registry. `openlakeforge.yaml` stays out of a `ProjectRevision`
(ADR 0012). Enforced by: `resolve_project` in
`tools/olf/olf/common/profile.py`.

**D9. Resolution is deterministic.**

| Input | Effective result |
| --- | --- |
| Stage absent from `spec.stages` | Disabled; PROD is never created implicitly |
| Stage present, `enabled` omitted | `enabled: true` |
| Stage present, no `capabilities` | Preset default (`slim` → both `false`, `full` → both `true`) |
| Stage present, capability stated | Explicit value wins over the preset |
| Disabled stage | Capabilities always resolve to `false`, whatever was written |

Enforced by: `resolve_topology` in `tools/olf/olf/common/profile.py`.

**D10. Validation fails closed.** Unknown fields at any level, an unsupported
`apiVersion` or `kind`, an unknown stage name, an unsupported `preset` or
`provider.type`, no stage enabled, a `region` on `provider.type: local`, and
`uat` or `prod` enabled while `dev` is disabled (every promotion sources from
DEV) are all rejected before a topology is produced. The full rule list is
the reference's [cross-field rules](../reference/deployment-profile.md#cross-field-rules).
Enforced by: `tools/olf/olf/common/profile.py` and
`tools/olf/tests/common/test_profile.py`.

**D11. The v1 exclusions are frozen, and the topology carries only logical
service identities.** A field with no implemented, testable provider mapping
becomes a no-op promise, so these are not profile fields: `runtime`,
`spec.expose` (public exposure waits for the cloud beta), personal
workspace policy, raw CPU, memory, worker or volume sizing, availability, raw
namespaces, replicas, resources, Helm values, Terraform modules or backends,
IAM policies, credentials, images, PVCs, buckets, catalogs and generated
endpoints. The image repository and pull Secret name of `spec.project` (D8)
are the declared exception. `DeploymentTopology` names services only
logically (`catalog`, `query`, `metadata_database`, `governance` shared;
`orchestration`, `reporting` per stage), never namespaces, Helm releases or
endpoints; its one user-owned fact is `identity` (`issuer_url`, `role_claim`,
`role_mapping`), which no provider can generate and the provider contract
must match (ADR 0014). The provider-contract resolver derives the physical
bindings from the topology (ADR 0003), and namespaces (`olf-system` shared,
`olf-<stage>` per stage) are derived outside it. Enforced by:
`DeploymentTopology` in `tools/olf/olf/common/profile.py` and
`stage_namespace` in `tools/olf/olf/common/deployment/context.py`.

**D12. The profile names the provider, and `--profile slim|full` is a
deprecated shorthand for one DEV stage.** `DeploymentContext` carries the
resolved topology and the selected stage. The provider is the profile's
`spec.provider.type`; `--provider` is optional and must match it. With no
`--profile`, the profile is authoritative; `--profile slim|full` resolves to
one enabled DEV stage with that preset's capability defaults on the
profile's provider, the single-DEV case of the general model. `onprem`
runs the platform and artifacts phases only; `olf infra deploy` runs both. On
`onprem` any `spec.access` is published (Traefik listens on the node IPs), so
it needs `spec.identity`, a `base_domain` not ending in `.localhost` (olf
leaves the cluster DNS alone) and `tls: local-ca`; and `destroy` removes only
namespaces carrying olf's ownership labels, after `--yes`. A profile file
that is invalid or names another provider fails closed, with or without
`--profile`; with no profile file at all, the shorthand resolves on
`--provider`, or `local`. Enforced by: `resolve_topology` in
`tools/olf/olf/infra/commands/_shared.py` and
`legacy_single_stage_topology` in `tools/olf/olf/common/profile.py`.

**D13. The profile owns the platform's shape.** It describes everything that
makes the platform what it is: the cluster (node pool, API access), the cloud
account, the tags on its resources and where its images come from. The
environment keeps only credentials, operator-machine paths (the kubeconfig),
retries and timeouts, and CI flags, so two people with the same
`openlakeforge.yaml` get the same platform. There is no generic override
(`helm_values`, `tfvars`): olf could no longer say what it deployed, and the
rule against accepted no-op fields would stop holding. A need that recurs gets
a typed field. Developer-only variables (`PLATFORM_API_IMAGE`, `BUILD_*_IMAGE`,
`*_IMAGE_PLATFORM`) stay out of the profile, and `olf profile resolve` will report
any that are set (implemented by #1937). The project-code image tag is not a profile field: it changes
with every build and belongs to the ProjectRevision (ADR 0012). Enforced by:
nothing yet. The fields are decided here and implemented by #1931
(`spec.provider.account`), #1932 (`spec.cluster.nodes`), #1933
(`spec.provider.tags`, `spec.cluster.api_access_cidrs`), #1934 (`spec.images`),
#1935 (`spec.platform.version`), #1936 (`spec.scheduling`), #1949
(`spec.access.portal.enabled`), #1937 (developer overrides reported by
`resolve`, `deploy` and `plan`) and #1930 (`spec.cluster.kubernetes_version`).

## Consequences

- `olf profile validate` and `olf profile resolve --json` expose the
  effective topology before any mutation, for people and CI.
- The lifecycle commands consume `DeploymentTopology`, not flags:
  `olf infra platform apply -f` and `olf infra project deploy -f --stage` take
  the profile file.
- Each stage gets its own Trino at its own size on the local root (ADR 0019
  D8); the s3-cloud root (Scaleway, OVHcloud) renders one shared Trino, at
  the largest enabled stage's size.
- Every `query.size` is one coordinator: `medium` and `large` are a larger
  node, not workers. Workers wait for network flows to the coordinator and
  fault-tolerant execution (#324). The `medium` and `large` rows of both
  files are provisional until they are measured.
- kind's default `standard` StorageClass does not expand, so a local
  deployment is sized at creation; changing it means a rebuild.
- `olf infra deploy` does not read `spec.project` yet (#539).

## Boundaries

| Not decided here | Where |
| --- | --- |
| Every field, type, default and cross-field rule | [Deployment Profile reference](../reference/deployment-profile.md) |
| `spec.access`: ingress, routes and TLS | [ADR 0013](0013-service-access-and-ingress.md) |
| `spec.identity`: the issuer, roles and their mapping | [ADR 0014](0014-identity-and-authorization.md) |
| `spec.observability`: what each capability deploys | [ADR 0022](0022-pod-log-collection-and-archive-format.md), [ADR 0023](0023-alert-evaluation-and-webhook-delivery.md), [ADR 0024](0024-metrics-prometheus-reference-and-read-path.md) |
| How the topology becomes provider contracts | [ADR 0003](0003-provider-contracts.md) |
| The deploy phases and the CD boundary | [ADR 0002](0002-deployment-lifecycle.md) |
| What a revision contains and how a stage activates it | [ADR 0012](0012-project-revisions-and-promotion.md) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| Keep `--provider` and `--profile` as the deployment description | Conflates target, stage and preset; `--profile` reads as an environment |
| One object for the desired and the resolved profile | Defaults and user intent become indistinguishable |
| A `runtime` or `query.engine` field now | Only Trino exists; a field with no mapping is a no-op promise |
| Raw CPU, memory, worker or volume values in the profile | Couples the profile to one adapter's rendering |
| Accept `medium` and `large` before a backend is tested | A promise nothing keeps |
| A platform-wide query size frozen in the beta | Could not become per stage without a breaking change |
| Delete and recreate a volume to resize it | Loses data |

## History

- 2026-08 (#113): Created: provider, stage and preset as distinct types and
  Deployment Profile v1alpha1 (D1, D4, D9, D10, D11, D12).
- 2026-08-28: D11: the provider-contract v3 resolver derives the physical
  bindings from the topology.
- 2026-08-29 (#133): D11: namespaces are derived outside the topology.
- 2026-10-02 (#264): D5: optional `spec.access` added (owned by ADR 0013).
- 2026-10-09: D5, D11: optional `spec.identity` added; `identity` is the
  topology's one user-owned fact.
- 2026-10 (#538): D8 added; the "images" exclusion in D11 narrowed to it.
- 2026-10-30 (#323, #326): D6 added; the "sizing" exclusion in D11 narrowed to
  raw values; `storage.size` accepts `medium` and `large`.
- 2026-10-31 (#326): D7: volumes grow in place on an expandable StorageClass.
- 2026-11-06: D12: `--provider` defaults to the profile's provider, and an
  invalid or mismatched profile fails closed even with `--profile`.
- 2026-11-07 (#960, #972): D6: `query.size` can be set per stage.
- 2026-11-07 (#996): D2, D3: what `provider.type` promises; `aws` and `azure`
  are preview.
- 2026-11-10 (#1056): D2: adapter selectors reserved with provider defaults.
- 2026-11-11 (#532): D4: the profile is `v1beta1` (`spec.access.issuer`
  became `tls`); D11: `query.engine` and `spec.expose` are not fields.
- 2026-11-16 (#1117): D5: optional `spec.observability` added without a
  version bump.
- 2026-11-17 (#23): D5: `spec.observability.alerts.platform_receivers` added
  without a version bump.
- 2026-11-23: Rewritten in the standard form with D1 to D12; no decision
  changed.
- 2026-12-07 (#1655): D2, D12: existing Kubernetes is the `onprem` provider
  with the `existing` cluster adapter, not a selector; `onprem` has no
  foundation phase.
- 2026-12-07 (#1670): D2: `olf infra destroy` on `onprem` runs
  ownership-scoped: platform teardown only, labelled namespaces only, no
  CoreDNS restore, fails closed when the cluster is unreachable, needs `--yes`.
- 2026-12-07 (#1671): D12: `olf infra deploy` runs the platform phase on `onprem`
  without `spec.access`; `spec.access` is refused there.
- 2026-12-08 (#1696): D2: `onprem` accepts `spec.state.backend: kubernetes`
  with a required namespace outside olf's own; no implicit migration.
- 2026-12-08 (#1697): D2: `onprem` may select `storage.adapter: s3_compatible`
  with an `endpoint`, the customer's own store.
- 2026-12-09 (#1756): D2: `onprem` accepts `spec.state.backend: s3` with a
  required `endpoint` and `bucket`, the customer's own versioned bucket; olf
  never creates or deletes it and refuses before Terraform runs when it is not
  usable.
- 2026-12-09: D6: `query.size` accepts `medium` and `large` as one larger
  coordinator, on local and the s3-cloud root; `aws` and `azure` reject them
  until their roots size Trino.
- 2026-12-09: D6: `spec.jobs.size` added, one platform-wide size for Dagster
  runs and Floe Jobs from `release/job-sizes.yaml`; a provider accepts more
  than `small` once its root passes the size on.
- 2026-12-10 (#338): D6: on `scaleway` the node pool follows the largest
  `query.size` (`release/node-sizes.yaml`); there is no separate cluster size.
- 2026-12-10 (#338): D6: `ovhcloud` follows the same node table.
- 2026-12-10 (#1786): D12: on `onprem` `spec.access` is accepted and counts as
  published: it needs `spec.identity`, a `base_domain` not ending in
  `.localhost` and `tls: local-ca`.
- 2026-12-16: D1: `spec.query.engine` (`trino`) and `spec.compute.engine`
  (`trino`, or experimental `polars`) added; they were kept out of the schema
  while Trino was the only choice.
- 2026-12-18: D1: `spec.compute.engine` also accepts experimental `duckdb`.
- 2026-12-18: D1: `spec.compute.engine` accepts experimental `spark`, which runs
  Spark inside the dbt step's Job; olf then builds the project-code image with Spark.
- 2026-12-18 (#1945): D1: `polars`, `duckdb` and `spark` also run on stores
  without STS, Scaleway's and OVHcloud's included, with the stage's key.
- 2026-12-21 (#1929): D1, D3: the provider list and the beta promise match the
  reference (`local`, `onprem`, `scaleway`, `ovhcloud`). D6 narrowed: quantities
  only in `spec.cluster.nodes`. D13 added: the profile owns the platform's shape;
  no generic override.
- 2026-12-21: D1: `polars`, `duckdb` and `spark` are no longer experimental, and
  `olf profile validate` no longer prints a notice for them.
- 2026-12-21 (#1990): D1, D11: `spec.query.engine` accepts `duckdb`
  (experimental) on the Slim preset on `local` and `onprem` where every enabled
  stage's storage vends credentials (#888), replacing the #547 gate;
  `olf infra deploy` refuses it until it is deployable.
- 2026-12-22 (#1996): D1: `olf infra deploy` and `plan` no longer refuse `spec.query.engine: duckdb`;
  the Platform API sends its queries to each stage's gateway. They refuse it without
  `spec.identity.issuer: github`.
