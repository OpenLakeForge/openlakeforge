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
| 1 | B1 to B5 | Wrong behaviour today, each a small change |
| 2 | E1 to E4, E7 | The engine seam is still small; each new engine copies what is there |
| 3 | T1, C1, A1, A2 | Deletions with little risk |
| 4 | T2, T3, O1, O2, P1 | The largest repeated code |
| 5 | D1 to D3 | One ADR per pull request, because each needs a review of its Decision text |

## Bugs

| ID | Bug | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| B1 | `olf infra contracts env` ends in an uncaught `ProviderContractError` on any applied platform: a v3 contract needs a resolved topology and the command passes none. Reproduced with the conformance fixture | `olf/infra/commands/contracts.py` | Delete the command and `render_shell_exports`, or resolve the deployment context first | S |
| B2 | The platform API answers 500, not 503, when the issuer's key set is not JSON: `JSONDecodeError` is not handled. Reproduced. The query gateway's copy of the same validator has the fix | `platform_api/tokens.py`, `packages/query-gateway/openlakeforge_query_gateway/tokens.py` | Port the fix, then share one validator (about 70 copied lines) | S, then M |
| B3 | `olf infra maintenance run --layer gold` drops the expired snapshots, orphan files and orphan bytes that the PyIceberg path returns; the help text and the table in `floe-validation.md` still describe Trino | `olf/infra/maintenance.py` (`_gold`) | Copy the three values into the report, test it with a PyIceberg row, correct the text | S |
| B4 | A semantic metric has no table name on a stage without Trino: the lookup reads `query_endpoints` only, though `query_gateways` holds the catalog | `platform_api/context_reads.py` (`_table`) | #2044: resolve the catalog from the stage's query backend | S |
| B5 | The `debug_fail_after_deploy` input never fires: a boolean input is compared with the string `'true'` | `.github/workflows/local-full-e2e.yml` (two steps) | Test the input itself, as the `governance_probe` steps do | S |

## Compute, query and maintenance engines

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| E1 | The query backend interface leaks: callers test `engine == "duckdb"` or `isinstance(DuckDBBackend)` | `platform_api/queries.py`, `platform_api/discovery.py`, `platform_api/query_backend.py` | #2045: put those branches behind backend methods, and give each engine its own module | M |
| E2 | Trino names used for every engine: `TrinoIdentity`, `trino_identity`, `trino_send`, and module docstrings that mention Trino only | `platform_api/queries.py`, `platform_api/query_backend.py` | #2045, with E1 | S |
| E3 | `TrinoBackend._discover` repeats the error mapping of `_errors`, and `_open` still accepts handles signed before the engine was named | `platform_api/query_backend.py` | #2045: reuse `_errors`; drop the old handle shape, because handles are short-lived | S |
| E4 | Three near-identical name and prepare pairs build the `platform-api`, `duckdb-query` and `query-gateway` images, with a pair of twin variable functions | `olf/infra/deployment/local/images.py`, `olf/infra/deployment/local/platform.py` | #2046: one table of image specifications (about 80 lines less) | S |
| E5 | Repeated constants and helpers: engine names beside the `ComputeEngine` enum, `POLARIS_CATALOG_IMPLEMENTATION` twice, the cgroup memory reader three times, SQL quoting three times | `render_profiles.py`, `gold_maintenance.py` and `duckdb_iceberg.py` in `packages/runtime/openlakeforge_runtime/`; `images/duckdb-query/server.py`; `olf/infra/e2e/_maintenance.py` | One home each in the runtime package. The query image does not install it, so its copy stays until it does | S |
| E6 | The Silver and Gold maintenance jobs and schedules are built by near-identical functions | `packages/runtime/openlakeforge_runtime/product_dagster.py` | One builder that takes the layer | S |
| E7 | Comments the engine work made false: "AWS/Azure roots are not yet stage-aware", and "Trino still deploys for Superset and OpenMetadata" (not on Slim) | `olf/infra/trino.py`, `olf/infra/commands/query.py`, `infra/terraform/environments/local/main.tf` | Correct or delete; #2047 has the second one | S |

## The `olf` CLI

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| O1 | The six `DeploymentContext` factories, one per provider, repeat one another | `olf/common/deployment/context.py` | One table of per-provider differences (about 200 lines less) † | M |
| O2 | Each cloud backend restates no-op hooks, and `_retry_if_logging` (two copies) and `_write_private` (three copies) are pasted | `olf/infra/deployment/cloud/`, `olf/infra/deployment/local/`, `olf/infra/tooling/` | A base class with defaults, one copy of each helper (about 150 lines less) | M |
| O3 | Scaleway and OVHcloud share about 100 lines of copied logic † | `olf/infra/deployment/cloud/` | Move it to the base class of O2 | S |
| O4 | `--namespace` is declared on 15 options of `deployment`, `openmetadata`, `superset`, `catalog` and `dbt` commands, and always rejected. The ones on `diagnostics` and `e2e` work | `olf/infra/commands/_shared.py` | Remove the options and the rejection | S |
| O5 | v3 contracts pass through a v2-shaped dict with keys nobody reads (about 150 lines) †, and two docstrings say the roots still export v2 | `olf/infra/contracts.py`, `olf/common/contract_state.py`, `olf/infra/deployment/contract_env.py` | Read the typed v3 contract directly; correct the docstrings now | M |
| O6 | The e2e suite reads the Terraform contract again at about 30 call sites, though its configuration already holds it | `olf/infra/e2e/` (`load_provider_contracts_or_raise`) | Return the loaded contract when it is there | S |
| O7 | `OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR` is looked up in 16 files | `olf/` | One accessor | S |
| O8 | Production commands import private e2e modules | `olf/infra/maintenance.py`, `olf/infra/commands/product.py`, `olf/infra/backup/` | Move the shared Dagster and cluster helpers out of `e2e/` | M |
| O9 | Functions too long to change safely: `_parse_stage` (complexity 64), `deploy_revision` (about 300 lines, rollback inside `except`) | `olf/common/provider_contracts/_v3.py`, `olf/infra/deployment/activation.py` | Split by contract section; make rollback its own function | M |
| O10 | About 27 hand-written polling loops † | `olf/infra/e2e/` | One `wait_until(probe, timeout, describe)` | M |
| O11 | Dead code: `repo_root_from_cwd`, `SHA256_DIGEST_PATTERN`, `delivery_ratio`, `RECOVERY_TIMEOUT_SECONDS` in `_metrics_drills.py`, `PROVIDER_CONTRACT_SCHEMA_VERSION` in `olf/infra/contracts.py`. Used by tests only: `kind.create_cluster`, `kind.delete_cluster`, `version_for_tag`, `assert_scalar_equals`, `azure.account_set` | `olf/` | Delete, with the tests that only cover them | S |

Not debt: the hidden aliases of moved commands, the `--profile` shorthand,
`descriptor_migration`, the optional v3 fields that old state needs, and the two
query commands.

## Packages and images

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| P1 | The S3 client is built in nine places in the platform API, and the "missing key" error set is written in eight package modules | `platform_api/app.py` (six), `quality_health.py`, `quality_sync.py`, `alerting/__main__.py` | One client factory and one `is_missing_key` | S |
| P2 | The runtime has two S3 clients with different rules: one honours `AWS_S3_FORCE_PATH_STYLE` but not `AWS_ENDPOINT_URL`, the other the reverse | `bronze_csv.py` and `s3_artifacts.py` in `packages/runtime/openlakeforge_runtime/` | One factory that honours both | S |
| P3 | Stage health makes one Dagster call per job, with no shared HTTP session or cache | `platform_api/pipeline_health.py`, `packages/lakehouse-services/openlakeforge_services/dagster.py` | One GraphQL query for the latest run of every job; reuse a session | M |
| P4 | `Settings._validate` is hand-written, with about 11 repeats of one "not enabled" block (complexity 52) | `platform_api/settings.py` | A table of feature and required settings | S |
| P5 | The governance deploy keeps its own `ProductSpec` and `DomainSpec` beside those of core, in a module of 1,115 lines with several roles | `packages/lakehouse-services/openlakeforge_services/governance.py` | Use core's types, then split by role | M |
| P6 | Long parameter lists and mixed roles: `LogArchive.read` and `read_days` (16 and 18 arguments), quality publishing inside `product_dagster.py`, five deadline helpers † | `packages/lakehouse-services/`, `packages/runtime/` | A query object; a module for publishing; one deadline helper | M |
| P7 | Dead code: `_source_table_names`, the unused `load_all_entities_to_bronze`, `CRM_ENTITIES` and `ERP_ENTITIES` in the demo and the scaffold. Used by tests only: `is_s3_uri`, `consumers_by_producer` | `packages/core/openlakeforge_core/inventory.py`, `olf/common/scaffold/_templates.py` | Delete; the scaffold copy matters most, because every new project receives it | S |

## Terraform and provider contracts

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| T1 | 27 contract fields, assigned 189 times, are never read (list below) | `contracts.tf` of the four roots, `infra/terraform/modules/contracts/` | Delete, one contract section per pull request | M |
| T2 | The "create the Secret if it is missing" Job, with its ServiceAccount, Role and binding, is cloned about 12 times and has drifted | Dex, PostgreSQL, Superset, Polaris, OpenMetadata, perimeter, platform API, DuckDB, SeaweedFS modules | One module, starting from `infra/terraform/modules/storage/key-job` (about 1,000 lines less) | L |
| T3 | The storage identity interface is written four times | `infra/terraform/modules/storage/` | One shared interface module (about 400 lines less) | M |
| T4 | 18 `moved` blocks serve an upgrade from v0.2, which the [compatibility matrix](reference/compatibility-matrix.md#supported-upgrade-paths) says is unsupported; three point at a `random_password.database` that no longer exists | `infra/terraform/modules/storage/aws-s3/main.tf`, `infra/terraform/environments/aws-poc/main.tf` | Delete those blocks. Keep `preserve_legacy_names` and `legacy_stage_database_identities` | S |
| T5 | Unused: `artifact_contract` in three roots, `reporting_contract` and two URI locals in `s3-cloud`, the OpenMetadata `storage_contract` variable, and the outputs `daemon_set_name`, `collected_namespaces`, `cluster_role_name`, `cron_job_name`, `code_location_name(s)` | `infra/terraform/`, `olf/common/contracts_check/_hcl.py` | Delete, with the entry in `_hcl.py` that keeps the first alive | S |
| T6 | The four roots repeat the same platform composition | `infra/terraform/environments/` | #1055 | L |

T1's fields: `active_catalog_type`, `artifact_bucket_ref`, `compute_log_uri`,
`delivery_mode`, `external_access_mode`, `future_adapter_shapes`,
`future_catalog_types`, `implemented_catalog_types`, `internal_access_mode`,
`kubernetes_log_uri`, `logs_mode`, `network_model`, `oidc_enabled`,
`platform_apply_model`, `platform_apply_order`, `platform_state_model`,
`poc_only`, `project_code_image_policy`, `references_only`, `rotation_mode`,
`secret_delivery_mode`, `storage_ref`, `supported_catalogs`,
`supported_environment`, `target_cluster`, `tracing_enabled`,
`workload_identity`. The `*_support` lists go with them: the only check on them
compares each list with a `catalog_type` written beside it.

## CI and release

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| C1 | `release-check` runs `olf check all`, which repeats eight checks other jobs already run | `.github/workflows/checks.yml` | Run only `flows`, `resources`, `disruption` and `lockfiles` there | S |
| C2 | "Verify the tag matches the catalog version" compares the pushed tag with itself. `olf release check --tag` above it does the real check | `.github/workflows/release.yml` | Delete the step | S |
| C3 | `setup-uv` is set up 23 times; the release repeats four download-and-stamp pairs and four PyPI jobs | `.github/` | A composite setup action and a matrix (about 130 lines less in the release) | M |
| C4 | Workflow logic lives in inline `sed` and `awk`, and tests match its text | `.github/workflows/local-full-e2e.yml` | Move it to an `olf` command with a normal test | M |

## Tests

About 5,950 tests hold 114,000 lines. The size is breadth, not copy-paste (0.4%
duplicated), so expect 2,000 to 3,000 lines to go, not a large cut.

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| X1 | Shared builders are redefined per file: `_config` 23 times, `_ok` or `_fail` 22, `Toolkit(...)` in 21 files, `_scrub_process_environment` 6 | `tools/olf/tests/` | Fixtures in `conftest.py` | M |
| X2 | 62 imports of one test module from another | `packages/platform-api/tests/` (43), `tools/olf/tests/` (19) | Move the shared parts to a support module | M |
| X3 | The e2e runner test restates the implementation: 206 `setattr` calls, the ordered list of drills and its length | `tools/olf/tests/infra/test_e2e_runner.py` | Assert how selection behaves on a small fake list of drills | M |
| X4 | Hundreds of uses of private functions †; the worst files are `test_release_readiness.py`, `test_product_dagster.py` and `test_contracts_check.py` | `tools/olf/tests/` | Test through the public entry point when a file is next changed | L |
| X5 | 13 identical rejection tests † | `tools/olf/tests/common/test_provider_contracts.py` | One parametrised test (about 250 lines less) | S |

## AI residue and comments

Comments and docstrings are about 13% of the Python source, and most explain a
reason. The residue sits in the places below, so rewriting every comment would
lose more than it saves.

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| A1 | Agent-tool markers left in comments: `ponytail:` in 10 source files and one test, `shortcut:` in four places in Terraform and two in `queries.py` | `olf/`, `infra/terraform/`, `platform_api/queries.py` | Remove the word and keep the sentence, which states a real limit | S |
| A2 | Comments that tell the history of the code ("what used to be five fields", scripts removed long ago), and changelog-style workflow headers | `olf/common/deployment/local/config.py`, `olf/infra/deployment/cloud/config.py`, `olf/common/contracts_check/_rendered.py`; `local-full-e2e.yml`, `upgrade-drill.yml`, `release.yml` | Delete: `git log` has it | S |
| A3 | Issue numbers used as an explanation: 137 in Terraform, 94 in `olf`, beside 732 ADR references | `infra/terraform/`, `olf/` | Keep a number only when it is open work; keep an ADR reference once per module, on the rule it explains | M |
| A4 | 132 comment blocks of six lines or more (the longest, 41 lines, in `project_revision.py`), and 149 functions whose docstring is longer than their body | `olf/`, `infra/terraform/`, `.github/workflows/` | Cut each to the reason; move design text to its ADR. Do it when the file is changed | M |

A rule for new code would stop most of it: a comment gives a reason the code
cannot show, in at most three lines, with no issue number and no history.

## Documentation and ADRs

| ID | Debt | Where | Fix | Size |
| --- | --- | --- | --- | --- |
| D1 | The records contradict the DuckDB query engine now in the tree: ADR 0026 is "Proposed" and "local ✘"; the profile schema and the v0.5 migration guide say `olf infra deploy` refuses it; ADR 0011 still rejects a `query.engine` field | `docs/adr/`, `docs/schema/deployment-profile.schema.json`, `docs/guides/migrate-from-v0-5-alpha.md` | #2047 | S |
| D2 | The records hold about 44,000 words; most of the excess is mechanism, tables and evidence that the ADR rules send elsewhere | `docs/adr/` | Compact to about 24,000 words with the table below. Never renumber a decision | L |
| D3 | ADR 0015 is a stub that only points at ADR 0019 | `docs/adr/`, `olf/common/commands/checks/_structure.py` | Delete it with its entries in the index and the structure check | S |
| D4 | Pages written before Scaleway, OVHcloud and on-prem: "Local remains the only runnable environment" (`local-stack-contracts.md`), "No adapter consumes it yet" (`provider-contracts.md`), the "Built" rows of ADRs 0014, 0021, 0022, 0023 and 0024, the Terraform README | `docs/`, `infra/terraform/README.md` | Correct. `local-stack-contracts.md` may be deleted instead | S |
| D5 | Stale versions: OpenMetadata 1.13.6 in ADRs 0007, 0013 and 0021 (the pin is 2.1.2), PostgreSQL 16 in `docs/reference/components.md` (the pin is 18.7) | `docs/` | Link to `release/component-catalog.yaml` instead of writing the version | S |
| D6 | The same subject explained on several pages: the three phases, STS and keyed storage, the ops bucket layout, alert delivery, the perimeter and Dex, the medallion tree † | `docs/` | One canonical page each; the others link to it | M |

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
| 0017 | 1,407 | 900 | 0015 | 167 | delete |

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
