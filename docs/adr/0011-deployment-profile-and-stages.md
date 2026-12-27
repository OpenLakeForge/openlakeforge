# ADR 0011: Deployment Profile v1beta1 — provider, stage, and preset

| | |
| --- | --- |
| Status | Binding; `aws` and `azure` are preview in v1beta1 |
| Built | local ✔ · AWS ✔ · Azure ✔ (the resolver is provider-neutral; the clouds render one shared Trino, see Consequences) |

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

A provider is not a stage, and every stage runs on one shared cluster. A preset
is a default/override set for optional per-stage capabilities, not a second
architecture. `spec.query.engine` accepts `trino`, and experimentally `duckdb`
on the Slim preset on `local` and `onprem` where every enabled stage's storage
vends credentials and people sign in through Dex (`spec.identity.issuer:
github`, #888). `spec.compute.engine` accepts `trino` (the default), `polars`,
`duckdb` or `spark`. Each engine is one platform-wide value, never per stage, so
a promoted revision is built by the engine that built it in DEV. `polars`,
`duckdb` and `spark` run on `local`, `onprem`, `scaleway` and `ovhcloud`, with
vended credentials or, without STS, the stage's key (ADR 0019 D4); they are
refused on AWS and Azure. Enforced by: `Provider`, `Preset`, `Size`,
`QueryEngine`, `ComputeEngine`, `StageSpec` and `_compute_engine` in
`tools/olf/olf/common/profile.py`.

**D2. `spec.provider.type` selects a deployment target and the default
adapter for each capability; the adapter selectors are reserved and accept
only those defaults, except onprem's Kubernetes and S3 state backends.** The
selectors exist so that later choices are additive. Existing Kubernetes is a
provider, not a selection: `onprem` takes the operator's cluster, with no
foundation. On `onprem`, `storage.adapter: s3_compatible` also selects the
customer's own store. olf never creates or deletes the customer's state
namespace, state bucket or data buckets, and `olf infra destroy` never deletes
an object in that store. Store and state keys come from the environment, never
the profile, and the store key never enters Terraform or state. Every other
selection that is not the provider's default fails and names the issue that
implements it; it never silently deploys the default. The defaults and
`onprem`'s conditions are in the
[reference](../reference/deployment-profile.md#specprovider). Enforced by:
`_DEFAULT_ADAPTERS` and `_ADAPTER_TRACKERS` in
`tools/olf/olf/common/profile.py`.

**D3. In v1beta1, `aws` and `azure` are preview.** The schema accepts them,
but the beta compatibility promise covers `local`, `onprem`, `scaleway` and
`ovhcloud` only, and `olf profile validate` prints a notice for a preview
provider. Enforced by: `tools/olf/olf/common/commands/profile.py`.

**D4. The profile is `openlakeforge.io/v1beta1` `DeploymentProfile`, and what
the user wrote is never the same object as what it resolves to.**
`DeploymentTopology` is the one effective, fully defaulted result, and every
consumer reads it. A hand-written, fail-closed parser is the authority and
`docs/schema/deployment-profile.schema.json` is the versioned shape; neither
substitutes for the other. A `v1alpha1` file is not read: validation names
`olf project migrate`. Enforced by: `tools/olf/olf/common/profile.py`, the
schema, and `olf check contracts`, which exercises both.

**D5. An optional block that a profile may omit is added to v1beta1 without a
version bump.** Profiles that omit it resolve as before. `spec.access`,
`spec.identity`, `spec.project`, the sizing blocks and `spec.observability`
were added this way. Enforced by: `PROFILE_API_VERSION` in
`tools/olf/olf/common/profile.py`, which none of them changed.

**D6. Sizing uses only the `small | medium | large` vocabulary, and only a
tier the provider's root deploys is accepted.** `query`, `jobs` and `storage`
never carry CPU, memory, worker, heap, timeout or volume quantities. The one
place quantities are allowed is `spec.cluster.nodes`: a node type, a count and a
disk size, because they are cloud products the operator buys (D13). A tier a
provider's root cannot deploy fails validation. A size moves Helm values and the
run pods' environment, never a `ProjectRevision` or the project image. On
`scaleway` and `ovhcloud` the largest enabled stage's `query.size` also selects
the foundation's nodes, so a size change can resize or replace the node pool;
there is no separate cluster size. Defaults, rejected combinations and the rows
behind each size are in the
[reference](../reference/deployment-profile.md#specquery-and-specstorage).
Enforced by: `_UNSIZED_QUERY_PROVIDERS`, `_JOB_SIZED_PROVIDERS` and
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
repository resolves in a fixed order.** It names the source repository
(provenance only: `olf` builds the checked-out directory), the image repository
and an out-of-band pull Secret. A declared project never resolves to the public
example, and `openlakeforge.yaml` stays out of a `ProjectRevision` (ADR 0012).
The fields, rejections and order are in the
[reference](../reference/deployment-profile.md#specproject). Enforced by:
`resolve_project` in `tools/olf/olf/common/profile.py`.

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
service identities.** These are not profile fields: `runtime`, `spec.expose`
(public exposure waits for the cloud beta), personal workspace policy, raw CPU,
memory, worker or volume sizing, availability, raw namespaces, replicas,
resources, Helm values, Terraform modules or backends, IAM policies,
credentials, images, PVCs, buckets, catalogs and generated endpoints. The image
repository and pull Secret name of `spec.project` (D8) are the declared
exception. `DeploymentTopology` names services only logically (`catalog`,
`query`, `metadata_database`, `governance` shared; `orchestration`, `reporting`
per stage), never namespaces, Helm releases or endpoints; its one user-owned
fact is `identity` (`issuer_url`, `role_claim`, `role_mapping`), which the
provider contract must match (ADR 0014). The provider-contract resolver derives
the physical bindings from the topology (ADR 0003), and namespaces
(`olf-system` shared, `olf-<stage>` per stage) are derived outside it. Enforced
by: `DeploymentTopology` in `tools/olf/olf/common/profile.py` and
`stage_namespace` in `tools/olf/olf/common/deployment/context.py`.

**D12. The profile names the provider, and `--profile slim|full` is a
deprecated shorthand for one DEV stage.** `DeploymentContext` carries the
resolved topology and the selected stage. `--provider` is optional and must
match `spec.provider.type`. With no `--profile`, the profile is authoritative;
`--profile slim|full` resolves to one enabled DEV stage with that preset's
capability defaults on the profile's provider. A profile file that is invalid or
names another provider fails closed, with or without `--profile`; with no
profile file at all, the shorthand resolves on `--provider`, or `local`.
`onprem` runs the platform and artifacts phases only. There any `spec.access`
counts as published and needs sign-in, and `destroy` removes only namespaces
carrying olf's ownership labels, after confirmation
([reference](../reference/deployment-profile.md#specprovider)). Enforced by:
`resolve_topology` in `tools/olf/olf/infra/commands/_shared.py` and
`legacy_single_stage_topology` in `tools/olf/olf/common/profile.py`.

**D13. The profile owns the platform's shape.** It describes everything that
makes the platform what it is: the cluster (node pool, API access), the cloud
account, the tags on its resources and where its images come from. The
environment keeps only credentials, operator-machine paths (the kubeconfig),
retries and timeouts, and CI flags, so two people with the same
`openlakeforge.yaml` get the same platform. There is no generic override
(`helm_values`, `tfvars`): a need that recurs gets a typed field.
Developer-only variables (`PLATFORM_API_IMAGE`, `BUILD_*_IMAGE`,
`*_IMAGE_PLATFORM`) stay out of the profile, and `olf profile resolve` will
report any that are set (implemented by #1937). The project-code image tag is
not a profile field: it changes with every build and belongs to the
ProjectRevision (ADR 0012). Enforced by: nothing yet. The fields are decided
here and implemented by #1931 (`spec.provider.account`), #1932
(`spec.cluster.nodes`), #1933 (`spec.provider.tags`,
`spec.cluster.api_access_cidrs`), #1934 (`spec.images`), #1935
(`spec.platform.version`), #1936 (`spec.scheduling`), #1949
(`spec.access.portal.enabled`), #1937 (developer overrides reported by
`resolve`, `deploy` and `plan`) and #1930 (`spec.cluster.kubernetes_version`).

## Consequences

- `olf profile validate` and `olf profile resolve --json` show the effective
  topology before any mutation.
- The lifecycle commands consume `DeploymentTopology`, not flags.
- The local root gives each stage its own Trino at its own size (ADR 0019 D8);
  Scaleway and OVHcloud render one shared Trino, at the largest enabled stage's
  size.
- Every `query.size` is one coordinator, not workers. Workers wait for network
  flows to the coordinator and fault-tolerant execution (#324). The `medium` and
  `large` rows are provisional until they are measured.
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
- 2026-10-30 (#323): D6 added: sizing by name. D11 now excludes only raw values.
- 2026-10-31 (#326): D7: volumes grow in place.
- 2026-11-06: D12: `--provider` defaults to the profile's, and an invalid
  profile fails closed even with `--profile`.
- 2026-11-07 (#960): D6: `query.size` can be set per stage.
- 2026-11-07 (#996): D2, D3: what `provider.type` promises; `aws` and `azure`
  are preview.
- 2026-11-10 (#1056): D2: adapter selectors reserved with provider defaults.
- 2026-11-11 (#532): D4: the profile is `v1beta1`.
- 2026-11-16 (#1117): D5: optional `spec.observability`.
- 2026-11-17 (#23): D5: optional `alerts.platform_receivers`.
- 2026-12-07 (#1655): D2, D12: existing Kubernetes is the `onprem` provider,
  with no foundation phase.
- 2026-12-07 (#1670): D2: destroy on `onprem` is ownership-scoped.
- 2026-12-07 (#1671): D12: `onprem` deploys without `spec.access`, which is
  refused there.
- 2026-12-08 (#1696): D2: `onprem` can keep state in the cluster.
- 2026-12-08 (#1697): D2: `onprem` can use the customer's own store.
- 2026-12-09 (#1756): D2: `onprem` can keep state in the customer's bucket.
- 2026-12-09: D6: `query.size` accepts `medium` and `large` where the root sizes
  Trino; `spec.jobs.size` added.
- 2026-12-10 (#338): D6: the node pool follows the largest `query.size` on
  `scaleway` and `ovhcloud`.
- 2026-12-10 (#1786): D12: `spec.access` is accepted on `onprem` and counts as
  published.
- 2026-12-16: D1: `spec.query.engine` and `spec.compute.engine` added; `polars`
  is experimental.
- 2026-12-18: D1: `spec.compute.engine` accepts `duckdb` and `spark`, as
  experiments.
- 2026-12-18 (#1945): D1: the three also run on stores without STS.
- 2026-12-21 (#1929): D1, D3: the provider list and the beta promise match the
  reference. D6: quantities only in `spec.cluster.nodes`. D13 added: the profile
  owns the platform's shape.
- 2026-12-21: D1: `polars`, `duckdb` and `spark` are no longer experiments.
- 2026-12-21 (#1990): D1, D11: `spec.query.engine` accepts `duckdb`, as an
  experiment, on Slim `local` and `onprem` stages whose storage vends
  credentials; deploy refuses it.
- 2026-12-22 (#1996): D1: deploy accepts it, with `spec.identity.issuer:
  github`.
