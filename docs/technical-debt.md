# OpenLakeForge Technical Debt

The open technical debt, by area, with the fix for each item. The first
sections come from a review of the whole tree at `a8ea5c45` (2026-12-22); the
last three hold upstream debt, hardening debt, and what AWS and Azure lack.

- An item is **deleted** when it is fixed: `git log` and `CHANGELOG.md` keep the
  history. An item never carries progress notes.
- **Size**: S is under a day, M a few days, L more than one pull request.
- **†** marks an item one reviewer read in the code and nobody checked again.
  Confirm it before starting.
- Paths starting with `olf/` are under `tools/olf/`, and those starting with
  `platform_api/` are under
  `packages/platform-api/openlakeforge_platform_api/`.

## Compute, query and maintenance engines

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| E3 | `_open` still accepts query handles signed before the engine was named | `platform_api/queries.py` | #2045: drop the old shape once no release in use signs without the engine | S |

## The `olf` CLI

Not debt: the hidden aliases of moved commands, the `--profile` shorthand,
`descriptor_migration`, the optional v3 fields that old state needs, the two
query commands, and the short waiting loops of `olf/infra/e2e/` (one shared helper
came out longer).

## Terraform and provider contracts

Not debt: the Jobs that keep their own copy of the Secret Job. Superset's OIDC Job
copies a Secret, and the Polaris and OpenMetadata key Jobs share their
ServiceAccount with other Jobs.

Not debt: the wiring the four roots repeat. They differ in storage, catalog and
sign-in, so one shared module would mostly pass variables through. What AWS and
Azure lack is in their own section below.

## Tests

About 5,950 tests hold 114,000 lines. The size is breadth, not copy-paste, so do
not expect a large cut.

Not debt: the tests that call private functions. Test through the public entry
point when a file is next changed.

## Documentation and ADRs

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| D2 | ADR 0026 is the one record not shortened yet; D5 alone holds about 240 words, mostly mechanism | `docs/adr/0026-duckdb-query-engine.md` | Shorten the text around each rule when the record becomes `Binding`. Never renumber a decision | S |

## Upstream-Related Debt

Caused by another project, or waiting for its release.

| Debt | Effect today | What removes it |
| --- | --- | --- |
| Superset treats Iceberg `$partitions` metadata fields as partition columns, so SQL Lab previews can fail. The image patches it | `patch_trino_iceberg_partitions.py` runs at image build | The fix, [apache/superset#41055](https://github.com/apache/superset/pull/41055), was merged on 2026-06-23. Superset 6.1.0, the pinned base, does not have it; `7.0.0rc3` does, and #1954 tries it. Delete the patch and retest previews when the base moves |
| Superset needs a custom image | It adds the Trino, PostgreSQL and OAuth drivers and three OpenLakeForge modules (`olf_oidc.py`, `olf_security.py`, `olf_trino.py`) | Only the patch above can go. The image stays while sign-in and per-person Trino access live in those modules |
| The OpenMetadata Dagster connector is registered but never triggered: on 1.13.6 it queried the `PipelineRuns` GraphQL type, and Dagster 1.x uses `Runs` | No pipeline metadata from Dagster in OpenMetadata | Check it again on the pinned 2.1.2, which nobody has done. If it is fixed, trigger the pipeline; if not, report it upstream |
| `orjson` 3.11.9 in the project-code image has memory and key-mixing bugs with no fixed release (CVE-2026-120506, CVE-2026-111182, CVE-2026-111189). dlt, trino and dagster-dbt use it | `load_dlt_source` refuses rows with more than 16 lists directly inside one another, which blocks the critical one. A connector that runs its own dlt pipeline is not covered, nor are the two bugs in reading JSON | A fixed `orjson`: lock it, then delete the limit in `bronze_dlt.py`. Do not move to 3.12.0 or 3.13.0, which add CVE-2026-111186 |

## POC/Production Hardening Debt

Work that this repository owns, mostly on operational maturity.

Not debt: an asset removed from Git that stays in OpenMetadata. A deploy never
deletes there (ADR 0007 D4), and `olf infra openmetadata drift` lists such an
asset as `stale` so that a person can delete it
([metadata ownership](guides/operations/metadata-ownership.md)).

| Debt | Effect today | Fix |
| --- | --- | --- |
| Stateful services in the cluster have no HA | Losing a volume loses its data unless a backup exists. `olf infra backup` and `restore` cover every provider but AWS and Azure, and a nightly drill restores a local deployment onto a rebuilt cluster ([Back up and restore](guides/backup-and-restore.md)). OpenSearch has no volume: the next `olf infra deploy` rebuilds the search index | An optional high-availability size (#1852) |
| OVHcloud's log expiry rules are not yet proven on a live stack, and no store but the AWS one expires v1 objects (`k8s/`) | The ops bucket grows without limit there. On SeaweedFS `retention_days` is a path TTL and reaches new objects only | Read OVHcloud's rules back on its next live deployment; one cleanup of the v1 objects |
| Secrets are Kubernetes Secrets with generated values, with no external backend or rotation | A leaked key stays valid until someone replaces it | An external secret backend and rotation (#1857) |
| No log search tool and no tracing | Logs are in the archive and readable through the platform API | A log query service behind the observability contract |
| The metrics footprint is measured on `small` only | Requests and limits for `medium` and `large` are estimates, and the Slim baseline was taken at rest ([measurements](reference/metrics.md#measured-over-24-hours)) | A 24-hour run of `medium` and `large` on hardware that holds them and a 24-hour Slim baseline, then the resize in ADR 0024 D9 |
| The deprecated single-DEV artifacts path remains † | A legacy deployment can differ from its recorded activation. | Remove the path when no supported upgrade needs it |
| SeaweedFS's Filer and Master UIs have no sign-in | Reachable by port-forward on `local` only | Keep them local, or put them behind the perimeter |

## AWS and Azure

Both stay preview until they are reworked and tested again. The fixes are
planned in the [AWS and Azure milestone](https://github.com/OpenLakeForge/openlakeforge/milestone/19);
this list only names what is missing today.

- **Stage isolation on AWS**: one Trino on Glue serves every stage and separates
  them by a user name the caller claims, so a workload that reaches it can claim
  another stage's user. IAM keeps Trino inside OpenLakeForge's databases, not
  inside one stage's. The fix is Polaris (#681) with one coordinator per stage.
  Azure's shared Trino holds no key, so Polaris decides there.
- **Access**: no ingress, TLS or sign-in, only `kubectl port-forward` (#180, #274
  for AWS; #59 for Azure).
- **Sizes**: the profile check refuses a `query.size` or `jobs.size` above
  `small` (#2201).
- **Logs**: a `*/15` CronJob archives them, so a pod deleted between two runs is
  lost and a line can be written twice. Azure expires no archived log (#2202).
- **Metrics and alerts**: none (#2203).
- **Backups**: `olf infra backup` does not cover them (#47 for AWS, #59 for Azure).
- **Terraform state**: on the operator's disk, so a lost disk loses it (#1538).
- **Proof**: on AWS, Gold through dbt-trino, a query of both layers, Gold
  replacement and the OpenMetadata crawl have no recorded green run (#275).

## Verification plans

- [Floe OpenLineage capture test plan](testing/floe-openlineage-capture-test-plan.md)
