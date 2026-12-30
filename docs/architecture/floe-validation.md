# Floe Validation and Silver Materialization

[Floe](https://github.com/OpenLakeForge/floe) is OpenLakeForge's default
Bronze-to-Silver engine. dlt lands source data in Bronze; Floe reads that data
against domain-owned contracts, separates rejected rows, and writes accepted
rows as Silver Iceberg tables through the configured catalog. dbt-trino then
uses those Silver tables to build Gold marts.

| Layer | Owner | Responsibility |
| --- | --- | --- |
| Bronze | dlt | Land source data without applying the Silver contract. |
| Silver | Floe | Validate, quarantine rejected rows, and materialize Iceberg. |
| Gold | dbt-trino | Apply business transformations to Silver through Trino. |

## The Floe project

All Silver contracts form one Floe project under `lakehouse_code/silver/`.
It describes the technical boundary between Bronze inputs and Silver outputs;
it is not a dbt model or a Dagster job. The Floe and dagster-floe versions are
pinned in [`release/component-catalog.yaml`](../../release/component-catalog.yaml).

| File | What it declares |
| --- | --- |
| [`floe.yml`](../../lakehouse_code/silver/floe.yml) | The project: report location and the includes below. |
| [`sources.yml`](../../lakehouse_code/silver/sources.yml) | One named source per Bronze source: CSV options, cast mode, and the `<source>/{{resource}}` path dlt lands it under. |
| `<domain>/domain.yml` | The domain, and the defaults every entity inherits: the Iceberg sink in the `<domain>_silver` namespace, the CSV quarantine sink, the `reject` policy, and column normalization. Its `entities: "contracts/*.yml"` glob names the domain's entity files. |
| `<domain>/contracts/<entity>.yml` | One entity per file: its `source: { ref, resource }`, primary key, and columns. |

Start with the domains the seed products use:
[sales](../../lakehouse_code/silver/sales/domain.yml) and
[supply chain](../../lakehouse_code/silver/supply_chain/domain.yml).
An entity such as
[`orders.yml`](../../lakehouse_code/silver/sales/contracts/orders.yml)
names only what is specific to it; its `severity: reject` policy, inherited
from `domain.yml`, sends invalid rows to the quarantine path instead of mixing
them into Silver. `olf domain new` and `olf product new` write these files and
declare a Bronze source in `sources.yml` the first time an entity reads it.

Storages and the catalog are not in the project. They are stage bindings:
when the code location loads, `openlakeforge_runtime/floe_profile.py` renders a Floe
EnvironmentProfile from the provider-contract values the stage activation
puts on the pod — buckets, the object-store endpoint, the Polaris REST
catalog and its credential Secret keys, and the OpenLineage endpoint. One
project-code image therefore serves every stage, and nothing stage-bound is
baked into it.

## From contract to Dagster asset

dagster-floe builds the manifest in memory from the project and the rendered
profile (`manifest_from_config`); no manifest is generated, published or
versioned. [The Dagster integration](../../packages/runtime/openlakeforge_runtime/product_dagster.py) loads one
subsettable asset per domain and points each Silver table at the Bronze
resource its entity reads, `<source.ref>/<source.resource>`, through
dagster-floe's `source_key_fn`; left alone, dagster-floe would key every entity
of a named source to one shared `sources/<project>/<source>` asset, and Silver
would not wait for the Bronze resource it reads. Each entity's quarantined rows
are the asset `<domain>/rejected/<table>`. The manifest is named
(`openlakeforge`), so each domain's op keeps its name across contract edits.

| Concern | How it works |
| --- | --- |
| Execution | The profile's runner is `kubernetes_job` with `job_scope: domain`. A run that materializes a domain's asset launches one Kubernetes Job for that domain in the stage namespace, on the run pod's own project-code image and the `dagster` service account. The Job runs plain `floe run`; dagster-floe passes it the run pod's rendered profile as text (`-p env:FLOE_PROFILE_CONTENT`) from a Secret `<job>-profile` that the Job owns, and deletes the Job if the Dagster run is terminated or times out. |
| Selection | A run that needs a whole domain passes `--domain <domain>`; one that needs only some of its tables passes just those (`--entities sales.orders,sales.accounts`). |
| Concurrency | The profile's `parallel` orchestration runs up to four of a Job's entities at once (`max_concurrent_entities: 4`). The product job around it runs its Bronze, Silver and Gold steps one after another in the run pod's own process, on Dagster's in-process executor. Floe never runs two entities that write the same table together, and runs merge entities one at a time, so at most one DuckDB merge shares the Job's memory. |
| Credentials | Each Job receives only Secret references (`secretKeyRef`): on a REST catalog the Polaris Floe client id and secret, the storage access keys where the stage uses static keys, and, when governance is on, the OpenMetadata ingestion-bot JWT as `OPENLINEAGE_API_KEY`. No credential value enters the profile, the manifest or the Job spec. |
| Isolation | A domain's Job has its own pod and memory; it does not share the Dagster run pod's memory or its mounted credentials. A run creates one pod per domain it touches. Each Job requests 500m CPU and 1 GiB and is limited to 6 GiB of memory: Floe caps DuckDB (merges, compaction) at 4 GB and needs about 2 GiB above it. The Job and its pod carry the `dagster/run-id` label of the run that started them. |
| Run reports | Floe writes them to `floe/reports/<domain>/run_<id>/` under the stage's artifact prefix (`<id>` is `<Dagster run id>_<16 hex>`, which dagster-floe sets per entity step), and dagster-floe reads them back with `boto3` to attach each entity's row, accepted and rejected counts and asset-check detail. |

## Quality outcomes and Silver to Gold

OpenLakeForge adds no validation engine. The twelve Dagster asset checks of each Silver table
(`FLOE_CHECK_IDS` in `floe_quality.py`: one per validation rule, plus `floe_row_predicates`, `floe_schema_mismatch`,
`floe_file_status` and `floe_min_rows`) come from
dagster-floe, and the contract's `policy.severity` decides what a violation does. None of the checks is
`blocking` in Dagster, so a failed check never stops Gold by itself.

| Contract policy | Silver | Check result | Gold | Quality signal |
| --- | --- | --- | --- | --- |
| `warn` | Rows are accepted | `WARN`, failed | Runs | `warning` |
| `reject` | Invalid rows go to the quarantine sink, the rest are accepted | `ERROR`, failed | Runs | `warning` |
| `abort` | The Floe run ends `aborted` and the Silver step fails | `ERROR`, failed | Skipped, the run fails | `critical` |

Rejected rows are therefore not a failed run: Gold is built from the accepted rows. A team that wants a
violation to stop Gold sets `severity: abort` on that entity or domain; the decision lives in the contract, not in
shared platform code. `floe_quality` records the same three outcomes (`quarantined`, `continued`, `blocked`), and
`tools/olf/tests/runtime/test_quality_propagation.py` runs Silver then Gold to keep the table true.

### Rejection-rate threshold

`policy.max_rejection_rate` (Floe 0.10.2) turns a `reject` policy into "reject, but abort above this share". It is
a fraction from 0 to 1 and is set in the contract, on the domain's `defaults.policy` or on one entity:

```yaml
policy: { severity: "reject", max_rejection_rate: 0.05 }
```

| Rejected share of the entity's rows | Silver | Entity status | Gold |
| --- | --- | --- | --- |
| At or below the limit | Invalid rows are quarantined, the rest are accepted | `rejected`, as for any `reject` | Runs |
| Above the limit | Accepted rows are still written, the rejected rows are still quarantined | `aborted`, exit code 2 | Skipped, the run fails |

- The key is valid only with `severity: reject`. Floe refuses it with `warn` or `abort`, and `olf check contracts`
  does not read policy keys, so that error appears when Floe loads the contract, not before.
- The limit travels in the manifest, so a Dagster run enforces it with no code of its own. The threshold stays in the
  contract: shared platform code holds no limit and no product list.
- Past the limit the Silver step fails, which is what stops Gold. Nothing is rolled back: the Silver table holds the
  accepted rows of that run.
- dagster-floe shows `floe/max_rejection_rate`, `floe/rejection_rate` and `floe/max_rejection_rate_exceeded`
  in the metadata of the accepted asset, of the failed step and of the `floe_file_status` check.
  `floe_quality` records the same three as metrics on every check of the entity, `max_rejection_rate_exceeded` as 1
  or 0, and ends such a run `blocked` although the policy word is still `reject`.

## Supported catalogs

The local and Azure providers write Silver through Polaris, a REST catalog. An
AWS stage writes through AWS Glue: its catalog definition names the database
`<stage prefix>{domain}`, which Floe completes with each domain's Silver
namespace, so `sales` lands in `lakehouse_dev_sales_silver`, the database
`olf infra catalog sync-namespaces` creates. Floe never creates a Glue database
itself, and the Job authenticates with the pod's own AWS identity. Glue
supports `overwrite` and `append`; merge write modes need a REST catalog. The
AWS writer path is still a rollout gate in the
[technical-debt register](../technical-debt.md).

## Capability comparison at the Bronze-to-Silver boundary

The following compares the capabilities needed at this particular boundary. It
does not rate the projects generally: dbt tests, Soda, and dlt can all be useful
alongside Floe or in a differently shaped pipeline.

| Capability | Floe here | dbt tests | Soda | Raw dlt assembly |
| --- | --- | --- | --- | --- |
| Technical contract | One entity file declares source, schema and keys; its domain supplies the accepted sink, rejected sink, and policy. | Generic and singular tests assert properties of queryable relations; a Silver model and its input relation must also be defined. | Checks declare or calculate data-quality conditions against a datasource; source-to-Silver mapping remains separate. | dlt schemas and schema contracts can govern loading, but the domain contract and Bronze-to-Silver mapping must be assembled. |
| Invalid rows | The declared reject policy writes rejected rows to a per-entity quarantine path while accepted rows continue to their declared sink. | Tests return failures; `store_failures` can persist failed test rows, but routing a Bronze reject lane is separate work. | Checks can identify failing rows and report a failed check; persisting and routing a quarantine dataset is separate work. | A schema contract can reject or discard incompatible data; a retained reject dataset, its format, and its handling must be implemented. |
| Silver materialization | The same contract sends accepted rows to a declared Iceberg table through the catalog. | A dbt model can materialize a relation in its target platform, but it must be supplied with a Bronze query path and separate reject handling. | Soda evaluates data; it does not materialize the Silver table. | dlt can load into a chosen destination; the Iceberg write, catalog use, and transformation policy are choices of the assembly. |
| Orchestration | dagster-floe turns each domain into a subsettable Dagster asset and runs the selected entities in one Kubernetes Job per domain. | The scheduler and dbt adapter must provide the execution environment. | The scheduler and Soda integration must provide the execution environment. | The pipeline and its scheduler must provide the image, isolation, retries, and run settings. |
| Run result | Floe's run events and report give Dagster the entity's status, row counts and rejections. | Test results and artifacts are provided by dbt; orchestration result handling is separate. | Check results are provided by Soda; orchestration result handling is separate. | The assembly defines its own status, reports, and orchestration contract. |

In this stack, dlt remains the Bronze loader and dbt tests remain available for
assertions on modeled relations, especially after Silver. Soda can provide
additional checks or monitoring where it fits. Choosing any of these as the
Silver engine would mean explicitly providing the other rows in the table; this
page makes no performance or general-superiority claim.

## Iceberg table maintenance

Silver and Gold tables accumulate snapshots, and failed or replaced writes leave
unreferenced files behind. The `iceberg_maintenance` Dagster job
([runtime code](../../packages/runtime/openlakeforge_runtime/product_dagster.py))
expires old snapshots, deletes their files and removes orphan files, for every
table in each `<domain>_silver` and `<product>_gold` schema.

The Deployment Profile chooses what does the work, with
[`spec.maintenance.engine`](../reference/deployment-profile.md#specmaintenanceengine):

- `bergman` runs [Bergman](https://github.com/hupe1980/bergman), a command-line
  program of the project-code image, in the job's own pod. It writes with the
  identity and storage key Floe and dbt use there, needs no query engine, and
  leaves nothing running.
- `trino` sends Trino's `optimize`, `expire_snapshots` and
  `remove_orphan_files` to the Trino the stack already runs, as the stage's dbt
  identity (the `OPENLAKEFORGE_DBT_TRINO_*` and `OPENLAKEFORGE_QUERY_TRINO_*`
  variables the dbt profile reads), which owns its stage's catalog.

The job exists on every stage. Its `iceberg_maintenance_weekly` schedule
exists only on `prod` and is `STOPPED`, like the product schedules above. It is
set for Sundays at 04:00 UTC;
[`maintenance.yml`](../reference/descriptors.md#maintenanceyml) changes the time
and keeps the name. Start the job from the Dagster UI, or enable the schedule.

Set the last four keys below for each layer, for every run, in the same file.
Run config wins over it for that run, on every layer it maintains.

| Run config key (`ops.maintain_iceberg.config`) | Default | Meaning |
| --- | --- | --- |
| `dry_run` | `false` | Change nothing; report what would be expired or removed. |
| `layers` | `[silver, gold]` | The layers to maintain. |
| `older_than_days` | `7` | A snapshot expires only when older than this and outside `retain_last`. Expiring it ends time travel to it ([what stays readable](#time-travel-after-maintenance)). |
| `retain_last` | `10` | Newest snapshots always kept. Branch and tag heads are kept too. |
| `orphan_delay_days` | `7` | Unreferenced files younger than this are kept, because an in-flight Floe Job or dbt run may have written them. Keep it longer than your longest one. |
| `compact` | `false` | Rewrite small files first. See [Compaction](#compaction). |

`olf check contracts` refuses a value below 7 days or 10 snapshots, and run config with one
fails the run before it touches a table.
Floe's retry guard reads the snapshots that recent, and Trino refuses less than 7 days
(`iceberg.expire-snapshots.min-retention` and
`iceberg.remove-orphan-files.min-retention`; the Trino chart sets neither).

The run reports its `engine`, the `settings` each layer got and, in `results`, one
entry per table:

- `expired_snapshots`: on a dry run, an upper bound, since a branch or tag can
  keep some. It counts one for a manifest merge, whose own snapshot can push an
  old one out of `retain_last`. Compaction can push out more, which the dry run
  does not count. Trino reports nothing on a real run.
- `orphan_files`, `orphan_bytes`: every file deleted, those the expiry freed
  included. The bytes leave out the snapshots' manifest lists. A dry run counts
  only the files nothing references yet, without their size. Trino never
  reports them.
- `manifests_before`, `manifests_after`: Bergman [merged the table's
  manifests](#manifests). A dry run gives only the first.
- `notes`: why Bergman left something undone. It deletes nothing of a table
  with `gc.enabled=false`. A commit that lost to a concurrent write is also
  noted; the next run retries.
- `error`: the table failed. The others are still maintained, then the run
  fails. Rerunning is safe. Trino, unlike Bergman, fails on a table with
  `gc.enabled=false`.

### Compaction

The default Silver and Gold tables are replaced whole on each run, so they need
no compaction. Set `compact` for incremental models and appended Silver tables,
which add files on every run. The replaced files stay until their snapshot
expires.

Trino's `optimize` rewrites the files below 100 MB and reports nothing about it.
Bergman rewrites a partition when at least 5 files and 30 % of its files are
small, or when 10 % of its rows are deleted, however recently it was written. A
table it had something to rewrite in has a `compaction` result, explained by
`detail`:

- `due`: a dry run would have rewritten it.
- `succeeded`: with `data_files_read` and `data_files_written`.
- `conflicted`: a Floe or dbt write committed first; the next run retries.
- `refused`: Bergman cannot rewrite this table safely and left it as it was. For
  example, it writes only Parquet, and would misread files with nested columns
  imported through PyIceberg's `add_files`.

A load and a compaction of the same table can overlap. When the compaction
commits first, Floe repeats its merge on the new files. A Trino `MERGE` fails with
`Cannot commit, missing data files` and changes nothing, so the product run fails;
run it again. Prefer a time when few products run.

A compaction killed midway can leave unfinished multipart uploads. olf removes them
after 7 days on `local`, `onprem` with SeaweedFS, `scaleway`, `ovhcloud` and `aws`; on
[your own S3 store](../reference/deployment-profile.md#your-own-s3-store-onprem) you
set that rule yourself.

### Manifests

A manifest lists data files, and every read and commit goes through all those of
the current snapshot. When a table has at least 10 small ones, Bergman merges
them, on every run and whatever `compact` says. This matters for Gold on Polars:
until PyIceberg releases
[its fix](https://github.com/apache/iceberg-python/issues/4165), each build leaves
one manifest that lists only deleted files, and expiring snapshots cannot remove
it. The merge changes no data file and adds one snapshot. A build in progress
retries its commit on the merged table.

The `trino` engine does not merge manifests, so there they keep adding up for
Gold on Polars.

### How it is tested

The full e2e suite (`olf infra e2e run --suite full`) launches the job
three times through Dagster: `dry_run: true`, then `false`, then `false` again
with `compact: true` when the engine is Bergman, with the project's retention. It
checks that the run used the profile's engine, that every Silver and Gold table has a result and
no `error`, that a dry run removes no snapshot, that a real run removes only
those it reports, and that no run changes a row count. A freshly deployed stack
has no snapshot older than 7 days, so there the real run proves that the job
runs with the stage's credentials and leaves the tables intact, not that
anything is deleted. The rerun must leave every table as the first real run
left it, apart from those it reports as compacted.

Without a cluster,
[`test_iceberg_maintenance_bergman.py`](../../tools/olf/tests/runtime/test_iceberg_maintenance_bergman.py)
runs the Bergman the image pins over simulated weeks of local tables, and shows what the live run cannot: storage
stops growing, the manifests of a table replaced as dbt-polars does stay under 16, an interrupted write is removed
only after 7 days, a slow write still commits, and a table written a moment ago is compacted. The `trino`
engine has no such test.

### Time travel after maintenance

At the default settings, maintenance leaves these snapshots of a Silver or Gold
table readable:

- every snapshot committed less than 7 days ago;
- the 10 newest snapshots;
- every branch or tag head.

The limits:

- It covers snapshots, not moments. The table as it stood 3 days ago can be a
  snapshot committed 8 days ago, which has expired unless one of the other two
  rules holds it.
- One build can add several snapshots, so 10 snapshots can be fewer than 10
  builds. On DuckDB only the last snapshot of a build holds its whole result.
  A manifest merge adds one too, and compaction one for each group of files it
  rewrites, with the same rows.
- A larger `older_than_days` or `retain_last` keeps more, for the layer that sets
  it. Lowering one again shortens the guarantee: the next run expires what the
  new value no longer covers. Values below the defaults are refused.
- Dropping a table ends all of it.

A rebuild does not drop the table, so earlier builds stay in its history:

| Writer | How it replaces the table | Snapshots per rebuild |
| --- | --- | --- |
| Silver (Floe, `overwrite`) | One commit to the same table | One |
| Gold on Trino | `CREATE OR REPLACE TABLE`, from `+on_table_exists: replace` | One |
| Gold on Spark | dbt-spark's `create or replace table` | One |
| Gold on Polars | One commit to the same table | One |
| Gold on DuckDB | One commit to the same table | Several: one that empties it, then one for each chunk written |

A Gold project that sets `on_table_exists` to `rename` or `drop` on Trino makes
a new table on every build, and loses the history.

### Run maintenance by hand

`olf infra maintenance run` launches the job through Dagster, waits for the
run and prints one row per table. It works whether or not the schedule
is enabled; `--stage` defaults to `dev`, and `--layer silver` or `--layer gold`
limits it to one layer. The job uses the settings for each layer in the
[`maintenance.yml`](../reference/descriptors.md#maintenanceyml) of the deployed
revision.

```bash
olf infra maintenance run --dry-run --stage prod
olf infra maintenance run --stage prod
olf infra maintenance run --layer gold --dry-run --stage prod --json
```

`--dry-run` deletes nothing. It counts only the files nothing references yet, not
those that expiring snapshots would free, so the real run can delete more.
`--json` prints the report on stdout and the
launch progress on stderr. The command exits non-zero when the Dagster run
fails, which includes any table that failed. Its JSON report has the
top-level keys `stage`, `job`, `run_id`, `dry_run` and `tables`; each
table has `layer`, `table`, `snapshots_expired`, `orphan_files`, `orphan_bytes`
and `error`. A figure the job does not record is `null`.

## Maintenance and contingency

Floe and OpenLakeForge are separate projects with independent releases. Floe
owns its project format and runtime behavior. OpenLakeForge owns the domain
contracts, the profile rendering, the Dagster integration, and validation of a
Floe upgrade in this platform. OpenLakeForge pins released `floe-python` and
`dagster-floe` versions in the project-code image
([`pyproject.toml`](../../images/project-code/pyproject.toml)) and does not
patch either at run time.

The [technical-debt register](../technical-debt.md) records the known limitations
of the current versions.

The operational dependency contingency is intentionally not defined by this
page. [Issue #51](https://github.com/OpenLakeForge/openlakeforge/issues/51), the
operations handbook, tracks the Floe pin, potential fork strategy, contingency
owners and triggers, and an exit path. Until that handbook is published, this
documentation describes the current dependency boundary rather than promising a
support or replacement procedure.
