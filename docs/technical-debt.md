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

## Where to start

| Order | Items | Why |
| --- | --- | --- |
| 1 | B4 | A rerun can leave a failed release in place |
| 2 | T2 | The largest repeated code left |
| 3 | A3 | Deletions with little risk |
| 4 | D2 | One ADR per pull request, because each needs a review of its Decision text |

## Bugs

| ID | Bug | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| B4 | A deploy of the active revision is skipped when the release already carries its label, even if Helm marks that release `failed`: `helm status` succeeds for it too | `release_runs_activation` in `olf/infra/deployment/activation.py` | Read the status Helm reports, not only the exit code | S |

## Compute, query and maintenance engines

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| E3 | `_open` still accepts query handles signed before the engine was named | `platform_api/queries.py` | #2045: drop the old shape once no release in use signs without the engine | S |

## The `olf` CLI

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| O8 | Production commands take their configuration and cluster helpers from private e2e modules (`E2EConfig`, `_runner`, `_dagster`, `_maintenance`) | `olf/infra/maintenance.py`, `olf/infra/smoke.py`, `olf/infra/commands/product.py`, `maintenance.py` and `_shared.py` | Split the run configuration out of `E2EConfig`, which more than 50 files use | L |

Not debt: the hidden aliases of moved commands, the `--profile` shorthand,
`descriptor_migration`, the optional v3 fields that old state needs, the two
query commands, and the short waiting loops of `olf/infra/e2e/` (one shared helper
came out longer).

## Terraform and provider contracts

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| T2 | The Job that creates a missing Secret, with its ServiceAccount, Role and binding, is written out in each module | PostgreSQL, Superset (two), Polaris, OpenMetadata, platform API (Superset users), DuckDB, SeaweedFS modules | Move each onto `infra/terraform/modules/security/secret-job` with `moved` blocks | L |
| T6 | The four roots repeat the same platform composition | `infra/terraform/environments/` | #1055 | L |

## CI and release

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| C3 | The release repeats four download-and-stamp pairs | `.github/workflows/release.yml` | One matrix, when the release workflow next changes | S |

## Tests

About 5,950 tests hold 114,000 lines. The size is breadth, not copy-paste, so do
not expect a large cut.

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| X4 | Hundreds of uses of private functions †; the worst files are `test_release_readiness.py`, `test_product_dagster.py` and `test_contracts_check.py` | `tools/olf/tests/` | Test through the public entry point when a file is next changed | L |

## AI residue and comments

Comments and docstrings are about 13% of the Python source, and most explain a
reason. The residue sits in the places below, so rewriting every comment would
lose more than it saves.

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| A3 | Issue numbers used as an explanation: about 200 in Terraform and 65 in `olf`, beside about 540 ADR references | `infra/terraform/`, `olf/` | Keep a number only when it is open work; keep an ADR reference once per module, on the rule it explains | M |
| A5 | One limit is marked `shortcut:` | `infra/terraform/modules/storage/scaleway-object-storage/templates/scaleway.sh.tftpl` | Remove the word when the script next changes, because any edit replaces the key Job | S |
| A4 | 132 comment blocks of six lines or more (the longest, 41 lines, in `project_revision.py`), and 149 functions whose docstring is longer than their body | `olf/`, `infra/terraform/`, `.github/workflows/` | Cut each to the reason; move design text to its ADR. Do it when the file is changed | M |

A rule for new code would stop most of it: a comment gives a reason the code
cannot show, in at most three lines, with no issue number and no history.

## Documentation and ADRs

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| D2 | The records hold about 44,000 words; most of the excess is mechanism, tables and evidence that the ADR rules send elsewhere | `docs/adr/` | Compact to about 24,000 words with the table below. Never renumber a decision | L |
| D7 | The images of the diagrams page still show three providers | `docs/architecture/diagrams.md` | Draw them again with the six | S |

Word targets for D2, best return first. The first six records hold 41% of the
words.

| ADR | Now | Target | ADR | Now | Target |
| --- | --- | --- | --- | --- | --- |
| 0019 | 3,564 | 1,700 | 0012 | 1,394 | 850 |
| 0023 | 3,219 | 1,500 | 0001 | 1,339 | 800 |
| 0014 | 2,957 | 1,400 | 0026 | 1,254 | 850 |
| 0011 | 2,764 | 1,400 | 0005 | 1,184 | 750 |
| 0007 | 2,664 | 1,300 | 0002 | 1,162 | 750 |
| 0021 | 2,636 | 1,300 | 0025 | 1,110 | 850 |
| 0024 | 2,532 | 1,300 | 0020 | 1,040 | 650 |
| 0013 | 2,232 | 1,100 | 0009 | 899 | 600 |
| 0022 | 2,064 | 1,100 | 0003 | 879 | 650 |
| 0006 | 1,837 | 950 | 0018 | 869 | 500 |
| 0004 | 1,645 | 950 | 0008 | 793 | 550 |
| 0010 | 1,632 | 850 | 0016 | 594 | 350 |
| 0017 | 1,407 | 900 | | | |

## Upstream-Related Debt

Caused by another project, or waiting for its release.

| Debt | Effect today | What removes it |
| --- | --- | --- |
| Superset treats Iceberg `$partitions` metadata fields as partition columns, so SQL Lab previews can fail. The image patches it | `patch_trino_iceberg_partitions.py` runs at image build | The fix, [apache/superset#41055](https://github.com/apache/superset/pull/41055), was merged on 2026-06-23. Superset 6.1.0, the pinned base, does not have it; `7.0.0rc3` does, and #1954 tries it. Delete the patch and retest previews when the base moves |
| Superset needs a custom image | It adds the Trino, PostgreSQL and OAuth drivers and three OpenLakeForge modules (`olf_oidc.py`, `olf_security.py`, `olf_trino.py`) | Only the patch above can go. The image stays while sign-in and per-person Trino access live in those modules |
| The OpenMetadata Dagster connector is registered but never triggered: on 1.13.6 it queried the `PipelineRuns` GraphQL type, and Dagster 1.x uses `Runs` | No pipeline metadata from Dagster in OpenMetadata | Check it again on the pinned 2.1.2, which nobody has done. If it is fixed, trigger the pipeline; if not, report it upstream |

## POC/Production Hardening Debt

Work that this repository owns, mostly on operational maturity.

| Debt | Effect today | Fix |
| --- | --- | --- |
| Stateful services in the cluster have no HA, and backups do not cover AWS or Azure | Losing a volume loses its data unless a backup exists. `olf infra backup` and `restore` cover a local deployment, and a nightly drill restores one onto a rebuilt cluster ([Back up and restore](guides/backup-and-restore.md)). OpenSearch has no volume: the next `olf infra deploy` rebuilds the search index | Managed PostgreSQL and object storage where a provider has them; cloud backups and disaster recovery (#47) |
| AWS serves every stage from one Trino on Glue, which separates stages by a user name the caller claims | A workload that reaches that Trino can claim another stage's user. IAM keeps Trino inside OpenLakeForge's databases, not inside one stage's. Azure's shared Trino holds no key, so Polaris decides there | Move AWS to Polaris (#681) with one coordinator per stage |
| AWS and Azure have no ingress, TLS or sign-in | Access is `kubectl port-forward` only | Extend `spec.access` and the identity issuer to both roots (#180) |
| AWS and Azure do not size their shared Trino or their jobs from the profile | The profile check refuses a `query.size` or `jobs.size` above `small` there | Pass `shared_query_variables` and `job_variables` to both roots, as `s3-cloud` does, then update `_UNSIZED_QUERY_PROVIDERS` and `_JOB_SIZED_PROVIDERS` |
| AWS and Azure lack the node log collector | A `*/15` CronJob archives logs there, so a pod deleted between two runs is lost and a line can be written twice | Add the collector to both roots, then remove `openlakeforge_runtime.k8s_log_archive`. The reader keeps its v1 format while any v1 object can exist (ADR 0022 D5) |
| AWS and Azure expire no archived log, and neither does any store for v1 objects (`k8s/`) | The ops bucket grows without limit there. On SeaweedFS `retention_days` is a path TTL and reaches new objects only | A lifecycle rule on the ops bucket in each adapter; one cleanup of the v1 objects |
| The AWS writer path is not fully proven | Gold through dbt-trino on Glue, a query of both layers, Gold replacement and the OpenMetadata crawl have no recorded green run. This file and ADR 0010 disagreed on Silver, so its state needs the maintainer's word | One recorded run of the full AWS suite |
| Secrets are Kubernetes Secrets with generated values, with no external backend or rotation. AWS and Azure keep Terraform state on the operator's disk | A leaked key stays valid until someone replaces it; a lost disk loses the state | An external secret backend and rotation; the remote state Scaleway and OVHcloud already use (ADR 0010 D9) |
| No log search tool and no tracing | Logs are in the archive and readable through the platform API. Metrics and alerts exist on `local`, `onprem` and `s3-cloud`, not on AWS or Azure | A log query service behind the observability contract; metrics and alerts on AWS and Azure |
| An idle stage looks like a stalled log collector | The newest-object signal ages when nothing is logged, so a stage with no activity warns | Compare it with the collector's own spool signal before warning |
| The metrics footprint is measured on `small` only | Requests and limits for `medium` and `large` are estimates, and the Slim baseline was taken at rest ([measurements](reference/metrics.md#measured-over-24-hours)) | A 24-hour run of `medium` and `large` on hardware that holds them and a 24-hour Slim baseline, then the resize in ADR 0024 D9 |
| OpenMetadata assets are seeded by REST calls | An asset removed from Git can stay in OpenMetadata, and nothing checks the result of a crawl. Table registration itself is a decision (ADR 0007 D5) | Remove stale managed assets; check the catalog after a crawl |
| `olf infra project status` compares Helm values, not the running workload | A direct Kubernetes edit of the user deployment's image leaves the values unchanged, so the stage still reads as active | Compare the image and labels of the Deployment too |
| The deprecated single-DEV artifacts path remains † | A legacy deployment can differ from its recorded activation. | Remove the path when no supported upgrade needs it |
| Launch retries and old failed run pods in the e2e suite † | #61 is closed and the suite waits for a loadable repository; nobody confirmed the other two parts of that issue | Confirm in `olf/infra/e2e/_dagster.py` and `_health.py`, then delete this row |
| SeaweedFS's Filer and Master UIs have no sign-in | Reachable by port-forward on `local` only | Keep them local, or put them behind the perimeter |

## Verification plans

- [Floe OpenLineage capture test plan](testing/floe-openlineage-capture-test-plan.md)
