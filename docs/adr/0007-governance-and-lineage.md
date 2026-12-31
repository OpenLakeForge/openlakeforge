# ADR 0007: Governance and lineage

| | |
| --- | --- |
| Status | Binding |
| Built | local, Scaleway and OVHcloud ✔ · AWS and Azure: one governed stage registered (#131), no quality reconciler |

## Context

Floe writes Silver and dbt writes Gold, and both can report what they wrote as
OpenLineage events. The goal is a governed catalog with end-to-end lineage and
quality results. Two earlier designs, a normalising lineage proxy and lineage
pushed from Dagster, produced graphs the engines had not reported. OpenMetadata
has had no Iceberg connector since 1.13, so OpenLakeForge brings its own source
for Polaris. The catalog consumes the per-run quality manifest (ADR 0023) rather
than re-running checks.

## Decision

**D1. OpenMetadata is the governance target, and it is optional.** It provides
catalog discovery, domain and data-product entities, lineage and quality
results. It is deployed only when a stage enables governance (the Full
profile); Slim omits it, and its e2e assertions are skipped rather than failed.
The artifacts phase seeds domains, data products and the medallion bucket
containers over REST. Enforced by: `module "openmetadata"`'s
`count = local.governance_enabled ? 1 : 0` in
`infra/terraform/environments/local/main.tf`.

**D2. One OpenMetadata per deployment; stage is carried by service identity,
never by a Domain.** Every governed stage gets its own
`<catalog service>.lakehouse_<stage>` database root, a `dagster_<stage>`
pipeline service and, when it also enables analytics, a `superset_<stage>`
dashboard service. The catalog service is `polaris`, or `aws_glue` on AWS.
The bootstrap removes the services of a stage that stopped being governed.
Enforced by: `bootstrap_inputs` in `tools/olf/olf/infra/openmetadata/_platform.py`
and `_stage_services.py`.

**D3. The lakehouse service crawls Polaris, one governed stage's catalog at a
time, and never deletes.** Every stage is one catalog, `lakehouse_<stage>`. The
crawl reads Polaris's Iceberg REST API as the read-only `openmetadata`
principal, with no query engine; on AWS Glue it still goes through Trino. The
service's stored type stays `Trino` on both: OpenMetadata refuses to change it
in place, and the profiler (D15) needs SQL. The crawl never marks schemas or
tables deleted, so it cannot retire what D5 registered. Enforced by:
`ingestion_config` in `tools/olf/olf/infra/openmetadata/_ingestion.py` and
`polaris_source.py`.

**D4. Domains are set on schemas, and a data product's assets are its Gold
tables.** `olf infra openmetadata deploy-metadata` adds each stage's domains and
descriptions under that stage's root and sets a domain on the
`<domain>_silver` and `<product>_gold` schemas, which its tables inherit. A
product's assets are attached once the crawl has found them; its Silver inputs
appear as lineage. Every entity it creates or manages is marked `olfManaged`, an
existing entity is changed only in the fields OLF owns, and no entity is deleted.
A tag or a metric lineage edge that Git no longer declares is removed only when
OpenMetadata records the deploy's own bot as its author
([metadata ownership](../guides/operations/metadata-ownership.md)). Enforced by:
`MetadataReconciler` in
`packages/lakehouse-services/openlakeforge_services/metadata_reconciler.py`.

**D5. Each governed stage's lineage lands on its own tables, which are
registered at activation.** Each stage emits under its own `dagster_<stage>`
namespace, so its edges stay on its own tables. A model that reads no table is
on no edge, so `deploy-metadata` registers every `<domain>_silver` and
`<product>_gold` schema and every table the stage's pipelines write. A table is
only ever created, never overwritten; the crawl adopts it by name. Edges are
recorded without a pipeline reference, and nothing may rely on pipeline
entities. Enforced by: `assert_openmetadata_stage_lineage` in
`tools/olf/olf/infra/e2e/_assertions.py`.

**D6. Lineage is emitted by the engine that performed the write, natively and
directly to OpenMetadata, or it is not emitted.** Floe and dbt-trino send
OpenLineage events to OpenMetadata's `/api/v1/openlineage/lineage`, and
OpenMetadata owns entity resolution and persistence. Each domain's Floe Job
receives the ingestion-bot JWT as `OPENLINEAGE_API_KEY` through a
`secretKeyRef`, so the token never enters the profile or the Job spec (AGENTS.md
rule 7). `openlineage-dbt` ships in the project-code image, and Dagster sets the
product job name so events carry stable logical identities. There is no lineage
proxy and no lineage REST push. Enforced by:
`packages/runtime/openlakeforge_runtime/floe_profile.py`.

**D7. The dataset namespace is the catalog identity.** It is `polaris` locally
and on Azure and `aws_glue` on AWS. dbt-trino's namespace is the Trino URI it
connects to, dbt-polars's is the catalog's REST address, and dbt-duckdb's is
`duckdb://:memory:`. All are mapped to the catalog service. Only the HTTP
listener is mapped (ADR 0016 D1). Enforced by: `_trino_namespaces` in
`tools/olf/olf/infra/openmetadata/_platform.py` and `enable_openlineage` in
`_catalog_seed.py`.

**D8. Quality results reach OpenMetadata from the quality manifests, through
its TestCase APIs.** A short-lived reconciler publishes the per-run manifest in
the stage's ops bucket. OpenMetadata never reruns Floe or dbt. This is the one
place the platform writes to the catalog on an engine's behalf, and it is
quality only. Native dbt `run_results.json` ingestion never creates test
results; native dbt metadata ingestion may enrich the catalog later on that
condition
([routes](../reference/health-signals.md#openmetadata-limits-and-routes)).
Enforced by: `QualityPublisher` in
`packages/lakehouse-services/openlakeforge_services/quality_publisher.py`.

**D9. Publication runs after the pipeline run, never inside it.** It runs on a
schedule and on demand, keyed by stage and Dagster run. A run's outcome never
depends on OpenMetadata being reachable; a failed publication is a retriable
state shown beside the pipeline's quality, not instead of it, and kept in the
stage's ops bucket, not a new database
([publication](../reference/health-signals.md#quality-publication-to-openmetadata)).
Slim has no reconciler: no OpenMetadata request and no mounted credential.
Enforced by: `infra/terraform/modules/governance/quality-reconciler` and
`infra/terraform/environments/local/tests/wiring.tftest.hcl`.

**D10. A result is published only to an existing table in its own stage.** A
DEV manifest can name only DEV FQNs. An unregistered table or column keeps the
result pending; nothing is created implicitly. It is retried on every pass with
no attempt spent (#1862), until its manifest is 30 days old; after that only a
replay that names the run (`--run`) publishes it. Transient errors and
refusals back off and give up as `failed` after `MAX_ATTEMPTS` (10), until a
replay with `--retry-failed`.
Enforced by: `QualityCatalog` in `quality_publisher.py` and `ResultSync.wait`
in `packages/core/openlakeforge_core/quality_sync.py`.

**D11. A case is stable, and an execution adds one result.** A case is named
from the engine and the check id and lives under the table or column it checks,
so a second run adds a result to the same case. A replay or a restamped
manifest adds nothing
([how duplicates are found](../reference/health-signals.md#openmetadata-limits-and-routes)).
Enforced by: `has_result` in `quality_publisher.py`.

**D12. PASS publishes as `Success`, a blocking ERROR as `Failed`, an advisory
WARN as `Aborted`.** `Success` would hide a warning, and `Failed` opens an
incident nobody chose. Every result keeps the original outcome, engine severity
and pipeline outcome in its details. An operator who wants incidents for WARN
sets the WARN status to `Failed`. `not_run` and `unknown` are never published.
Enforced by: `om_status` in `packages/core/openlakeforge_core/quality_sync.py`.

**D13. Each governed stage publishes as its own least-privilege bot,
`olf-quality-writer-<stage>`, never as the ingestion bot.** Its token is in the
Secret `openmetadata-quality-writer-<stage>` in the platform namespace, mounted
only by that stage's reconciler CronJob and read by `olf infra openmetadata
quality-sync`. Every bot holds one role, `OlfQualityWriterRole`, granting only
what the publisher needs. A stage that loses governance has its bot and Secret
deleted ([bots and
grants](../architecture/identity/identity-service-permissions.md#the-quality-writer-bots)).
Enforced by: `tools/olf/olf/infra/openmetadata/_quality_writer.py` and
`tools/olf/olf/infra/e2e/_quality_writer.py`.

**D14. The Dagster connector stays deferred.** OpenMetadata's Dagster pipeline
service and its ingestion pipeline are registered but never triggered: the
connector queries the deprecated `PipelineRuns` GraphQL type while Dagster 1.x
exposes `Runs`. The definition stays for when the connector is corrected.
Enforced by: `_stage_services.py` (pipeline created paused, deployed without a
run).

**D15. The metadata crawl runs as an OLF-owned Job, not as an OpenMetadata
ingestion pipeline.** `deploy-metadata` runs the crawl of D3 as a Job beside
the stage's coordinator, plus an hourly CronJob per governed stage. No token is
in the Job spec or the stored service: the ingestion-bot JWT comes from a
`secretKeyRef` and the Polaris token is minted in the pod. The crawl sets
`overrideMetadata: true`, so dbt owns table and column descriptions ([what a
crawl
overwrites](../guides/operations/metadata-ownership.md#table-and-column-descriptions)).
A stage that drops governance has the Job and its credential revoked. The
profiler is the crawl's sibling, with the same pod spec and credentials, only
for Gold facts and dimensions of products that set `profiling.enabled`; its
failure is a warning that leaves statistics stale, never a failed deploy
([profiling policy](../reference/descriptors.md#profiling-policy)). Enforced
by: `_ingestion.py` and `_profiler.py` in `tools/olf/olf/infra/openmetadata/`,
and `tools/olf/tests/infra/test_openmetadata_ingestion.py`.

## Consequences

- Lineage resolves only when governance is enabled.
- `deploy-metadata` suspends OpenMetadata's `GlossaryTermApprovalWorkflow` when
  a term declares a status, because an active one refuses any other status
  change with 403 ([glossary](../reference/descriptors.md#glossary)).
- D5 still registers tables that OpenMetadata 2.1 would create from an edge,
  for models on no edge (`dim_date`) and for what D4 writes before the
  pipelines run.
- `OlfQualityWriterRole` cannot keep stages apart: OpenMetadata policies cannot
  match a table's FQN. The DEV/PROD boundary is the stage's ops-bucket key and
  its pass's database root (D10).
- Superset dashboards appear only after OpenMetadata's dashboard ingestion
  pipeline crawls Superset.
- AWS and Azure register one governed stage (#131) and deploy no quality
  reconciler; there `olf infra openmetadata quality-sync` is the only way to
  publish.

## Boundaries

| Not decided here | Where |
| --- | --- |
| The quality manifest's content and its ops-bucket location | ADR 0023 |
| How the crawl authenticates (its Polaris token) | ADR 0019 D12; ADR 0016 D1 for the profiler |
| The quality reconciler's network flows (F52, F53) | ADR 0017, `release/network-flows.yaml` |
| Publication health and the re-sync runbook | [health signals](../reference/health-signals.md#quality-publication-to-openmetadata), [service health](../guides/operations/service-health.md#quality-syncpublication) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| A proxy rewriting Floe and dbt OpenLineage events | Produced incomplete or wrong lineage and hid the upstream faults |
| Lineage edges built in Dagster and pushed over REST | Looks right without the engines reporting what they did |
| Native dbt `run_results.json` ingestion | Covers neither Floe nor WARN versus ERROR (open-metadata/OpenMetadata#29824) |
| WARN as `Success` or `Failed` | `Success` hides it; `Failed` opens an incident |
| Publishing quality results as the ingestion bot | No separate credential to revoke or author in the history (D13) |
| OpenMetadata's own Trino ingestion pipeline | The crawl's Polaris token could not come from a Secret at run time |
| A stage carried by an OpenMetadata Domain | A Domain holds the business domain (D4) |

## History

- Undated: New record. Merges the former 0006, 0009 and 0023 (D1, D6).
- 2026-09-23 (#131): D2: stage-qualified service roots.
- 2026-09-29 (#131): D3, D5: every governed stage is crawled and emits under
  its own namespace.
- 2026-10-01 (#257): D3, D5: registered tables survive the crawl; pipeline
  entities are not relied on.
- 2026-10-28 (#533): D6: Floe emits from one Kubernetes Job per domain.
- 2026-10-29 (#545): D4: domains are set on schemas; products attach Gold
  tables only.
- 2026-10-31: D5: tables are registered at activation again.
- 2026-11-17 (#797): D8 to D12 added.
- 2026-11-19 (#346): D10: a result that never finds its table ends `failed`
  after 10 attempts. D13: a quality writer bot per stage.
- 2026-11-23 (#983): D7 maps Trino's HTTP listener only.
- 2026-11-23: D15 added: the crawl Job.
- 2026-11-27 (#55): D4: ownership marker and patch-only writes.
- 2026-11-28: D15: dbt owns table and column descriptions.
- 2026-11-28 (#1465): D15: the optional profiler Job.
- 2026-12-16: D3: the crawl reads Polaris, except on AWS Glue.
- 2026-12-17: D7 adds the catalog's REST address (dbt-polars).
- 2026-12-18: D7 adds `duckdb://:memory:` (dbt-duckdb).
- 2026-12-18 (#1554): D5 stays on OpenMetadata 2.1.2: without registration a
  live run lost the unlineaged Gold tables and every Gold role tag and asset
  link.
- 2026-12-18 (#1554): `deploy-metadata` suspends the glossary term approval
  workflow.
- 2026-12-30 (#1504): D4: stale tags and metric lineage the deploy's bot wrote are
  removed.
