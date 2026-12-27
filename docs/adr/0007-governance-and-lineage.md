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
time, and never deletes.** Every stage is one catalog, `lakehouse_<stage>`,
listed as one database. The crawl reads Polaris's Iceberg REST API as the
read-only `openmetadata` principal, with no query engine and no data file read;
on AWS Glue it still goes through Trino, filtered to the stage's catalog. The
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
existing entity is changed only in the fields OLF owns, and nothing is deleted
([metadata ownership](../guides/operations/metadata-ownership.md)). Enforced by:
`MetadataReconciler` in
`packages/lakehouse-services/openlakeforge_services/metadata_reconciler.py`.

**D5. Each governed stage's lineage lands on its own tables, which are
registered at activation.** Each stage emits under its own `dagster_<stage>`
namespace, and datasets resolve by `<service>.<database>.<schema>.<table>`, so
a stage's edges stay on its own tables. OpenMetadata creates the tables an edge
names, but a model that reads no table is on no edge and D4 tags the tables at
activation. So `deploy-metadata` registers at activation each `<domain>_silver`
and `<product>_gold` schema and every table the stage's pipelines write: one per
Floe entity under Silver, one per dbt model under Gold. A table is only ever
created, never overwritten; the crawl adopts it by name. Edges are recorded
without a pipeline reference, and nothing may rely on pipeline entities.
Enforced by: `assert_openmetadata_stage_lineage` in
`tools/olf/olf/infra/e2e/_assertions.py` (each stage's Gold lineage exists and
never reaches another stage's database).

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
condition. Routes:
[health signals](../reference/health-signals.md#openmetadata-limits-and-routes).
Enforced by: `QualityPublisher` in
`packages/lakehouse-services/openlakeforge_services/quality_publisher.py`.

**D9. Publication runs after the pipeline run, never inside it.** It runs on
its own schedule and on demand (`olf infra openmetadata quality-sync`), keyed
by stage and Dagster run. A run's outcome never depends on OpenMetadata being
reachable; a failed publication is a retriable state shown beside the
pipeline's quality, not instead of it. Its states are objects under the stage's
`quality-sync/` in the ops bucket
([health signals](../reference/health-signals.md#quality-publication-to-openmetadata)),
not a new database. Slim has no reconciler: no OpenMetadata request is made and
no credential is mounted. Enforced by:
`infra/terraform/modules/governance/quality-reconciler` and the Slim case in
`infra/terraform/environments/local/tests/wiring.tftest.hcl`.

**D10. A result is published only to an existing table in its own stage.** The
table FQN is built from the stage the manifest was written for, so a DEV
manifest can name only DEV FQNs. An unregistered table or column keeps the
result pending and nothing is created implicitly. It is retried on every pass,
with no backoff and no attempt spent (#1862), and stays counted by the
publication lag signal until its manifest is older than the 30-day scan window.
A pass works runs that only wait after every other run. Transient errors and
refusals keep the backoff and give up as `failed` after `MAX_ATTEMPTS` (10),
until a replay with `--retry-failed`. Enforced by: `QualityCatalog` in
`quality_publisher.py`, and `MAX_ATTEMPTS` and `ResultSync.wait` in
`packages/core/openlakeforge_core/quality_sync.py`.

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
quality-sync`. Every bot holds one role, `OlfQualityWriterRole`, granting what
the publisher's routes need and nothing else
([grants](../architecture/identity/identity-service-permissions.md#the-quality-writer-bots)).
The bootstrap reconciles the bots on every deploy, keeps a token that still
works, and deletes a stage's bot and Secret when it loses governance. With
governance off for every stage, `olf infra deploy` deletes every stage's
quality-writer Secret and the ingestion-bot Secret and its copies, and the bots
only while OpenMetadata still answers; the next governed bootstrap rotates or
deletes a bot left without a Secret. Enforced by:
`tools/olf/olf/infra/openmetadata/_quality_writer.py` and the Full e2e in
`tools/olf/olf/infra/e2e/_quality_writer.py`.

**D14. The Dagster connector stays deferred.** OpenMetadata's Dagster pipeline
service and its ingestion pipeline are registered but never triggered: the
connector queries the deprecated `PipelineRuns` GraphQL type while Dagster 1.x
exposes `Runs`. The definition stays for when the connector is corrected.
Enforced by: `_stage_services.py` (pipeline created paused, deployed without a
run).

**D15. The metadata crawl runs as an OLF-owned Job, not as an OpenMetadata
ingestion pipeline.** `olf infra openmetadata deploy-metadata` runs the crawl of
D3 once per artifacts deploy as a Job beside the stage's coordinator, and applies
an hourly refresh as a CronJob per governed stage. No token is in the Job spec or
the service OpenMetadata stores: the ingestion-bot JWT comes from a
`secretKeyRef` and the Polaris token is minted in the pod. The crawl sets
`overrideMetadata: true`, so dbt owns table and column descriptions and a crawl
replaces an edit made in OpenMetadata; glossary tags, table constraints and
columns without a comment are left alone
([metadata ownership](../guides/operations/metadata-ownership.md#table-and-column-descriptions)).
OpenMetadata registers no ingestion pipeline for the lakehouse service, and the
Job and its credential are revoked from a stage that drops governance. The
profiler is the crawl's sibling, with the same pod spec and credentials, for the
products that set `profiling.enabled` (#1465): only their Gold facts and
dimensions, with the metrics their classification allows, and a failure is a
warning, never a failed deploy
([profiling policy](../reference/descriptors.md#profiling-policy)). Its
statistics are separate from the entity fields the reconciler owns (D4).
Enforced by: `run_trino_ingestion` in
`tools/olf/olf/infra/openmetadata/_ingestion.py`, `run_trino_profiling` in
`_profiler.py`, `tools/olf/tests/infra/test_openmetadata_ingestion.py` and
`test_openmetadata_profiler.py`.

## Consequences

- The Bronze→Silver→Gold graph resolves in OpenMetadata only when governance is
  enabled, and the Floe profile stays credential-free.
- Git is the record of a glossary term's status, so `deploy-metadata` suspends
  OpenMetadata's `GlossaryTermApprovalWorkflow` when a term declares one: on 2.x
  an active workflow refuses any other status change with 403. Suspended, it
  approves no term, including one a person creates there. A term still takes the
  status Git declares, `Approved` included.
- OpenMetadata 2.1 creates the tables an edge names, but D5 still registers
  them, for models on no edge (`dim_date`) and for what D4 writes before the
  pipelines run.
- OpenMetadata policies cannot match a table's FQN, so `OlfQualityWriterRole`
  does not keep stages apart. The DEV/PROD boundary is the stage's ops-bucket
  key and its pass's database root (D10).
- Superset dashboards appear in OpenMetadata only after its dashboard ingestion
  pipeline crawls the Superset API, the source of their runtime state.
- The AWS and Azure roots still register one governed stage until their
  adapters follow (#131), and deploy no quality reconciler, so there `olf infra
  openmetadata quality-sync` is the only way to publish.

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
| A normalising OpenLineage proxy rewriting Floe and dbt events | It ran and produced incomplete or wrongly attached lineage: the faults were upstream, and the proxy turned them into silent errors |
| Lineage edges built in Dagster and pushed over REST | Lineage that looks right without the engines reporting what they did |
| Native dbt `run_results.json` ingestion for quality results | A second copy of the manifest that covers neither Floe nor WARN versus ERROR, with a reported regression in 1.13.0 (open-metadata/OpenMetadata#29824) |
| WARN as `Success` or `Failed` | `Success` hides it; `Failed` opens an incident |
| Publishing quality results as the ingestion bot | A per-stage bot is a separate credential to revoke and a separate author in a result's history (D13) |
| OpenMetadata's own Trino ingestion pipeline (the Kubernetes pipeline client) | Its pods take only plain-string environment values, so the crawl's Polaris token could not come from a Secret at run time |
| A stage carried by an OpenMetadata Domain | A Domain holds the business domain (D4); stage is service identity (D2) |

## History

- Undated: New record. Merges the former 0006, 0009 and 0023 (D1, D6).
- 2026-09-23 (#131): D2: one OpenMetadata with stage-qualified service roots.
- 2026-09-29 (#131): D3, D5: every governed stage is crawled and emits under its
  own namespace.
- 2026-10-01 (#257): D3, D5: registered tables survive the crawl; lineage
  pipeline entities are not relied on.
- 2026-10-28 (#533): D6: Floe emits from one Kubernetes Job per domain.
- 2026-10-29 (#545): D4: domains are set on schemas, not tables; products attach
  their Gold tables only.
- 2026-10-31: D5: tables are registered at activation again.
- 2026-11-17 (#797): D8 to D12 added: quality results are published after the
  run.
- 2026-11-19 (#346): D10: a result that never finds its table ends `failed`
  after 10 attempts. D13: a quality writer bot per stage publishes them.
- 2026-11-23 (#983): D7 maps Trino's HTTP listener only.
- 2026-11-23: D15 added: the OLF-owned crawl Job.
- 2026-11-27 (#55): D4: the ownership marker and patch-only writes.
- 2026-11-28: D15: dbt owns table and column descriptions.
- 2026-11-28 (#1465): D15: the optional profiler Job is added.
- 2026-12-16: D3: the crawl reads Polaris instead of Trino, except on AWS Glue.
- 2026-12-17: D7 also maps the catalog's REST address, dbt-polars's namespace.
- 2026-12-18: D7 also maps `duckdb://:memory:`, dbt-duckdb's namespace.
- 2026-12-18 (#1554): D5 stays on OpenMetadata 2.1.2: a live run without table
  registration lost the Gold tables on no lineage edge, and every Gold role tag
  and asset link, until a later deploy.
- 2026-12-18 (#1554): `deploy-metadata` suspends the glossary term approval
  workflow, which on 2.1.2 refused the `Draft` status Git declares.
