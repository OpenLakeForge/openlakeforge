---
name: exploring-openlakeforge
description: >-
  Explore an existing OpenLakeForge lakehouse through the olf CLI as its signed-in
  user. Use for discovering Trino tables and SQL data, OpenMetadata domains
  and data products, Dagster jobs and runs, archived logs, or investigating
  object-storage files. Read and investigate; do not deploy or mutate data.
license: Apache-2.0
---

# Exploring OpenLakeForge

Use `olf` from a lakehouse project with `openlakeforge.yaml`. If elsewhere,
pass `--profile-file /path/to/openlakeforge.yaml` to each platform command.
To operate inside an OpenLakeForge source checkout, prefix commands with
`uv run --project tools/olf --locked` from the repository root.

## Agent rules

- Run one `olf` invocation at a time. Do not use infrastructure credentials,
  Kubernetes access, service tokens, or admin commands to bypass a refusal.
- Use the person's session, never a workload identity. Check `olf whoami`.
  If sign-in is required, ask the person to complete `olf login`; it uses a
  browser. If GitHub identity is not enabled, personal SQL queries are
  unavailable; report that limitation rather than switching identities.
- **Read-only:** run only `SHOW`, `DESCRIBE`, `EXPLAIN`, or `SELECT` SQL.
  Do not launch runs, edit reports, change schemas or write data without a
  separate explicit request. Respect permission errors.
- Pick the requested stage (`dev`, `uat`, `prod`) explicitly. Domain and
  product lists are deployment-wide; glossary, metrics, product context, SQL,
  jobs, runs and logs are stage-scoped. A `viewer` reads governed context on
  `dev` only; ask for a higher role rather than another route.
- Prefer structured output. `--json` returns JSON for platform API reads;
  `olf query --format json` returns **JSON Lines**, one object per result row.

## Discover governance and data

```bash
olf whoami
olf domain list --json
olf product list --json
olf query "SHOW SCHEMAS" --stage dev --format json
olf query "SHOW TABLES FROM <schema>" --stage dev --format json
olf query "DESCRIBE <schema>.<table>" --stage dev --format json
```

Replace `<schema>` and `<table>` with names actually discovered. Trino uses
the stage's catalog automatically; refer to tables as `schema.table`.
On a DuckDB deployment there is no `SHOW` or `DESCRIBE` and tables are
`lake.schema.table`; find them through `olf product context` below.
Use domain/product associations to narrow the search, then read the governed
context below before writing a query.

## Read the governed context before writing SQL

```bash
olf glossary search "net sales" --stage dev --json
olf glossary show sales.NetRevenue --stage dev --json
olf metric list --product PRODUCT --stage dev --json
olf metric show METRIC --stage dev --json
olf product context PRODUCT --stage dev --json
```

These answer what a business term or metric means and which tables and
columns implement it, from the project revision the stage runs. They never
return row data.

- Start from `olf metric show` for a metric question. Use its `expression`
  as the definition, **including its filter** (for example fulfilled orders
  only), and its `ai_context` as guidance. When the metric reads one dataset,
  `source_table` is that table in the stage; if it is `null`, take the tables
  from `references` and `olf product context`. Do not substitute your own
  formula.
- Use `olf product context` to find the product's fact and dimension tables
  and the column `description`s. Join **only** along `join_paths`: each is a
  declared many-to-one relationship proved by a dbt test. Do not infer joins
  from column names or lineage.
- Prefer facts and dimensions over marts for ad-hoc questions; marts answer
  the questions they were built for.
- Every answer has `declared`, `published` and `observed` sections, each
  with a `state`. `declared` is Git. On `glossary show`, `metric show` and
  `product context`, `published` is what OpenMetadata holds for that one
  item when its state is `ok`; a list always says `unknown`. For a metric,
  `matches Git: no` (`in_sync: false` in JSON) means the published definition is older than Git: use the
  declared one and say so. `not_published`, `permission_denied`,
  `openmetadata_unavailable` and `capability_unavailable` mean there is no
  published value: report the state and its reason, never fill it in. The one
  exception is a product's `published.tables`, which can list the crawled
  tables with their constraints and column descriptions while the data
  product itself is `not_published`: use what is listed and report the state.
  `observed` is only filled on `olf product context`, in two parts, `profiles`
  and `sla`. Its own state is a roll-up that is `ok` when either part could be
  read, so check each part's own state, never the roll-up alone: a product's
  `observed` can be `ok` while its profiles are `permission_denied`. `profile statistics`
  give each profiled table's row count and, per column, the null rate and
  distinct count (and min, max and mean where the product's classification
  allows), so use them to choose filters and to judge a join key, and say
  when they were taken. A profile marked `STALE` (`stale: true` in JSON) is
  old: report it as old and do not present its numbers as current. A column
  with no row, or a part that is not `ok` (`permission_denied`,
  `capability_unavailable`, `unknown`, ...), has no numbers: report its state
  and reason, never estimate. `observed SLA` says whether the product met the
  freshness and quality it promises (`compliant`, `breached` with its cause,
  `unknown`, `not_applicable`): report a breach or an `unknown` before
  trusting the data as fresh, and do not call data fresh when the SLA is
  not observed. On `glossary show` and `metric show`, `observed` is
  `capability_unavailable` or `unknown`; lineage is not available here. A command that exits 1 with a `declared` state other
  than `ok` could not read the `declared` section; report its reason instead
  of answering from memory.
- If a term, metric or product is missing, say so. Do not invent one.

To answer a data question, issue a small, projected, filtered `SELECT` with
a bounded `LIMIT` and `--format json`. Do not dump PII, `SELECT *`, or attempt
broad scans; `LIMIT` caps output rows, **not necessarily scanned bytes**.
Ask before an expensive query or one that would expose sensitive values.
For longer SQL, use the command's `--file` option.

## Inspect pipelines

```bash
olf jobs list --stage dev --json
olf runs list --stage dev --limit 20 --json
olf runs show RUN_ID --stage dev --json
olf logs --stage dev --limit 100 --json
```

Find the job first, then narrow runs with `--job JOB_NAME` and logs with
`--date YYYY-MM-DD`, `--hour`, `--pod` and `--container` if needed.
Logs are hourly archives: the current hour may not yet be available.
These commands inspect state; `olf runs launch` would start work and is
not part of this read-only skill.

## Object files and integration boundaries

The user CLI currently has **no bucket/object listing or download command**.
Do not invent one, expose storage credentials, or use an infra command to
bypass authorization. Query registered tables through Trino; explain that
raw bucket/object inventory is not available via the user CLI yet.

This skill is for shell-capable agents, including agents working alongside
Exmergo Dex. Dex's native Trino connector is a separate connection path:
do not assume it can reuse `olf`'s browser session or Polaris extra credential.

On errors, report the stage, requested operation, and actual refusal; never
silently fall back to elevated access.
