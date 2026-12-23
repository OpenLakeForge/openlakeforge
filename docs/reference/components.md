# Components and services

The open-source components OpenLakeForge deploys, which providers run each one,
and the URL each user-facing service is published at. The versions this release
pins are in
[`release/component-catalog.yaml`](../../release/component-catalog.yaml);
image digests, Helm charts and Terraform providers are also listed in the
[Compatibility matrix](compatibility-matrix.md).

## Platform services

| Component | Role | Local | AWS | Azure |
| --- | --- | --- | --- | --- |
| [Dagster](https://dagster.io/) | Orchestration: one asset graph and one job per data product, one instance per stage | yes | yes | yes |
| [Trino](https://trino.io/) | SQL engine over the Iceberg catalog; dbt builds Gold through it | yes | yes | yes |
| [Apache Polaris](https://polaris.apache.org/) | Iceberg REST catalog | yes | AWS Glue instead | yes |
| [SeaweedFS](https://github.com/seaweedfs/seaweedfs) | S3-compatible object storage for Bronze, Silver, Gold and run artifacts | yes | Amazon S3 instead | yes |
| [PostgreSQL](https://www.postgresql.org/) | Metadata databases of the platform services | yes | Amazon RDS instead | yes |
| [Apache Superset](https://superset.apache.org/) | Dashboards over Gold tables, one instance per stage with `analytics` on | Full | Full | Full |
| [OpenMetadata](https://open-metadata.org/) | Governance: domains, data products and lineage, with an [OpenSearch](https://opensearch.org/) index | Full | Full | Full |
| [Traefik](https://traefik.io/) and [cert-manager](https://cert-manager.io/) | Ingress and route certificates | with `spec.access` | no | no |
| [oauth2-proxy](https://oauth2-proxy.github.io/oauth2-proxy/) | The role-checking perimeter | with `spec.identity` | no | no |
| [Dex](https://dexidp.io/) | GitHub sign-in | when `spec.identity.issuer` is `github` | no | no |

## Data tooling

These run your pipelines from the `project-code` image built from
`lakehouse_code/`. Its Python package versions are locked in
[`requirements.lock`](../../images/project-code/requirements.lock).

| Component | Role |
| --- | --- |
| [dlt](https://dlthub.com/) | Extracts a source into Bronze |
| [Floe](https://github.com/malon64/floe) | Validates Bronze against a domain contract and writes Silver Iceberg tables; rejected rows are quarantined |
| [dbt](https://www.getdbt.com/) with dbt-trino | Builds Gold models on Trino |
| [dbt-polars](https://github.com/datamindedbe/dbt-polars) | Builds Gold models with Polars when `spec.compute.engine` is `polars` |
| [Apache Iceberg](https://iceberg.apache.org/) | Table format of Silver and Gold |
| [DuckDB](https://duckdb.org/) | Runs Floe's merge write modes (`merge_scd1`, `merge_scd2`) against the Iceberg catalog; the `httpfs`, `aws`, `iceberg` and `avro` extensions are installed at image build, so a Floe Job downloads nothing |

## Service URLs

Routes exist on the local provider when the Deployment Profile declares
`spec.access`, which `olf init` does. `<base>` is `spec.access.base_domain`,
`olf.localhost` by default. The scheme is `http` with `tls: none` and
`https` otherwise.

| Service | URL | Present when |
| --- | --- | --- |
| Portal | `<scheme>://<base>` | always |
| Dagster | `<scheme>://dagster-<stage>.<base>` | one per enabled stage |
| Superset | `<scheme>://superset-<stage>.<base>` | one per stage with `analytics` on |
| Trino UI | `<scheme>://trino-<stage>.<base>` | one per enabled stage |
| OpenMetadata | `<scheme>://openmetadata.<base>` | a stage has `governance` on |
| Sign-in (Dex) | `<scheme>://auth.<base>` | `spec.identity.issuer` is `github` |

Polaris, SeaweedFS, the databases and code servers are never published; reach
them with `olf infra forward`. On AWS and Azure every service is reached with
`olf infra forward`. Which role may open each service is in
[Roles and permissions](roles-and-permissions.md).
