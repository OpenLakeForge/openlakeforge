# OpenLakeForge Technical Debt

The open technical debt, by area, with the fix for each item. The first
sections come from a review of the whole tree at `a8ea5c45` (2026-12-22); the
last two hold upstream and hardening debt.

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
Azure lack is under hardening below.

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

| Debt | Effect today | Fix |
| --- | --- | --- |
| Stateful services in the cluster have no HA, and backups do not cover AWS or Azure | Losing a volume loses its data unless a backup exists. `olf infra backup` and `restore` cover a local deployment, and a nightly drill restores one onto a rebuilt cluster ([Back up and restore](guides/backup-and-restore.md)). OpenSearch has no volume: the next `olf infra deploy` rebuilds the search index | Managed PostgreSQL and object storage where a provider has them; cloud backups and disaster recovery (#47) |
| AWS serves every stage from one Trino on Glue, which separates stages by a user name the caller claims | A workload that reaches that Trino can claim another stage's user. IAM keeps Trino inside OpenLakeForge's databases, not inside one stage's. Azure's shared Trino holds no key, so Polaris decides there | Move AWS to Polaris (#681) with one coordinator per stage |
| AWS and Azure have no ingress, TLS or sign-in | Access is `kubectl port-forward` only | Extend `spec.access` and the identity issuer to both roots (#180) |
| AWS and Azure do not size their shared Trino or their jobs from the profile | The profile check refuses a `query.size` or `jobs.size` above `small` there | Pass `shared_query_variables` and `job_variables` to both roots, as `s3-cloud` does, then update `_UNSIZED_QUERY_PROVIDERS` and `_JOB_SIZED_PROVIDERS` |
| AWS and Azure lack the node log collector | A `*/15` CronJob archives logs there, so a pod deleted between two runs is lost and a line can be written twice | Add the collector to both roots, then remove `openlakeforge_runtime.k8s_log_archive`. The reader keeps its v1 format while any v1 object can exist (ADR 0022 D5) |
| Azure expires no archived log, OVHcloud's rules are not yet proven on a live stack, and no store but the AWS one expires v1 objects (`k8s/`) | The ops bucket grows without limit there. On SeaweedFS `retention_days` is a path TTL and reaches new objects only | A lifecycle rule on the ops bucket in each adapter; one cleanup of the v1 objects |
| The AWS writer path is not fully proven | Gold through dbt-trino on Glue, a query of both layers, Gold replacement and the OpenMetadata crawl have no recorded green run. This file and ADR 0010 disagreed on Silver, so its state needs the maintainer's word | One recorded run of the full AWS suite |
| Secrets are Kubernetes Secrets with generated values, with no external backend or rotation. AWS and Azure keep Terraform state on the operator's disk | A leaked key stays valid until someone replaces it; a lost disk loses the state | An external secret backend and rotation; the remote state Scaleway and OVHcloud already use (ADR 0010 D9) |
| No log search tool and no tracing | Logs are in the archive and readable through the platform API. Metrics and alerts exist on `local`, `onprem` and `s3-cloud`, not on AWS or Azure | A log query service behind the observability contract; metrics and alerts on AWS and Azure |
| An idle stage looks like a stalled log collector | The newest-object signal ages when nothing is logged, so a stage with no activity warns | Compare it with the collector's own spool signal before warning |
| The metrics footprint is measured on `small` only | Requests and limits for `medium` and `large` are estimates, and the Slim baseline was taken at rest ([measurements](reference/metrics.md#measured-over-24-hours)) | A 24-hour run of `medium` and `large` on hardware that holds them and a 24-hour Slim baseline, then the resize in ADR 0024 D9 |
| OpenMetadata assets are seeded by REST calls | An asset removed from Git can stay in OpenMetadata, and nothing checks the result of a crawl. Table registration itself is a decision (ADR 0007 D5) | Remove stale managed assets; check the catalog after a crawl |
| `olf infra project status` compares Helm values, not the running workload | A direct Kubernetes edit of the user deployment's image leaves the values unchanged, so the stage still reads as active | Compare the image and labels of the Deployment too |
| The deprecated single-DEV artifacts path remains † | A legacy deployment can differ from its recorded activation. | Remove the path when no supported upgrade needs it |
| SeaweedFS's Filer and Master UIs have no sign-in | Reachable by port-forward on `local` only | Keep them local, or put them behind the perimeter |

## Verification plans

- [Floe OpenLineage capture test plan](testing/floe-openlineage-capture-test-plan.md)
