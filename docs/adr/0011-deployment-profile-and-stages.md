# ADR 0011: Deployment Profile v1beta1 — provider, stage, and preset

| | |
| --- | --- |
| Status | Binding; `aws` and `azure` are preview in v1beta1 |
| Built | local ✔ · AWS ✔ · Azure ✔ (the resolver is provider-neutral; AWS and Azure render one shared Trino, see Consequences) |

## Context

Shared lifecycle stages (`dev`, optional `uat`, `prod`) on one cluster need one
versioned description of a deployment, resolved before any infrastructure
exists. The v0.2 flags `--provider` and `--profile slim|full` conflated
separate concepts. This record gives each its own type and fixes how
`openlakeforge.yaml` resolves. Every field, type and default is in the
[Deployment Profile reference](../reference/deployment-profile.md).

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
| Maintenance engine | `bergman`, `trino` | `spec.maintenance.engine` |

A provider is not a stage, and every stage runs on one shared cluster. A preset
is a default/override set for optional per-stage capabilities, not a second
architecture. The query engine and the compute engine are chosen separately,
and each is one platform-wide value, never per stage, so a promoted revision is
built by the engine that built it in DEV. `duckdb` as a query engine is
experimental and narrower, and `polars`, `duckdb` and `spark` are refused on
AWS and Azure; where each is accepted is in the
[reference](../reference/deployment-profile.md#specqueryengine-and-speccomputeengine).
`spec.maintenance.engine` chooses what maintains the Iceberg tables: `bergman`,
or the `trino` the stack already deploys (ADR 0025). What each layer keeps is
the project's choice, in `maintenance.yml` (ADR 0005). Enforced by:
`tools/olf/olf/common/profile.py`.

**D2. `spec.provider.type` selects a deployment target and the default adapter
for each capability; the adapter selectors are reserved and accept only those
defaults, except onprem's Kubernetes and S3 state backends.** The selectors
exist so that later choices are additive. Existing Kubernetes is a provider,
not a selection: `onprem` takes the operator's cluster, with no foundation, and
may use the customer's own store. olf never creates or deletes the customer's
state namespace, state bucket or data buckets, and `olf infra destroy` never
deletes an object in that store. Store and state keys come from the
environment, never the profile, and the store key never enters Terraform or
state. Any other non-default selection fails and names the issue that
implements it, never silently deploying the default. Details:
[reference](../reference/deployment-profile.md#specprovider). Enforced by:
`_DEFAULT_ADAPTERS` and `_ADAPTER_TRACKERS` in
`tools/olf/olf/common/profile.py`.

**D3. In v1beta1, `aws` and `azure` are preview.** The schema accepts them,
but the beta compatibility promise covers `local`, `onprem`, `scaleway` and
`ovhcloud` only, and `olf profile validate` prints a notice for a preview
provider. Enforced by: `tools/olf/olf/common/commands/profile.py`.

**D4. The profile is `openlakeforge.io/v1beta1` `DeploymentProfile`, and what
the user wrote is never the same object as what it resolves to.** Every
consumer reads the fully defaulted `DeploymentTopology`. A hand-written,
fail-closed parser is the authority and
`docs/schema/deployment-profile.schema.json` is the versioned shape; neither
substitutes for the other. A `v1alpha1` file is not read: validation names `olf
project migrate`. Enforced by: `tools/olf/olf/common/profile.py`, the schema,
and `olf check contracts`.

**D5. An optional block that a profile may omit is added to v1beta1 without a
version bump.** Profiles that omit it resolve as before. `spec.access`,
`spec.identity`, `spec.project`, the sizing blocks and `spec.observability`
were added this way. Enforced by: `PROFILE_API_VERSION` in
`tools/olf/olf/common/profile.py`, which none of them changed.

**D6. Sizing uses only the `small | medium | large` vocabulary, and only a tier
the provider's root deploys is accepted.** `query`, `jobs` and `storage` never
carry CPU, memory, worker, heap, timeout or volume quantities; only
`spec.cluster.nodes` does (node type, count, disk size), because those are
cloud products the operator buys (D13; #1932). A size moves Helm values and run
pods' environment, never a `ProjectRevision` or the project image. On
`scaleway` and `ovhcloud` the largest enabled stage's `query.size` also selects
the foundation's nodes where `spec.cluster.nodes` names none, so a size change
can replace the node pool; there is no separate cluster size. [Sizes and
rejections](../reference/deployment-profile.md#specquery-and-specstorage).
Enforced by: `validate_deployment_profile` in `tools/olf/olf/common/profile.py`
and `resolve_nodes` in `tools/olf/olf/common/node_sizes.py`.

**D7. A storage volume only grows.** Before any mutation, `olf` refuses a
size below a claim's current request, and a larger size when the claim's
StorageClass does not allow volume expansion. It never deletes and recreates
a volume to apply a size. How it expands, and how to move a deployment that
cannot, is in the
[reference](../reference/deployment-profile.md#changing-the-storage-size).
Enforced by: `tools/olf/olf/infra/deployment/storage_resize.py`.

**D8. `spec.project` holds references, never credentials, and the image
repository resolves in a fixed order.** It names the source repository
(provenance only: `olf` builds the checked-out directory), the image repository
and an out-of-band pull Secret. A declared project never resolves to the public
example, and `openlakeforge.yaml` stays out of a `ProjectRevision` (ADR 0012).
[Fields and order](../reference/deployment-profile.md#specproject). Enforced
by: `resolve_project` in `tools/olf/olf/common/profile.py`.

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
DEV) are all rejected before a topology is produced ([cross-field
rules](../reference/deployment-profile.md#cross-field-rules)). Enforced by:
`tools/olf/olf/common/profile.py` and `tools/olf/tests/common/test_profile.py`.

**D11. The v1 exclusions are frozen, and the topology carries only logical
service identities.** Not profile fields: `runtime`, `spec.expose` (public
exposure waits for the cloud beta), personal workspace policy, raw CPU, memory,
worker or volume sizing, availability, raw namespaces, replicas, resources,
Helm values, Terraform modules or backends, IAM policies, credentials, images,
PVCs, buckets, catalogs and generated endpoints. The declared exception is
`spec.project`'s image repository and pull Secret name (D8).
`DeploymentTopology` names services only logically (`catalog`, `query`,
`metadata_database`, `governance` shared; `orchestration`, `reporting` per
stage), never namespaces, Helm releases or endpoints; its one user-owned fact
is `identity` (ADR 0014). Physical bindings (ADR 0003) and namespaces
(`olf-system`, `olf-<stage>`) are derived outside it. Enforced by:
`DeploymentTopology` in `tools/olf/olf/common/profile.py` and `stage_namespace`
in `tools/olf/olf/common/deployment/context.py`.

**D12. The profile names the provider, and `--profile slim|full` is a
deprecated shorthand for one DEV stage.** `--provider` is optional and must
match `spec.provider.type`. With no `--profile`, the profile is authoritative;
`--profile slim|full` resolves to one enabled DEV stage with that preset's
defaults on the profile's provider. A profile file that is invalid or names
another provider fails closed, with or without `--profile`; with no profile
file, the shorthand resolves on `--provider`, or `local`. `onprem` runs the
platform and artifacts phases only; there any `spec.access` counts as published
and needs sign-in, and `destroy` removes only namespaces olf owns, after
confirmation ([reference](../reference/deployment-profile.md#specprovider)).
Enforced by: `resolve_topology` in `tools/olf/olf/infra/commands/_shared.py`
and `legacy_single_stage_topology` in `tools/olf/olf/common/profile.py`.

**D13. The profile owns the platform's shape.** That covers the cluster (node
pool, API access), the cloud account, resource tags and image sources. The
environment keeps only credentials, operator-machine paths (the kubeconfig),
retries and timeouts, and CI flags, so the same `openlakeforge.yaml` gives the
same platform. There is no generic override (`helm_values`, `tfvars`): a need
that recurs gets a typed field. Developer-only variables (`PLATFORM_API_IMAGE`,
`BUILD_*_IMAGE`, `*_IMAGE_PLATFORM`) stay out of the profile, and `olf profile
resolve`, `olf infra deploy` and `olf infra plan` report any that are set. The
project-code image tag belongs to the ProjectRevision (ADR 0012). The node
pool variables `spec.cluster.nodes` replaced are refused on a foundation deploy
and plan. Still to build: `spec.images` (#1934) and `spec.scheduling` (#1936).
Enforced, for what is built, by:
`tools/olf/olf/common/profile.py`, `developer_overrides.py` and
`tools/olf/tests/common/test_developer_overrides.py`.

## Consequences

- `olf profile validate` and `resolve` show the effective topology before any
  mutation; lifecycle commands consume it, not flags.
- The local and s3-cloud (Scaleway, OVHcloud) roots give each stage its own
  Trino at its own size (ADR 0019 D8); AWS and Azure render one shared Trino.
  On Scaleway and OVHcloud, a node type or count that `spec.cluster.nodes` does
  not set follows the largest enabled stage's size.
- Every `query.size` is one coordinator; workers wait for coordinator network
  flows and fault-tolerant execution (#324). `medium` and `large` are
  provisional until measured.
- kind's default `standard` StorageClass does not expand, so a local
  deployment's storage is sized at creation; changing it means a rebuild.
- `olf infra deploy` and `plan` refuse a profile whose requests the cloud pool,
  or Docker's memory on `local`, cannot hold (D6).
- `olf infra deploy` reads `spec.project`, except with the `--profile` shorthand,
  which reads only the provider settings; on AWS and Azure it still pushes to
  the provider registry.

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
| Keep `--provider` and `--profile` as the deployment description | Conflates target, stage and preset |
| One object for the desired and the resolved profile | Defaults and user intent become indistinguishable |
| A `runtime` field now | A field with no mapping is a no-op promise |
| Raw CPU, memory, worker or volume values in the profile | Couples the profile to one adapter's rendering |
| Accept `medium` and `large` before a backend is tested | A promise nothing keeps |
| A platform-wide query size frozen in the beta | Could not become per stage without a breaking change |
| Delete and recreate a volume to resize it | Loses data |

## History

- 2026-08 (#113): New record: D1, D4, D9 to D12.
- 2026-08-28: D11: the contract resolver derives the physical bindings.
- 2026-08-29 (#133): D11: namespaces are derived outside the topology.
- 2026-10-02 (#264): D5: optional `spec.access` (ADR 0013).
- 2026-10-09: D5, D11: optional `spec.identity`.
- 2026-10 (#538): D8 added.
- 2026-10-30 (#323): D6 added; D11 excludes only raw values.
- 2026-10-31 (#326): D7: volumes grow in place.
- 2026-11-06: D12: `--provider` defaults to the profile's; an invalid profile
  fails closed.
- 2026-11-07 (#960): D6: per-stage `query.size`.
- 2026-11-07 (#996): D2, D3: `aws` and `azure` are preview.
- 2026-11-10 (#1056): D2: adapter selectors reserved.
- 2026-11-11 (#532): D4: the profile is `v1beta1`.
- 2026-11-16 (#1117): D5: optional `spec.observability`.
- 2026-11-17 (#23): D5: optional `alerts.platform_receivers`.
- 2026-12-07 (#1655): D2, D12: existing Kubernetes is the `onprem` provider.
- 2026-12-07 (#1670): D2: destroy on `onprem` is ownership-scoped.
- 2026-12-07 (#1671): D12: `onprem` deploys without `spec.access`, which is
  refused there.
- 2026-12-08 (#1696): D2: `onprem` can keep state in the cluster.
- 2026-12-08 (#1697): D2: `onprem` can use the customer's own store.
- 2026-12-09 (#1756): D2: `onprem` can keep state in the customer's bucket.
- 2026-12-09: D6: `query.size` `medium` and `large`; `spec.jobs.size` added.
- 2026-12-10 (#338): D6: the node pool follows the largest `query.size` on
  `scaleway` and `ovhcloud`.
- 2026-12-10 (#1786): D12: `spec.access` is accepted on `onprem` and counts as
  published.
- 2026-12-16: D1: query and compute engines added; `polars` experimental.
- 2026-12-18: D1: `duckdb` and `spark` compute, as experiments.
- 2026-12-18 (#1945): D1: the three also run on stores without STS.
- 2026-12-21 (#1929): D1, D3: provider list and beta promise match the
  reference. D6: quantities only in `spec.cluster.nodes`. D13 added.
- 2026-12-21: D1: `polars`, `duckdb` and `spark` are no longer experiments.
- 2026-12-21 (#1990): D1, D11: `duckdb` query engine, experimental, on Slim
  `local` and `onprem` with vended credentials; deploy refuses it.
- 2026-12-22 (#1996): D1: deploy accepts it, with `spec.identity.issuer:
  github`.
- 2026-12-27: D13: the record names what is built and enforced, and what is
  still open.
- 2026-12-27: Consequences: `olf infra deploy` reads `spec.project`.
- 2026-12-27 (#173): D1: `spec.maintenance.engine` added.
- 2026-12-27 (#2177): D1: maintenance settings per layer.
- 2026-12-29: D1: those settings moved to `maintenance.yml` (ADR 0005).
- 2026-12-30 (#2214): Consequences: Scaleway and OVHcloud run one Trino per
  stage.
- 2026-12-31: D6, D13: `spec.cluster.nodes` is built on the four clouds.
- 2026-12-31 (#327): Consequences: a profile that cannot fit is refused.
