# Metadata ownership

How OpenLakeForge decides which OpenMetadata entities and fields it writes, how it marks them, and what to do when
OpenMetadata and Git disagree. Read it before editing an OpenLakeForge-managed entity in the OpenMetadata UI.

## Who writes what

OpenMetadata holds metadata from three writers: Git, the hourly crawl and the pipelines at run time. A deploy changes
only the fields in the middle column and leaves the rest alone.

| Entity | Written by `olf infra openmetadata deploy-metadata` (Git) | Never touched by a deploy |
| --- | --- | --- |
| Domain | `displayName`, `description`, `domainType` | owners, tags, conversations, followers |
| Data product | `displayName`, `description`, its assets (the tables under its Gold schema), its `consumesFrom` edges, the domain it is created in | tags, owners, manually attached assets |
| Database schema (Silver, Gold) | the domain it belongs to | tags, owners, description |
| Table | created empty if absent; on Gold tables, the `GoldRole` tag and the product's tags | columns (the crawl), lineage (OpenLineage), quality results, other tags |
| Storage service and containers | display name, S3 region and endpoint; container `description` | everything else |

Columns come from the crawl of Polaris, or of Trino on AWS Glue, lineage from the pipelines' OpenLineage events, and
quality results from the quality writer (ADR 0007). A deploy never deletes an entity: one removed from Git stays in
OpenMetadata until someone removes it by hand.

## Tags and lineage a deploy removes

Besides the fields above, a deploy removes these when Git no longer declares them and OpenMetadata records them as
written by the account the deploy signs in with, the `olf-automation` bot:

- `Tier`, `DataSensitivity` and `GoldRole` tags on domains, data products and Gold tables;
- glossary tags on metrics;
- lineage edges from a table to a metric.

Everything else stays, including what a person added. Where Git declares a different tag of one of those three
classifications, a deploy still replaces the old one, whoever added it.

A label or edge recorded as `admin`, or with no record, is never removed. Before the bot existed on stacks without
sign-in, a deploy there wrote as `admin`, so what was already stale then stays: remove it from the entity's page in
OpenMetadata (a lineage edge from the metric's Lineage tab). The drift report lists such a tag as `not declared and kept
by a deploy`; it does not list a glossary tag or an edge a deploy keeps.

## Table and column descriptions

dbt owns them. `persist_docs` writes each model's and column's description as a Trino comment, and every crawl (the
one `deploy-metadata` runs and the hourly refresh) copies those comments into OpenMetadata and overwrites the
description already there. Edit a description in the model's dbt `schema.yml`, not in OpenMetadata: an edit made in
OpenMetadata lasts until the next crawl. The crawl leaves glossary tags and table constraints alone. It covers the
whole stage catalog, not only the dbt-managed Gold tables: any table or column that has a Trino comment, Silver
included, gets that comment as its description, and only one with no Trino comment keeps a description set in
OpenMetadata.

## The ownership marker

Every domain, data product, database schema, table and container a deploy creates or manages carries the custom
property `olfManaged`. Its value is `git:<revision>`, the commit of the project checkout that last deployed it, or
`git:unknown` outside a Git checkout. A deploy defines the property on each entity type when it is missing.
Domains and data products are shared by every stage, so they carry the revision of whichever stage deployed last;
schemas, tables and containers carry their own stage's.

An entity without the marker was not created or adopted by OpenLakeForge. A table the crawl created gets the marker
on the first deploy that registers it.

## Re-deploying

A deploy reads each entity first and sends a JSON Patch only for the owned fields that differ, so deploying the same
revision twice makes no write request. Deploying a new revision rewrites only the marker's revision.

A human edit to an owned field, such as a data product's description, is overwritten by the next deploy. Make the
change in `lakehouse_code/governance.yml` instead.

## Check for drift

`olf infra openmetadata drift` compares Git with a stage's OpenMetadata and lists each difference. It sends only
read requests, so it is safe against any stage, and it exits non-zero when it finds something. It needs a deployed
platform and the stage's contract environment, like `deploy-metadata`; both take `--stage` to pick the stage. The Full
e2e (`olf infra e2e run --env local`) runs it after a deploy and fails if the report is not empty.

| Kind | Meaning |
| --- | --- |
| `missing` | Declared in Git, absent in OpenMetadata, for example a table the crawl has not found yet |
| `stale` | Carries `olfManaged`, no longer declared in Git (renamed or removed) |
| `changed` | An owned field differs from Git, including a human edit (the next deploy overwrites it), a data product that does not hold every table of its Gold schema (the next deploy attaches them), a domain, data product or Gold table missing a `Tier`, `DataSensitivity` or `GoldRole` tag Git declares, or holding one of those classifications' tags Git does not (a person's tags of any other classification, and glossary tags on anything but a metric, are never reported as extra), a metric holding a glossary tag or a lineage edge the next deploy removes, a data product missing a `consumesFrom` edge (the next deploy adds them), and a data product moved to another domain (a deploy never moves it; see the repair steps) |
| `unresolved` | A reference cannot be resolved, for example a data product whose domain does not exist |

Domains and data products are shared by every stage, so they report under stage `shared`. Today's report covers
domains, data products, schemas, tables, containers, glossaries, glossary terms and term links. A term or glossary
removed from Git reports as `stale` and stays in OpenMetadata; a glossary tag missing from a product, domain or column
reports as `changed`; a column link whose table or column the crawl has not produced yet is pending: the
deploy warns about it and the report leaves it out.

## Repair by hand

1. `stale`: an entity renamed or removed in Git stays in OpenMetadata, because a deploy never deletes. Open it in the
   UI and delete it once nothing else depends on it.
2. `changed`: to keep the edit, change `lakehouse_code/governance.yml` to match it. To discard it, run
   `olf infra openmetadata deploy-metadata` (with `--stage` for a finding in another stage), which restores Git's value. A data product's domain is set only when the
   deploy creates the product; to move one, edit its domain in the UI.
3. `missing`: run the product's pipeline, wait for the hourly crawl, then rerun `deploy-metadata`.
4. `changed`, `consumesFrom: <product> is held but no longer declared`: Git dropped
   the dependency and a deploy never removes an edge. Remove it from the data
   product's page in OpenMetadata, or restore the `ref()` if it was dropped by
   mistake.
5. `changed`, `tags (not declared and kept by a deploy, remove by hand: …)`: the tag is not recorded as the
   deploy's (see [what a deploy removes](#tags-and-lineage-a-deploy-removes)). Remove it from the entity's page in
   OpenMetadata, or declare it in `lakehouse_code/governance.yml`.
6. A table registered under the wrong schema: delete it in the UI, then rerun `deploy-metadata`.
