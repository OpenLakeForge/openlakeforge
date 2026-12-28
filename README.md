# OpenLakeForge

**The open-source lakehouse you own end to end — self-hosted on your Kubernetes, storage and cloud account, and small enough for one data team to run.**

[![Release](https://img.shields.io/github/v/release/OpenLakeForge/openlakeforge?include_prereleases)](https://github.com/OpenLakeForge/openlakeforge/releases)  
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](/LICENSE)  
[![Status](https://img.shields.io/badge/status-beta-yellow.svg)](/docs/release/releasing.md#lifecycle-stages)

Building a modern data platform usually means assembling and operating
ingestion, orchestration, storage, catalog, governance and analytics tools.
**OpenLakeForge packages those pieces into one opinionated, open-source
lakehouse that runs entirely in your own infrastructure**, so a data team
that has to own its platform gets a complete, tested one instead of building
it. Run only the core data path, add governance and dashboards when you need
them, and keep the same architecture locally, on AWS, on Azure, on Scaleway or on OVHcloud.

It is built for:

- **Teams whose data must stay in their own infrastructure** — data
  sovereignty, data residency, or sector rules (public sector, health,
  finance) that rule out a SaaS warehouse.
- **Data teams that already run Kubernetes** and want an open,
  predictable-cost alternative to a proprietary warehouse, without
  assembling the platform themselves.
- **Consultancies and integrators** that deliver the same data platform to
  several clients and want one tested, reproducible base.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-local-dark.svg">
  <img alt="OpenLakeForge architecture: Dagster orchestrates dlt, Floe and dbt-trino over Bronze, Silver and Gold Iceberg tables in object storage, queried by Trino and Superset and governed by OpenMetadata" src="docs/assets/architecture-local-light.svg">
</picture>

> How the pieces fit together: [Architecture](/docs/architecture/overview.md).

## Why OpenLakeForge?

- 🛡️ **Yours end to end** — your infrastructure, your storage, your data; no third-party service in the data path. Apache-2.0.
- 🪶 **Run by a small data team** — assembled, pinned and tested, so you don't need a platform engineer to start.
- 🔁 **Build once, promote to production** — a change becomes an immutable project revision, tested in DEV and activated unchanged in PROD.
- 🧩 **Modular** — use the core data platform alone, or add governance and analytics.
- ☁️ **Deploy anywhere** — the local stack is complete; Scaleway, OVHcloud and your own K3s cluster are supported, and the AWS and Azure
  previews implement the same contracts for a subset of it.
- 🧊 **Open table format** — Apache Iceberg keeps storage independent from the engines that use it.
- 🏗️ **Infrastructure included** — Kubernetes, Terraform and Helm come with the platform.

## How it works

Data moves through three medallion layers, each owned by one tool:

|Layer|What happens|Technology|
|---|---|---|
|**Bronze**|Files, APIs and databases land as raw files in object storage|dlt|
|**Silver**|Technical contracts validate them into Iceberg tables|Floe|
|**Gold**|Business marts are modelled in SQL and run in the query engine|dbt-trino on Trino|

Dagster orchestrates every run. Around that path sit the shared services:

|Capability|Technology|
|---|---|
|Table format|Apache Iceberg|
|Data catalog|Apache Polaris / AWS Glue|
|Object storage|S3-compatible storage (SeaweedFS) / AWS S3|
|Service state|PostgreSQL / Amazon RDS|
|Governance and lineage|OpenMetadata _(optional)_|
|Dashboards|Superset _(optional)_|

Infrastructure sits behind provider-neutral contracts. The local provider
implements all of them; the AWS, Azure, Scaleway and OVHcloud adapters implement the storage,
catalog, query, orchestration, governance and analytics ones. Scaleway and OVHcloud add network
policy, ingress and the node log collector; AWS and Azure have none of these, nor identity, yet.
→ [How the providers differ](/docs/architecture/overview.md#providers)

### Is it a good fit?

|Good fit|Not yet|
|---|---|
|Data that must stay on your own Kubernetes, storage and cloud account|Streaming workloads: v1 is batch-first|
|A data team on Kubernetes that wants an open alternative to a proprietary warehouse|Production-critical use: the project is in beta|
|An integrator deploying the same platform for several clients|Teams that want a fully managed SaaS|
|A small team that wants a batch lakehouse without building the platform first|A small team with no Kubernetes and no residency constraint: a managed warehouse is simpler|

## Quickstart

Deploy a local, single-stage Slim platform on Kubernetes in Docker. You need
**Docker** and **[uv](https://docs.astral.sh/uv/)**; `olf` provisions its own
pinned Terraform, Helm, kubectl and kind.

```bash
uv tool install "openlakeforge==0.9.0b1" --python 3.12 --prerelease allow

mkdir my-lakehouse && cd my-lakehouse
olf init                      # writes openlakeforge.yaml and lakehouse_code/
olf infra deploy   # builds the kind cluster and the whole platform
```

Then open the portal at `http://olf.localhost`, run an example data product in
Dagster and check it end to end: the
[Quickstart](docs/get-started/quickstart.md) walks through each step. New to
the vocabulary? Read the [Introduction](docs/get-started/introduction.md) and
[Concepts](docs/get-started/concepts.md).

### Your project

`olf init` creates a writable project. The platform itself (Terraform, Helm,
images) stays in the installed distribution, so your repository holds only
what you own:

```text
my-lakehouse/
├── openlakeforge.yaml      # Deployment Profile: provider, stages, preset
└── lakehouse_code/
    ├── governance.yml      # domains and data products
    ├── bronze/             # sources and their dlt loaders
    ├── silver/             # Floe project: one file per entity, grouped by domain
    ├── gold/               # dbt projects per product
    ├── pipelines/          # Dagster code location; one job per product
    └── dashboards/superset/
```

Add your own with `olf source new`, `olf domain new` and `olf product new`; the
[Tutorial](/docs/tutorial/01-tour-the-platform.md) builds one step by step.
The default **Slim** preset runs the ingestion-to-Gold path; `preset: full`
adds OpenMetadata and Superset.

## Stages: from a commit to PROD

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/stage-promotion-dark.svg">
  <img alt="Stage promotion: a merged pull request builds one image and one project revision, which is activated in the DEV namespace, tested, approved, and then activated unchanged in PROD" src="docs/assets/stage-promotion-light.svg">
</picture>

A profile can enable `dev`, an optional `uat`, and `prod`, each with its own
namespace, Dagster, buckets and catalog in one cluster. A change is built
**once** into an immutable project revision, activated in DEV, validated, then
activated unchanged in PROD; PROD never rebuilds. Two GitHub Actions automate
it: [CI/CD and environment promotion](/docs/guides/promote-dev-to-prod.md).

## Deploy to the cloud

The same project runs in your own cloud account:

- ☁️ **AWS** _(preview)_ — EKS, ECR, S3, RDS PostgreSQL and Glue:
  [Deploy to AWS](/docs/guides/cloud/deploy-to-aws.md)
- ☁️ **Azure** _(preview)_ — AKS and ACR with the in-cluster platform services:
  [Deploy to Azure](/docs/guides/cloud/deploy-to-azure.md)
- ☁️ **Scaleway** — Kapsule and Object Storage with the in-cluster platform services:
  [Deploy to Scaleway](/docs/guides/cloud/deploy-to-scaleway.md)
- ☁️ **OVHcloud** — Managed Kubernetes and Object Storage with the in-cluster platform services:
  [Deploy to OVHcloud](/docs/guides/cloud/deploy-to-ovhcloud.md)
- 🖥️ **Your own K3s cluster** — on-prem, with the in-cluster platform services:
  [Deploy to your own cluster](/docs/guides/deploy-to-your-cluster.md)

## Documentation

- 📚 [Documentation home](/docs/README.md): Introduction → Quickstart → Tutorial
- 🧭 [Guides](/docs/guides/local-installation.md) ·
  📖 [CLI reference](/docs/reference/cli.md) ·
  🏗️ [Architecture](/docs/architecture/overview.md)
- 📦 [Compatibility matrix](/docs/reference/compatibility-matrix.md) ·
  📝 [Changelog](/CHANGELOG.md) ·
  🗺️ [Roadmap](https://github.com/OpenLakeForge/openlakeforge/milestones)

## Project status

OpenLakeForge is **beta** and under active development. The beta covers the
local provider with the Slim and Full presets, Scaleway, OVHcloud and on-prem K3s; AWS and Azure are previews
([lifecycle stages](/docs/release/releasing.md#lifecycle-stages)). The local provider is complete;
the cloud adapters cover a subset of its modules and their validation
and support maturity differ.
Follow the [milestones](https://github.com/OpenLakeForge/openlakeforge/milestones)
for the current direction.

## Contributing

Contributions, experiments and feedback are welcome. Start with [CONTRIBUTING.md](/CONTRIBUTING.md); [AGENTS.md](/AGENTS.md) contains the repository map, architectural rules, development workflow and validation gates.

## License

OpenLakeForge is released under the [Apache License 2.0](/LICENSE).
