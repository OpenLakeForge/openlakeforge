# Shared Libraries

`openlakeforge_runtime/` is reserved for reusable OpenLakeForge platform glue. It must not contain domain business logic.

Appropriate examples include:

- config loading
- shared dbt packages, macros, and environment profile templates
- the Floe environment profile rendered for the pod's stage
- storage path conventions
- Dagster resource helpers
- OpenLineage naming conventions
- logging and observability helpers
- Bronze loading: `bronze_dlt` runs a dlt source as `source.yaml` declares,
  and `bronze_incremental` holds the read patterns incremental connectors share

Business logic stays under `lakehouse_code/` (bronze/silver/gold/dashboards/
pipelines); `openlakeforge_runtime/` contains reusable platform glue shared across that code.

The provider-neutral descriptor and inventory model is deliberately not in
`openlakeforge_runtime/`: it is the `openlakeforge_core` package under `packages/core/`
so `olf` and project-code install the identical implementation.

The dbt profile templates live under `openlakeforge_runtime/dbt/profiles/`, one file per Gold
engine. `openlakeforge_runtime.dbt.render_profiles` renders `trino.yml` into
`generated/dbt-profiles/`, and each other template into a folder of its name
(`polars/`, `duckdb/`, `spark/`) at image build. A run pod reads the one
`OPENLAKEFORGE_COMPUTE_ENGINE` names (see [Gold on Polars](#gold-on-polars),
[Gold on DuckDB](#gold-on-duckdb) and [Gold on Spark](#gold-on-spark)). Every stage value in them is an
`env_var()` reference, never a default. `olf check project-code` renders the
checked project's own profile into its cache and points the code location at
it with `OPENLAKEFORGE_DBT_PROFILES_DIR`. The Gold dbt project holds a folder
of models per product. `openlakeforge_dbt`'s `generate_schema_name` names each
model's schema after its folder (ADR 0004); dbt takes that macro only from the
root project, so the project's `macros/generate_schema_name.sql` delegates to
it.

The Gold project's `packages.yml` reaches the shared `openlakeforge_dbt` package
as `{{ env_var('OPENLAKEFORGE_DBT_PACKAGES_DIR') }}/openlakeforge_dbt`. A
path relative to the project would resolve only where `openlakeforge_runtime/` sits beside
`lakehouse_code/`, which a customer repository does not have. The installed
runtime sets the variable to its own `dbt/` directory (`render_profiles.dbt_environment()`,
applied when `product_dagster` is imported); `olf check dbt`,
`olf check project-code` and `olf infra dbt parse` set it the same way.

## Gold on Polars

`spec.compute.engine: polars` in the Deployment Profile
makes project activation set `OPENLAKEFORGE_COMPUTE_ENGINE=polars` on the code
servers and run pods. Each product's `dbt build` then runs its Gold models with
Polars in a Kubernetes Job of its own and commits the tables to Polaris, instead
of sending SQL to Trino.
The project-code image installs `dbt-polars` 0.7.0.
The field and its limits are in the
[Deployment Profile reference](../../../docs/reference/deployment-profile.md#specqueryengine-and-speccomputeengine).

dbt-polars refuses `file_format` on an Iceberg catalog. If `dbt_project.yml` sets
`+file_format` to a value for Polars, replace that line with
`+file_format: "{{ none if target.type == 'polars' else 'iceberg' if target.type == 'spark' else 'parquet' }}"`,
as the reference project and new scaffolds do.

| Topic | Behaviour |
| --- | --- |
| Catalog | Polaris: vended storage credentials where the store has STS, the stage's own key where it has none. AWS Glue is refused |
| Project | The same Gold project as on Trino; `on_table_exists` and `view_security` are ignored, with one warning for each model |
| Memory | Models compute in the dbt step's Job, one at a time; the `dbt` part of the product's job in `lakehouse_code/jobs.yml` sizes it |
| Money | An amount that is exactly half a cent can round to the other cent, because Trino and Polars round floating-point values to `decimal` differently |
| Incremental models | Not supported: build them on Trino |
| Maintenance | In the run pod through PyIceberg, with no query engine |
| Still on Trino | Queries, unless `spec.query.engine` is `duckdb`, and the OpenMetadata profiler |

## Gold on DuckDB

With `OPENLAKEFORGE_COMPUTE_ENGINE=duckdb`, each product's
`dbt build` runs its Gold models in DuckDB, in the dbt step's own Kubernetes Job
as on Polars, reading Silver through DuckDB's
Iceberg catalog attached to Polaris. DuckDB does not write the table: its
Iceberg writer has no `CREATE OR REPLACE`, so it cannot rebuild a table in one
commit. `openlakeforge_dbt`'s `table` materialization hands the model's SQL to
the `openlakeforge_runtime.dbt.duckdb_iceberg` dbt-duckdb plugin instead. The
plugin streams the result and commits it with PyIceberg: the schema change, the
column docs, the table comment and the rows go into one Iceberg transaction.

| Topic | Behaviour |
| --- | --- |
| Catalog | Polaris: vended storage credentials where the store has STS, the stage's own key where it has none. AWS Glue is refused |
| Project | The Gold project needs `macros/materialization_table_duckdb.sql`, which `olf product new` writes: dbt takes a built-in materialization only from the root project. Other engines never call it |
| Failure | A failed first build leaves no table, and a failed rebuild keeps the previous snapshot. A rebuild that fails while writing can leave unreferenced data files, which Iceberg's orphan-file cleanup removes |
| Memory | DuckDB's memory limit is the Job's limit (`lakehouse_code/jobs.yml`) less 1 GiB, never under half of it, and it spills the rest to `/tmp/duckdb` on the pod's disk. Its cache of remote files is off, because a large read would fill that limit. The result is written in chunks of about 128 MiB, so a model larger than memory still builds |
| Lineage | dbt-ol names the datasets as on Trino, under the `duckdb://:memory:` namespace |
| Incremental models | Not supported: build them on Trino |
| Maintenance | In the run pod through PyIceberg, with no query engine |
| Still on Trino | Queries, unless `spec.query.engine` is `duckdb`, and the OpenMetadata profiler |

## Gold on Spark

`spec.compute.engine: spark` sets `OPENLAKEFORGE_COMPUTE_ENGINE=spark`
the same way, and `dbt build` runs dbt-spark in `session` mode: Spark runs
inside the dbt process, on the CPUs of the product's dbt Job, with no cluster and no Thrift
Server. Its `stage` catalog is the stage's Polaris catalog, reached with the
run's own Polaris token and the storage credentials Polaris vends.

The image installs Spark only when built with `COMPUTE_ENGINES=spark`, which
olf passes for a profile that picks this engine. Without it, a code server
refuses to load. The Spark packages are locked in
`images/project-code/spark/requirements.lock`, compiled against the platform
lock so they move no pin, and the Iceberg jars are pinned by SHA-256 in
`images/project-code/spark/jars.txt`.

A Gold project scaffolded before Spark sets the database to the catalog name in
`dbt_project.yml` (`+database`) and in each `models/_sources/*.yml`. dbt-spark refuses a
database (`Cannot set database in spark!`), so before switching, make each of
those `database` values
`"{{ env_var('OPENLAKEFORGE_CATALOG_NAME') if target.type != 'spark' else '' }}"`
and add
`+file_format: "{{ none if target.type == 'polars' else 'iceberg' if target.type == 'spark' else 'parquet' }}"`
under `models:` in `dbt_project.yml`, as the reference project and new
scaffolds do. Other engines build the same as before.

| Topic | Behaviour |
| --- | --- |
| Catalog | Polaris: vended storage credentials where the store has STS, the stage's own key where it has none. AWS Glue is refused |
| Project | The same Gold project as on Trino. dbt-spark names relations `schema.table`, so the project sets no `database` on Spark, and `file_format: iceberg` makes each build an Iceberg `CREATE OR REPLACE TABLE` |
| Memory | Models compute in the dbt step's Job, sized by the `dbt` part of the product's job in `lakehouse_code/jobs.yml`; `render_profiles.spark_driver_memory()` gives Spark's heap 60% of its memory limit, since a larger heap gets the pod OOM-killed |
| Results | The same rows, types and column checksums as Trino in the evaluation, at up to 41 million Silver rows |
| Lineage | None for Gold: `dbt-ol` (openlineage-dbt 1.56.0) refuses dbt-spark's `session` connection and would fail the build, so `render_profiles.dbt_executable()` runs plain `dbt` |
| Incremental models | Not supported: build them on Trino |
| Maintenance | In the run pod through PyIceberg, with no query engine |
| Still on Trino | Queries, unless `spec.query.engine` is `duckdb`, and the OpenMetadata profiler |
