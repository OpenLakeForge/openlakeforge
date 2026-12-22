# ADR 0010: Cloud provider implementations (AWS, Azure, Scaleway, OVHcloud)

| | |
| --- | --- |
| Status | Binding; AWS and Azure are proof-of-concept maturity, Scaleway, OVHcloud and on-prem are supported in the beta |
| Built | AWS ✔ (verified end to end against a live account) · Azure ✔ (`terraform validate`/`plan` only) · Scaleway ✔ (live deploy passed in `nl-ams` 2026-12-08, with published access over ACME and sign-in; deploy, full e2e and destroy passed there 2026-12-11 with the Slim preset; the e2e drills and walkthrough run on local kind only) · OVHcloud ✔ (live deploys passed in `GRA11` 2026-12-09 and 2026-12-10, with published access over ACME; on the second every e2e assertion that applies to the slim stack passed; the published `v0.8.0-beta.1` passed deploy, full e2e and destroy there 2026-12-14 with the Full preset; the Dex perimeter drills and walkthrough run on local kind only) |

## Context

Local and Azure use Polaris while AWS uses Glue. Shared DEV, optional UAT and
PROD stages run in one cluster (v0.3). Reusing one Glue catalog with the same
unqualified database names would collide across stages or force a
provider-specific SQL naming scheme. A native Glue catalog per stage is
unavailable: the account's Glue service rejects `CreateCatalog`
(`InvalidInputException: Create glue native catalog is not supported`), an
account- and region-level restriction confirmed directly against the account,
not a provisioning bug. AWS is to move to Polaris (#681, ADR 0019), which
makes the Glue design below transitional.

## Decision

**D1. Local and Azure keep a shared Polaris service with one physical catalog
per enabled stage.** Each is a real, separate catalog, so owner/layer
namespaces (for example `sales_silver`) need no further qualification.
Polaris uses its own persistent PostgreSQL role and database: catalog state
must survive a pod restart, and an in-memory metastore would lose catalogs,
namespaces, principals and tables. Polaris credentials reach workloads
through Kubernetes Secret references, never Terraform outputs or rendered
Helm values.

**D2. AWS provisions every stage against the account's one default Glue
catalog, separated by a namespace prefix.** The catalog ID is the bare
12-digit account ID with no suffix, and no `aws_glue_catalog` resource is
created. The logical SQL alias is still `lakehouse_<stage>` for every
provider, but on AWS it names a set of prefixed physical databases inside the
shared catalog: every physical Glue database/schema name is prefixed with
`<catalog_name>_` (for example `lakehouse_dev_sales_silver` instead of
`sales_silver`). `lakehouse_dev.sales_silver.orders` and
`lakehouse_prod.sales_silver.orders` therefore select the same Glue catalog
ID and differ only in which prefixed database Trino resolves `sales_silver`
to. Enforced by: `namespace_prefix` in `resolve_physical_names`
(`packages/core/openlakeforge_core/inventory.py`).

**D3. On AWS, stage isolation is the namespace prefix, enforced in two
layers.** IAM scopes each stage's Pod Identity role to `database/<prefix>_*`
and `table/<prefix>_*/*` Glue ARNs (with the bare `catalog` resource, since
the shared catalog cannot be scoped per stage). Trino's file-based access
control adds a `tables` rule granting a stage's identity full privileges only
on `<prefix>_.*` schemas and denying everything else; the `catalogs` rule
alone only gates which catalog a client may use, and every stage's schemas
are physically visible from every Glue stage's catalog. The shared Trino's
own role spans every stage's prefixes, so a query through Trino meets only the
`tables` rule, which matches the claimed Trino user name
([technical debt](../technical-debt.md)). OpenMetadata has a separate
read-only role. Enforced by: `infra/terraform/environments/aws-poc/main.tf`
(IAM) and `infra/terraform/modules/query/trino/main.tf` (`tables`).

**D4. AWS stage contracts carry no credentials, and runtime access is
stage-scoped.** A contract carries the Glue region, the catalog ID (the bare
account ID, shared across stages) and the workload-identity reference. A
stage runtime receives only its storage, catalog alias, activation prefix and
identity reference.

**D5. AWS workload identity is EKS Pod Identity, not IRSA.** The validation
environment cannot create the IAM OIDC provider IRSA needs. The contract
stays `identity.aws_pod_identity`, and AWS storage and catalog authentication
use the stage's workload-identity reference rather than static keys. Azure
keeps AKS OIDC readiness; local keeps development-only Kubernetes Secrets.

**D6. AWS replaces contract implementations; Azure relocates hosting.** AWS
uses EKS, S3 for Bronze/Silver/Gold/ops, RDS PostgreSQL, ECR and Pod Identity
behind the existing capability interfaces. Azure uses AKS and ACR and keeps
SeaweedFS, Polaris and in-cluster PostgreSQL. Trino stays the query path;
Athena is deferred because it would change query cost, Superset
connectivity, validation and runtime contracts.

**D7. The cloud roots stay at proof-of-concept scope.** Account-specific
tags, ownership, region and cluster naming stay in the profile or environment
variables. *Amended 2026-12-22 (#1933): they used to stay in ignored
`sandbox.tfvars` files. `olf` no longer reads those files for the foundation or
the platform and refuses them; the profile carries the settings.* The AWS and Azure roots keep local Terraform
state, Kubernetes Secrets, port-forward access, no ingress/TLS, no external
secret manager and no Lake Formation. Secure state, private networking, least
privilege and external secrets belong to the secure beta profile.

**D9. A sovereign-cloud foundation keeps its state in the provider's Object
Storage.** The foundation creates the cluster, so its state can live neither
there nor on one workstation. A root that keeps remote state declares an
empty `backend "s3" {}` in `backend.tf`; `olf` completes it at init from a
backend file with no credential in it. Each deployment gets one versioned
bucket, `<name>-tfstate-<first block of the project ID>` (bucket names are
global), with one key per lifecycle state, `openlakeforge/<name>/foundation.tfstate`
and `.../platform.tfstate`. Locking is S3-native (`use_lockfile`): Scaleway
refuses a second writer's conditional write with `PreconditionFailed`.
Keys come from the provider's own environment variables only, and
`olf infra destroy` never deletes the bucket. Scaleway's foundation is the
first root to do this. OVHcloud keeps its state at `https://s3.<region>.io.cloud.ovh.net`,
the Managed Kubernetes region mapped to the Object Storage one (`GRA11` to
`gra`, `EU-WEST-PAR` to `eu-west-par`), with the first 8 characters of
`OVH_CLOUD_PROJECT_SERVICE` in the bucket name and the keys in `OVH_S3_ACCESS_KEY`
and `OVH_S3_SECRET_KEY`. Scaleway's state bucket also gets a policy that
admits only the operator's key. OVHcloud has no bucket policies: its bucket is
private to the operator's S3 user by ACL (a policy-less user of the same project
is denied, verified 2026-12-08) and reachable only by users whose S3 policy
grants it, such as `Resource: "*"`. `olf infra state status` reports whether the
ACL is still private; olf does not change it. The OVHcloud provider gives up
while a new cluster installs (the API answers 500 for about 3 minutes) and
leaves it out of state, so the foundation deploy first waits for such a
cluster (named `k8s-<profile>`) to be READY and imports it, rather than
planning a second one (#1719). It does the same for the node pool `default`
of the cluster in its state, whose name a second create would refuse.

**D8. One generic S3-compatible adapter serves every store OLF does not
run.** `storage.s3_compatible.generic` names an endpoint, region, path-style
addressing and, per stage, the Secret holding its static key; the contract
carries references, never key material. `sts_endpoint` and `sts_role_arn` are
declared together or not at all, because the role Polaris assumes belongs to
the store. A Polaris stage on this adapter may declare neither: it then runs
keyed, with the stage's static key in the engines (ADR 0019 D4), and no other
adapter may. The local root offers the adapter two ways: pointed at
SeaweedFS's own S3 port with `storage_adapter = "s3_compatible"`, or, on
`onprem`, at the customer's own store with `storage_endpoint` (no SeaweedFS;
pre-existing customer-owned buckets that destroy never deletes; one
operator-supplied key in a Secret olf writes with kubectl, so no key reaches
Terraform or its state; egress opens to the addresses its host resolves to at deploy); a cloud root gains it with its provider (#336, #337). The identities a store's keys must cover are listed in
[Storage identities](../reference/storage-identities.md).

## Consequences

- No new Iceberg catalog technology: Polaris for local and Azure, Glue for
  AWS.
- Physical Glue and S3 names stay out of Deployment Profiles and
  `lakehouse_code` descriptors, but every consumer that resolves a physical
  Glue database/schema name (Floe's per-domain profile rendering, `olf infra
  catalog sync-namespaces`, dbt profile and source schema config) must apply
  the same `namespace_prefix`, or it silently resolves to the wrong stage's
  database, or IAM denies.
- External secrets, ingress, network policy and live cross-stage isolation
  probing (proven for local) are not wired for AWS or Azure.

## Boundaries

| Not decided here | Where |
| --- | --- |
| The provider contracts the clouds implement | ADR 0003, `docs/architecture/provider-contracts.md` |
| Ingress and TLS on the local root | ADR 0013 |
| AWS moving from Glue to Polaris | ADR 0019 D14 (#681) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| A native Glue catalog per stage | The account's Glue service rejects `CreateCatalog` |
| One Glue catalog with unqualified database names | Stages collide, or SQL needs a provider-specific naming scheme |

## History

- 2026-08-28: Rewritten for v3 stages: a custom Glue catalog per stage
  replaced the single AWS Glue catalog mapping.
- 2026-08-31 (#114): D2 and D3 replace the catalog-per-stage design, which
  the account's Glue service does not support.
- 2026-11-22 (#1384): Rewritten in the standard form; no decision changed.
- 2026-12-01 (#1518): D3 records that IAM does not isolate stages through the
  shared Trino, whose Glue access is now limited to the stage prefixes, and
  that OpenMetadata reads through its own read-only role.
- 2026-12-05 (#334): D8 adds the generic S3-compatible storage adapter
  contract; no adapter outside local uses it yet.
- 2026-12-05 (#1611): D8 admits a Polaris stage without `sts_endpoint` for
  this adapter (keyed mode, ADR 0019 D4) and points to the identity list.
- 2026-12-08 (#1697): D8: the local root's generic adapter can point at the
  customer's own store on `onprem`, replacing SeaweedFS.
- 2026-12-07 (#1599): D9 records remote Terraform state in the provider's
  Object Storage, starting with the Scaleway foundation; D7 now names the
  AWS and Azure roots as the ones keeping local state.
- 2026-12-07 (#1639): D9 adds OVHcloud's endpoint, region mapping and key
  variables.
- 2026-12-08 (#1719): D9 notes that the OVHcloud foundation adopts a cluster
  the provider created but did not record.
- 2026-12-15: D9 extends that adoption to the cluster's node pool.
- 2026-12-10 (#1628): Scaleway is documented as a preview, with a deploy guide
  and a compatibility row; promotion to supported waits for #336's evidence.
- 2026-12-10 (#1643): OVHcloud is documented as a preview, with a deploy guide
  and a compatibility row; promotion to supported waits for the same evidence.
- 2026-12-12 (#1628): Scaleway is supported in the beta, after #336's live
  run (deploy, full e2e and destroy, 2026-12-11); its guide records the
  monthly cost of each size.
- 2026-12-14 (#1643): OVHcloud is supported in the beta, after run 7 of the
  published `v0.8.0-beta.1` (deploy, full e2e and destroy in `GRA11`); the
  Dex perimeter drills run on local kind only (#1866).
- 2026-12-12 (#804): on-prem K3s is supported in the beta, after the run on
  three real K3s VMs with Longhorn (deploy, query and destroy); the guides
  record what was tested.
