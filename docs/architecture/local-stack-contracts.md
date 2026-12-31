# Local Provider Contract Implementation

The local lakehouse stack is one implementation of the provider contracts
described in `provider-contracts.md`. It is assembled by Terraform in
`infra/terraform/environments/local`. Service modules exchange contracts through
Kubernetes service DNS names and Kubernetes Secrets, not generated files.

The local root normalizes provider contracts in `contracts.tf`. The foundation
contract is read from the local kind foundation Terraform state, and runtime
scripts load contract-derived defaults through
provider contract hydration inside `olf`.

The root is stage-aware: it takes the resolved `DeploymentTopology` (ADR 0011)
as typed variables and derives every namespace from it. Shared services run
once in `olf-system`; each enabled stage owns `olf-<stage>` with its own
Dagster and, where analytics is enabled, its own Superset. Every service
endpoint below is namespace-qualified, because a stage-scoped pod cannot
resolve a bare service name in another namespace.

On-prem applies the same root to your own cluster
([guide](../guides/deploy-to-your-cluster.md)). Local credentials, basic app
auth, and port-forwarded access are development-only choices, not production
controls.

## Cluster Contract

Local uses a kind cluster created by the Terraform root
`infra/terraform/foundations/local-kind`, exposed as
`olf infra deploy --provider local --phase foundation`. The platform Terraform root
`infra/terraform/environments/local` then applies OpenLakeForge into the
`kind-openlakeforge-local` Kubernetes context. The cloud providers keep the same
two-root model: their foundation creates a managed Kubernetes cluster before
the platform phase runs ([Provider contracts](provider-contracts.md)).

## Storage Contract

SeaweedFS exposes the local S3-compatible API at:

```text
http://seaweedfs-s3.olf-system:8333
```

The storage module owns:

- S3 access credentials in `seaweedfs-s3-creds`
- the Bronze landing bucket `lakehouse-<stage>-bronze` (raw CSV files, owned by ingestion)
- the Silver Iceberg bucket `lakehouse-<stage>-silver` (Floe-validated tables, owned by Floe)
- the Gold Iceberg bucket `lakehouse-<stage>-gold` (dbt business marts, owned by dbt)
- the local ops/artifact bucket `<prefix>-ops`
- path-style S3 access
- region `us-east-1`

Downstream services consume only the endpoint, bucket names, region, and Secret
key references. They should not assume SeaweedFS beyond the local provider
profile.

Product Floe contracts refer to the Bronze bucket through the logical
`lakehouse_bronze` storage alias, to the Silver bucket through
`lakehouse_silver`, and to the ops bucket through `openlakeforge_ops` for Floe
run reports.

The local SeaweedFS module also exposes the built-in Filer and Master HTTP UIs
through the storage contract. They are local development inspection surfaces,
not production access controls:

- Filer UI: `svc/seaweedfs-filer-client:8888`, port-forwarded to
  `http://localhost:8888`
- Master UI: `svc/seaweedfs-master:9333`, port-forwarded to
  `http://localhost:9333`

Use `uv run --project tools/olf --locked olf infra forward --provider local` for all local services, including the SeaweedFS Filer
and Master UIs. The Filer UI talks directly to SeaweedFS, so it avoids a second
S3 browser component and manual S3 backend credential setup.

## Metadata Database Contract

The local metadata database contract is implemented by the shared in-cluster
PostgreSQL module. Dagster, OpenMetadata, and Superset consume database host,
port, database names, users, and Kubernetes Secret references for passwords.

A future cloud provider can replace this with a managed PostgreSQL-compatible
database if it exposes the same contract.

## Catalog Contract

Polaris exposes the Iceberg REST catalog at:

```text
http://polaris.olf-system:8181/api/catalog
```

The catalog module owns:

- local catalog type `rest`
- local catalog provider `polaris`
- root bootstrap credentials in `polaris-bootstrap-credentials`

`olf`'s Polaris bootstrap creates, after the platform apply:

- the `lakehouse_dev` warehouse with `default-base-location: s3://<prefix>-dev-silver/`
- allowed S3 locations `s3://<prefix>-dev-silver/` and `s3://<prefix>-dev-gold/`
- `polaris.config.drop-with-purge.enabled=true` on the warehouse, so Trino can
  drop tables and dbt's temporary views (ADR 0004)
- each stage's processing principal (`olf-<stage>-processing`, whose token
  dbt sends through Trino and Floe presents), its role grant on that stage's
  catalog only, and its OAuth credentials in
  `polaris-<stage>-processing-creds` in the stage namespace
- each stage's `trino-catalog-<stage>` principal, with no grant, whose
  credentials in `polaris-<stage>-trino-catalog-creds` the stage's Trino
  catalogs use only for their configuration call
- each stage's deployer principal, which `olf infra catalog sync-namespaces`
  uses, and its OAuth credentials in the stage namespace
- the removal of the legacy dbt principal and `polaris-dbt-creds`: Gold
  writes go through Trino

The artifacts phase (`olf infra catalog sync-namespaces`, run by `olf infra
deploy`) creates, from the project descriptors:

- product Silver namespaces such as `sales_silver` with storage
  locations under `s3://<prefix>-dev-silver/<namespace>/`
- product Gold namespaces such as `order_revenue_gold` with storage
  locations under `s3://<prefix>-dev-gold/<namespace>/`

Trino, Floe, and dbt consume the generic catalog type/provider metadata plus the
local Polaris REST URI, token URI, warehouse name, OAuth scope, and Secret key
references. Future provider profiles can satisfy the same catalog contract with
another Iceberg catalog implementation, such as AWS Glue, without requiring
local to stop using Polaris.

Product Floe contracts refer to this implementation through the logical
`iceberg_catalog` alias. dbt runtime profiles consume
`OPENLAKEFORGE_CATALOG_*` environment variables instead of Polaris-specific
runtime variable names.

## Query Contract

Trino exposes SQL over HTTP at:

```text
http://trino.olf-<stage>:8080
```

Each stage runs its own coordinator in its own namespace; the stage's
`query.endpoint` in the provider contract names it.

The Trino Iceberg catalog uses environment-variable secret substitution for all
credentials. The mounted catalog file must contain placeholders such as
`${ENV:AWS_ACCESS_KEY_ID}` rather than literal secret values.

## Reporting Contract

Superset exposes the local BI UI over HTTP at:

```text
http://superset.olf-<stage>:8088
```

Superset uses the shared PostgreSQL service for metadata and chart-managed Redis
for its cache. It runs no Celery worker. Report assets are not seeded by
Terraform bootstrap. They are source-controlled under
`lakehouse_code/dashboards/superset/<dashboard>/` and imported through the
Superset REST API by the local/CD report deployment step.

OpenMetadata receives the Superset service connection during governance
bootstrap, but reports appear in OpenMetadata only after the Superset dashboard
metadata ingestion pipeline crawls the running Superset instance. Importing a
report bundle into Superset and crawling it into OpenMetadata are intentionally
separate steps.

Superset uses local development credentials by default. A future identity
provider implementation should replace this through an identity contract rather
than changing report artifact ownership.

## Orchestration Contract

Dagster exposes the local UI and GraphQL API over HTTP at:

```text
http://dagster-dagster-webserver.olf-<stage>:80
```

The orchestration module owns:

- the Dagster Helm release
- shared PostgreSQL credentials for Dagster metadata
- the `openlakeforge-dagster` code location loading `lakehouse_code.pipelines.definitions`
- one user-code pod by default; a multi-entry `code_locations` configuration
  remains available when domains need isolated code-location loading and restarts
- the Kubernetes run launcher
- the local project-code image reference `ghcr.io/openlakeforge/openlakeforge/project-code:local`
- S3-backed Dagster compute logs under `s3://<prefix>-ops/logs/dagster/compute`

Local development uses `olf infra deploy --provider local --phase platform` for
Terraform-managed platform resources and
`olf infra deploy --provider local --phase artifacts` for dynamic domain artifacts.
Dagster builds the Floe asset graph in memory from the Floe project in the
project-code image and a profile it renders from the stage's contract values,
and runs Floe in one Kubernetes Job per domain on the same image. Terraform
provisions the ops bucket and passes the artifact base URIs Floe reports and
logs are written under.
dbt-trino runs inside Dagster Kubernetes run pods from the project-code image
and writes Gold Iceberg marts to each product's Gold namespace in the
`lakehouse_dev` Polaris warehouse.

## Observability Contract

The local observability adapter is `observability.object_log_archive`. It does
not deploy Loki, Grafana, Prometheus, or tracing. Dagster compute logs, Floe
reports, dbt run artifacts, and Kubernetes pod logs are archived to
`<prefix>-ops` under the stage's `activations/<stage>/` prefix, using
stable prefixes:

- `logs/dagster/compute/`
- `logs/k8s/namespace=<namespace>/date=<YYYY-MM-DD>/hour=<HH>/`
- `floe/reports/<domain>/run_<id>/`
- `run-artifacts/dbt/<domain>/<product>/<dagster_run_id>/`

## Secrets, Identity, and Access Contracts

Local secrets are Kubernetes Secrets generated by in-cluster Jobs and, for the
Polaris principals and the OpenMetadata bots, by `olf` after the platform apply.
Local identity is development-only basic authentication for services that need
an initial user. Local access is `kubectl port-forward` through
`uv run --project tools/olf --locked olf infra forward --provider local`.

Future provider profiles should satisfy equivalent secrets, identity, and access
contracts without forcing local to run Vault, an identity issuer, or ingress/TLS services.
