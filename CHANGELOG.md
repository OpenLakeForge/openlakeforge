# Changelog

All notable changes to OpenLakeForge are documented here. This project is in
the **Beta** lifecycle stage (see
[docs/release/releasing.md](docs/release/releasing.md#lifecycle-stages)):
forward migration within the beta line is best effort, with migration notes
recorded below for every tag, and the upgrade drill gates each tag. The beta
promise covers the `local`, `onprem`, `scaleway` and `ovhcloud` providers;
`aws` and `azure` are preview and may change or break between beta releases. Until
the stable support window is
declared, only the latest release is maintained.

Release tags are create-only semantic versions (`release_tag_policy:
immutable-semver` in `release/component-catalog.yaml`) and are never
force-updated. See [docs/release/releasing.md](docs/release/releasing.md)
for how a release is cut and verified.

## [Unreleased]

### Added

- `olf infra e2e durability capture` and `verify` accept an on-prem profile, with SeaweedFS or your own S3 store. The
  stage isolation probe of `olf infra e2e run` now runs on `onprem` too; on your own S3 store it does not check
  storage isolation, because every stage uses one key.
- An SLA that stays unjudgeable for an hour (`evidence_unavailable` or `no_quality_evidence`) opens the product's
  `sla_breach` alert at `warning`, saying that it cannot be judged. It opened nothing before.

### Changed

- **Breaking:** on Scaleway and OVHcloud every enabled stage has its own Trino, in its own namespace, at its own
  `query.size`, holding only its own stage's Polaris credential and storage key.
- With GitHub sign-in, Scaleway and OVHcloud now route Trino's API (`/v1`) at each stage's Trino host, as `local`
  does, for `olf query`. The perimeter checks the caller's sign-in, and Polaris decides what they can read.
- On OVHcloud, `olf infra deploy` now waits up to 10 minutes after the foundation for every node to be `Ready` without
  the `node.cloudprovider.kubernetes.io/uninitialized` taint, and stops with the nodes' names when one is not. After
  the foundation destroy it warns about any instance of the cluster's nodes that is still on the project. `olf` only
  reports: it removes no taint and deletes no instance.
- The `olf-automation` bot is now created on stacks without sign-in too, at the
  next `olf infra deploy`, and deploys and drift reports use it instead of
  `admin`. The `admin` login keeps working. Its password is the one in Secret
  `openmetadata-admin`: a deploy now sets it back if it was changed in the UI,
  where it failed before.
- Superset's own sign-in and its per-user Trino token request now reach Dex at its in-cluster Service, so its pods no
  longer need the issuer's public name or the local CA, and stage namespaces no longer receive `olf-local-ca`.
- CPU and memory requests of the platform's services follow measured use: with Full DEV and PROD the CPU requests
  drop from 5.7 to 3.5 CPUs ([table](docs/reference/deployment-profile.md#requests-against-measured-use)). The next
  deploy restarts these services.
- With metrics on, Prometheus requests 25m CPU and 160Mi of memory instead of 100m and 256Mi, and kube-state-metrics
  requests 64Mi of memory instead of 32Mi, following the
  [24-hour measurement](docs/reference/metrics.md#measured-over-24-hours). Limits and retention are unchanged.

### Fixed

- `olf logs --product` now finds lines. No pod was labelled with its domain and product, so the filter matched
  nothing. The run pod and step pods of a product job now are; Floe Job pods and lines already archived are not
  (#1411).
- With `--json`, `olf infra project status`, `project build`, `project revision inspect`, `infra status` and
  `openmetadata list-domains` print only the JSON document on stdout; progress output goes to stderr.
- When the Kubernetes API of a cloud cluster stops answering, `olf infra destroy` no longer tells you to run the
  foundation phase. It says that the platform cannot be destroyed, gives the command that destroys the cluster so its
  nodes stop billing, and lists the cloud resources in the platform's Terraform state to remove by hand (#1841).
- A deploy now removes the `Tier`, `DataSensitivity` and `GoldRole` tags, the
  metric glossary tags and the metric lineage edges that it wrote and Git no
  longer declares. It only removes what OpenMetadata records as written by the
  `olf-automation` bot: stale metadata from earlier releases is recorded as
  `admin` and stays until someone removes it by hand (see
  [metadata ownership](docs/guides/operations/metadata-ownership.md#tags-and-lineage-a-deploy-removes)).
- A redeploy no longer rewrites a composite key whose columns are declared out of
  alphabetical order: OpenMetadata returns them sorted.
- A duration longer than 36500 days in an `sla` or in `alerts.yml` is now refused with the field's name. It passed
  the check or crashed it, and could stop the evaluation that subtracts it from a date.
- A successful run with no end time no longer counts as evidence for an SLA.

### Migration notes

- A domain name or product id over 63 characters, or ending in `_`, is now refused, because it cannot be a pod
  label. Rename such a domain or product before you upgrade, along with its folder (`silver/<domain>/` or
  `gold/models/<product>/`) and every reference to it. The new name changes its schema (`<domain>_silver` or
  `<product>_gold`) and, for a product, its Dagster job (`<product>_pipeline`).
- Scaleway and OVHcloud: run `olf infra deploy`. Trino keeps no state, but queries stop while it replaces the shared
  one. The host changes from `trino.<base_domain>` to `trino-<stage>.<base_domain>`, which needs a DNS record when the
  domain has no wildcard. The copies of the stages' storage Secrets in `olf-system` stay behind, unused; you may
  delete them.
- With several enabled stages, the cluster needs room for one Trino each: 250m CPU and 2.5Gi of memory at `small`, 2 CPU
  and 10Gi at `medium`, 4 CPU and 20Gi at `large`. The node pool follows only the largest stage's size, so check the
  free capacity before you upgrade.

## [0.9.0] - 2026-12-30

The first 0.9 release that is not a pre-release: PyPI and GitHub publish it as a normal release. The project stays in
the Beta lifecycle stage. It holds everything in `0.9.0-beta.1` plus the changes below. **Coming from 0.8, read the
[migration notes of `0.9.0-beta.1`](https://github.com/OpenLakeForge/openlakeforge/blob/main/CHANGELOG.md#090-beta1---2026-12-28)
first**: the upgrade starts deleting old logs on the clouds and moves OpenMetadata to 2.1.

### Added

- The optional `lakehouse_code/maintenance.yml` sets when `iceberg_maintenance` runs on `prod`, as a five-field cron
  expression in UTC. Tables loaded in small batches need it daily or more often. Without the file nothing changes:
  Sundays at 04:00. The schedule keeps the name `iceberg_maintenance_weekly`, so one you enabled stays enabled.

### Changed

- **Breaking:** `spec.maintenance.silver` and `spec.maintenance.gold` move from the Deployment Profile to
  `lakehouse_code/maintenance.yml`, next to the schedule. The fields, defaults and smallest values stay the same, and
  olf refuses a profile that still has them. `spec.maintenance.engine` stays in the profile.
- Superset moves from 6.1.0 to 7.0.0rc3, a release candidate, which has the fix for SQL Lab previews of partitioned
  Iceberg tables that our image used to patch in. The `viewer` role now maps to Superset's own `Public` role instead of
  `olf_viewer`. With sign-in on (`spec.identity`), visitors who are not signed in still see nothing, and when a
  Superset session expires, you now sign in again with one click on its login page (#1954).
- The project-code image carries [Floe](https://github.com/OpenLakeForge/floe) 1.9.0 and dagster-floe 0.16.0. A
  Silver source `path` without a glob now loads only that folder: `shop/orders` also loaded the files of
  `shop/orders_items/`. To read several folders, use a glob such as `shop/orders*/**`. Rows already loaded from the
  other folder stay in the table until a full refresh.
- The project-code image carries [Bergman](https://github.com/hupe1980/bergman) 0.8.0. A compaction now records
  which files it replaced, so a Spark or Flink `DELETE`, `UPDATE` or `MERGE` that runs at the same time notices them
  instead of leaving rows it should have deleted. A replaced data file is now deleted as soon as no remaining snapshot
  reads it, where it used to stay until the snapshot that removed it expired too.
- The project-code image bumps `pyarrow` to 26.0.1, which fixes a critical flaw in the Brotli decoder it bundles
  (CVE-2026-111497).

### Fixed

- **A Gold merge on Trino that ran while `iceberg_maintenance` compacted the same table could leave every
  updated row there twice.** Both runs succeeded. It needs `compact: true` with the `bergman` engine, which is
  off by default. Bergman 0.7.0 did not record the files it had replaced; 0.8.0 does, so the merge now fails and
  can be run again. Deploy the project of each stage to get it. The upgrade does not repair a table: if you
  compacted while products ran, look for repeated keys in incremental Gold models and rebuild those with
  `olf infra product run <product> --stage <stage> --full-refresh gold`.
- With `bergman`, `compact: true` now also compacts a table that is loaded more often than once an hour. It
  was skipped on every run, with nothing in the result to say so.
- On `local` and `onprem`, a component that did not start in time no longer blocks every later
  `olf infra deploy` and `olf infra destroy`. olf tried to repair the Terraform state with an import that
  could not work, which ended in "Invalid provider configuration"; it now removes the empty record itself.
- The cloud providers get the same repair. They had none, so a component that did not start in time stopped
  every retry, deploy and destroy with "Unexpected Identity Change".
- Gold builds on `spec.compute.engine: duckdb` no longer run out of memory because DuckDB caches the
  Silver files it reads. The cache could fill all of DuckDB's memory limit; it is now off.
- `olf infra deploy` and `olf infra restore` no longer stop when one connection to the Kubernetes API is lost,
  for example on `Unable to connect to the server: dial tcp ... i/o timeout`. olf now runs a `kubectl` command up
  to three times when it could not connect. A command that may have reached the cluster is never repeated.
- `olf infra restore` no longer forgets alerts opened since the backup. It put the backup's copy of the
  alert state over the current one, so an alert opened while the restore had services stopped was never
  closed and its GitHub discussion stayed open. The current state and the alert history are now kept,
  and an alert evaluation during the restore can no longer fail it (#339).
- A stack on Scaleway no longer stops working when Scaleway moves the address of the Kubernetes API. The network
  policies allowed only the address read at the last deploy, so runs failed and the platform API answered 503 until
  the next deploy. They now allow the whole private network of the cluster on the API ports. Run
  `olf infra deploy` once to apply it (#339).

### Migration notes

- **The deploy moves Superset's database to 7.0, and going back to 6.1 on it is not tested.** On `local`, `onprem`,
  `scaleway` and `ovhcloud`, first run `olf infra backup --output <new directory>`
  ([guide](https://github.com/OpenLakeForge/openlakeforge/blob/main/docs/guides/backup-and-restore.md#back-up)), with the `olf` you
  deployed with: a backup restores onto the same release. The command does not cover `aws` and `azure`.
- On 0.8, that command fails on `local` and `onprem` with `preset: full` and no `spec.access`. Dump the databases this
  upgrade changes [by hand](https://github.com/OpenLakeForge/openlakeforge/blob/main/docs/guides/backup-and-restore.md#postgresql)
  instead: `superset_<stage>` for each stage, and `openmetadata_db`.
- Before you deploy: if your profile sets `spec.maintenance.silver` or `spec.maintenance.gold`, move those blocks,
  unchanged, to the top level of `lakehouse_code/maintenance.yml`, with `apiVersion: openlakeforge.io/v1beta1` and
  `kind: MaintenancePolicy`. Then deploy a new project revision and promote it to every stage. A revision built with
  0.9.0-beta.1 does not read the file: if you activate one again with this olf, its maintenance keeps only the default
  7 days and 10 snapshots. Turn off `iceberg_maintenance_weekly` on `prod` first if you need to keep more.
- Then run `olf infra deploy` on each existing stage, and rebuild and redeploy the project revision to get Floe 1.9.0,
  Bergman 0.8.0 and `pyarrow` 26.0.1.

## [0.9.0-beta.1] - 2026-12-28

The 0.9 line lets a small team choose its engines: what builds Gold, what answers SQL and what
maintains the tables are three settings of the Deployment Profile, and a Slim stack can run without
Trino. The defaults for the first two stay on Trino. Read the migration notes below
before upgrading: this release starts deleting old logs on the clouds, and moves OpenMetadata to 2.1.

### Removed

- olf no longer reads Terraform variables files for `aws` and `azure`: `AWS_TFVARS_FILE`,
  `AZURE_TFVARS_FILE`, `sandbox.tfvars` at the old default paths and `--var-file` on a cloud
  provider are refused, naming the profile field that now carries each variable
  (`spec.provider.tags`, `spec.cluster.api_access_cidrs`, `spec.cluster.kubernetes_version`,
  `spec.provider.account`, `AZURE_NODE_VM_SIZE`). `vpc_cidr`, `project_code_ecr_repository_name`,
  `bucket_name_prefix`, the four bucket names, `rds_instance_class`, `node_os_disk_size_gb`,
  `acr_sku` and `dns_prefix` have no replacement and keep their Terraform defaults. `aws` and
  `azure` also refuse a profile without `spec.cluster.api_access_cidrs`, and `azure` one without
  `spec.provider.account.resource_group` (#1933).
- `olf infra contracts env` and its old path `olf contracts env`. It failed with an
  uncaught error on any applied platform, and nothing used it.
- `--namespace` on `olf infra deploy`, `plan`, `doctor`, `destroy`, `status`, `forward`,
  `report import`, `report export`, `dbt parse`, `catalog sync-namespaces` and
  `openmetadata deploy-metadata`, `drift`, `quality-sync`, `bootstrap`, `list-domains`. Each always
  refused it; namespaces come from the Deployment Profile. Use `--stage` to select a stage where
  the command has it.
- The eleven Terraform outputs of the `local`, `aws` and `azure` roots that `olf` never read, such
  as `storage_contract`. `provider_contracts` is unchanged.

### Added

- `spec.compute.engine` chooses what builds the Gold models: `trino` (the default), `polars`, `duckdb`
  or `spark`. The last three run each product's dbt build in its own Kubernetes Job, on `local`,
  `onprem`, `scaleway` and `ovhcloud`. Incremental models still need `trino`, and `spark` needs a
  project-code image built with it (ADR 0025, #1916, #1924, #1939, #1941, #1945).
- `spec.query.engine: duckdb` (experimental) answers people's SQL with a DuckDB pod per person instead
  of Trino, on the `slim` preset, on `local` and `onprem`, with GitHub sign-in and storage that vends
  credentials (ADR 0026, #888). Superset and OpenMetadata stay on Trino.
- A Slim stack on `local` or `onprem` deploys no Trino when neither engine is `trino` and `analytics`
  and `governance` are off on every stage. `spec.jobs.size` then sets how many Dagster runs go at once
  (#2038, #2040).
- `spec.platform.version` names the olf release a profile deploys with, as a line (`"0.9"`) or one
  release. `olf infra deploy`, `plan` and `destroy` refuse another olf; `olf init` writes it (#1985).
- `spec.provider.account` names the Scaleway project (`project_id`) or the OVHcloud one (`service`).
  `deploy`, `plan` and `destroy` refuse when the shell's variable names another (#1978).
- `spec.provider.tags` puts your tags on the cloud resources that take them. OVHcloud takes none (#2015).
- `spec.cluster.kubernetes_version` picks the cloud cluster's Kubernetes minor version, and
  `spec.cluster.api_access_cidrs` the addresses that may reach its API (#2016, #2022).
- `spec.access.portal.enabled: false` leaves the portal out (#1980, #2004).
- `olf profile resolve`, `olf infra deploy` and `olf infra plan` list the developer-only environment
  variables that are set and change what is deployed (#1981).
- `GET /api/v1/file-capabilities` answers `object_store`, the store behind the stage's buckets, so
  the Portal's Files page can name Scaleway, OVHcloud or your own S3 store instead of SeaweedFS.
  Apply the platform to take effect.
- `spec.maintenance.engine` chooses what maintains the Silver and Gold tables: `bergman`, a small
  program ([Bergman](https://github.com/hupe1980/bergman) 0.7.0) inside the job's own pod, or `trino`,
  the Trino the stack already runs. `bergman` is the default on `local`, `onprem`, `scaleway` and
  `ovhcloud`. `aws` and `azure` take only `trino`, and a stack without Trino only `bergman`. The
  project-code image now carries Bergman (about 93 MiB) (#173).
- `spec.maintenance.silver` and `spec.maintenance.gold` set `older_than_days`, `retain_last`,
  `orphan_delay_days` and `compact` for each layer. The weekly schedule and `olf infra maintenance run`
  use them, and the profile refuses less than 7 days or 10 snapshots. Without them nothing changes (#2177).
- With `bergman`, `iceberg_maintenance` merges the manifests of a table that has at least 10 small ones.
  Gold on Polars gained one with every build, which nothing removed. The `trino` engine does not merge
  them (#2174).
- `iceberg_maintenance` takes `compact` (default `false`): it first rewrites small files of the
  Silver and Gold tables (#173).
- `olf infra storage report --stage <stage>` reports bytes, objects, file-size ranges and unfinished
  uploads of a stage's Bronze, Silver, Gold and ops storage, listed by the stage's own identity (#2159).
- With SeaweedFS (`local`, `onprem`), a daily CronJob, `seaweedfs-upload-cleanup`, removes multipart
  uploads left unfinished for 7 days, which a killed writer otherwise leaves in the bucket for good.
  On your own S3 store, `olf infra doctor` now names the rule to set. Apply the platform to take effect (#2156).
- A published `scaleway` or `ovhcloud` stack deploys the platform API at `/api`, validating every
  token against its issuer, so `olf runs list` and the Portal's run views work for a signed-in
  person. `olf query` there is still not served. Apply the platform to take effect; a published
  deploy now needs the platform API image, like a forwarded one (#2008).
- With `spec.query.engine: duckdb` (experimental), `olf query` runs through the Platform API: it
  only reads, names tables `lake.<schema>.<table>`, and Ctrl-C cancels the query (#1997). A query
  is stopped 15 minutes after it started, with an error that says so (#888).
- `olf infra e2e run --group <name>` (repeatable) runs one part of the full suite after the product
  pipelines: `data`, `access`, `recovery`, `governance`, `analytics`, `observability`, `logs`,
  `query`, `isolation` or `measurements`. The `groups` input of `local-full-e2e.yml` passes it to
  the DEV suite.
- A nightly and on-demand workflow, `e2e-scenarios.yml`, deploys each scenario of
  `.github/e2e-scenarios.yaml` on its own kind cluster and runs only its part of the e2e suite. The
  scenarios build the data with each compute engine and query it with each query engine, and cover
  access and recovery, governance, observability, and the promotion from DEV to PROD. Weekly ones
  run the slow drills: logs, measurements, image pull, stage removal, and backup and restore. A
  pull request runs at most two of the nightly ones, picked from the files it changes.
- `spec.provider.account` names the Azure resource group (`resource_group`, and
  `create_resource_group`, default `false`), and `AZURE_NODE_VM_SIZE` sets the node
  VM size, so neither needs a tfvars file. `olf infra deploy`, `plan` and `destroy`
  refuse when no group is named, when the profile and tfvars name different ones, or
  when no VM size is set; a `create_resource_group` that disagrees with the
  foundation state is refused too. A missing default `sandbox.tfvars` is no longer
  an error (#1933).
- `olf jobs usage <job>` shows the peak memory and CPU per part of a job's latest
  successful run (or of `--run`), and suggests the smallest `jobs.yml` size that
  holds its memory with 20% headroom. It changes nothing (#1944).
- `GET /api/v1/stages/{stage}/runs/{run_id}/usage` answers, for one run, each
  part's peak memory and CPU beside its request and limit, from the metrics
  backend, so a job can be sized from what it used (`olf jobs usage` reads it).
  Peaks come from samples every 30 s, so a short spike can be missed. This
  changes ADR 0024, D4.
- kube-state-metrics keeps the `dagster/run-id` and `dagster/op` pod labels on
  `kube_pod_labels`, and the pod resource requests and limits, so a job can be
  sized from what it used (#1944). This changes
  ADR 0024, D3 and D14. Apply the platform to take effect.
- The optional `lakehouse_code/jobs.yml` sizes each Dagster job, per stage if
  need be: a product's `<product>_pipeline`, and
  `iceberg_maintenance`. A job takes `small`, `medium` or `large`, and can then set
  the CPU and memory of its run pod, its Floe Jobs and, with an engine that
  computes in the dbt step, that step's pod. A job it does not list keeps
  `spec.jobs.size`, which still sets every job's time limits (#1944).
- A run that fails because a pod was OOMKilled says which pod, on which stage,
  and the `jobs.yml` setting to raise. The failed step says it for a Floe Job
  or a step with its own pod, and the platform API's run failure for the run
  pod (#1944).
- On `scaleway` and `ovhcloud`, activation refuses a job size that no node of
  the pool can hold, and names the job, stage, part and the setting to lower.
  Such a pod would stay Pending with no error. The check compares each part's
  request with the allocatable CPU and memory of the live nodes, as if the
  node were empty (#1944).

### Changed

- OpenMetadata 1.13.6 → 2.1.2, server and ingestion. The publisher suspends OpenMetadata's glossary
  approval workflow, because Git declares each term's status (ADR 0007, #1946).
- OpenMetadata reads tables and columns from Polaris instead of through Trino. `aws` still uses Trino,
  and so does the profiler (#1913).
- The project revision contract is version 2. Revisions of version 1 still run, except with `polars`,
  `duckdb` or `spark` on a store without STS, which activation refuses (#1945).
- **The next deploy on `scaleway` and `aws` starts deleting data.** Every bucket gets lifecycle
  rules, which also reach objects already stored:
  - Archived pod logs older than `spec.observability.logs.archive.retention_days` (default 30) are
    deleted (a disabled stage's logs stay): the collector's prefixes on `scaleway`,
    `activations/<stage>/logs/k8s/` on `aws`.
    Raise the value before deploying to keep them.
  - On `scaleway`, alert history (`alerts/history/`) older than 30 days is deleted.
  - On `aws`, object versions overwritten or deleted more than 30 days ago are deleted, on every
    bucket, with the delete markers left behind.
  - Multipart uploads unfinished after 7 days are aborted.

  olf now owns each bucket's lifecycle configuration there, so a rule set by hand is removed. The
  provider contract reports `logs.archive.retention_supported: true` on both, and the platform API
  on `scaleway` states the retention. `azure` is unchanged (#2157).
- **The next deploy on `ovhcloud` starts deleting data too.** Its buckets get the same rules as on
  `scaleway`: archived pod logs older than `retention_days`, alert history older than 30 days and
  uploads unfinished after 7 days are deleted, objects already stored included, and a rule set by
  hand is removed. Raise `retention_days` before deploying to keep the logs. If OVHcloud refuses
  the rules, the deploy only warns. The contract keeps `retention_supported: false` until a live
  stack has shown them (#2158).
- `spec.compute.engine: polars`, `duckdb` and `spark` are no longer
  experimental, and `olf profile validate` no longer prints a notice for them.
  Each builds Gold on `local`, `onprem` (SeaweedFS or your own S3 store), `scaleway`
  and `ovhcloud` (ADR 0025).
- The project-code image and `olf` use floe-python 1.7.0 and dagster-floe
  0.14.0 (from 1.3.0 and 0.10.0). dagster-floe 0.13 can size a Floe Job by the
  Dagster job that launches it (`job_resources`), which per-job sizing needs.
- SeaweedFS 4.54 → 4.59 (image and Helm chart) and Traefik v3.7.19 → v3.7.23 (chart stays 41.6.1),
  which clear the Alpine findings waived in #1569. The Traefik image keeps a waiver for a newer one,
  CVE-2026-124747 in BusyBox. Apply the platform to take effect.
- The portal is 0.7.12. Its sidebar lists Queries, Files and Monitoring only when the
  Platform API says the deployment provides them, so Slim shows Services, Queries
  and Files, and Monitoring appears once a metrics backend is configured
  (openlakeforge-portal#59). Its image no longer ships npm and upgrades its Alpine
  packages, which clears the 51 HIGH and CRITICAL findings an image scan reported on
  0.7.8 (openlakeforge-portal#61). On a stack with `spec.query.engine: duckdb`, the
  Queries page shows DuckDB, asks for `lake.<schema>.<table>` names, and starts your
  query pod when you begin to write SQL (openlakeforge-portal#63). The SQL suggestions
  on that page are readable again (openlakeforge-portal#65). The Files page names the
  deployment's object store instead of always SeaweedFS (openlakeforge-portal#67).
- One Dagster job, `iceberg_maintenance`, replaces `silver_maintenance` and `gold_maintenance`.
  **If you had enabled either weekly schedule on `prod`, enable `iceberg_maintenance_weekly`**: a
  new schedule starts `STOPPED`. If your `jobs.yml` sizes either job, rename its entry to
  `iceberg_maintenance`: the old names are refused. Silver is no longer maintained by Floe; it now keeps
  unreferenced files for 7 days by default, not 3, and `retain_last` below 10 is refused for Gold too
  (ADR 0025, #173).
- `olf infra maintenance run` maintains both layers unless `--layer` names one. Its JSON report no
  longer has `layer` at the top level nor `snapshots_before` and `snapshots_after`; each table has
  its `layer`.
- `build_gold_maintenance_definitions` is deprecated and returns empty definitions:
  `build_maintenance_definitions` covers Gold.

### Fixed

- `olf query` and other clients no longer fail at random with `ChunkedEncodingError: Response ended
  prematurely` on Trino's routes. Traefik could cut Trino's answer to a new query short, a bug of Go's
  reverse proxy (golang/go#83619); it now buffers those routes. Apply the platform to take effect
  (#1366).
- A log collector killed while it was logging no longer loses the lines it held in memory, and it
  catches up after the store stops answering instead of dropping lines, as long as the outage fits its
  spool: 512 MB per stage by default, beyond which data is discarded (ADR 0022, #2152).
- A redeploy rolls the active revision out again when Helm marks its release `failed`. It was skipped
  as healthy (#2145).
- `olf infra secrets rotate dex-client-perimeter` plans before it deletes the Secret, so a refused
  plan no longer leaves the stack without one (#2122).
- `olf infra project status` reports `drifted`, and a redeploy rolls out again, when a code location's
  Deployment is gone or runs another image than the release installed, for example after
  `kubectl set image`.
- On `onprem` with `spec.access`, Traefik runs on the node your `base_domain` points at. It ran on
  any worker, so the address to put in DNS was only known after a first deploy that failed. The next
  deploy may move Traefik to that node. A domain that leads to no node, such as a load balancer,
  keeps the old placement.
- On `onprem`, `olf infra deploy` in a terminal no longer creates a new GitHub App on every run
  when the Secret already exists.
- On `scaleway` and `ovhcloud` with published access, the first `olf infra deploy` asks for the
  platform's public address before it stops for `olf infra github connect`, prints it and names the
  `sslip.io` domain that fits it. The address was only known after a deploy with a placeholder
  Secret and domain, which then failed at its last step. A deploy whose domain does not point at the
  address warns first.
- `log-archive.newest-object` no longer warns for a quiet stage, when every collector pod is shown running with no
  upload overdue. On Scaleway and OVHcloud the platform API now reads the collector's probe, which also turns on
  `log-archive.spool-age` and `log-archive.spool-size` there.
- `olf infra github connect` restarts Dex after it replaced the GitHub App's Secret. Dex kept
  the old credentials, so signing in led to a GitHub 404 until someone restarted it.
- `olf infra backup` works on `local` and `onprem` for a `full` deployment without
  `spec.access`. It asked for the platform API's Superset user, which only exists with
  published access.
- Each new deployment's local CA has its own name (`OpenLakeForge local CA <suffix>`), so a rebuilt
  deployment's CA is no longer confused with the one trusted before. A deployed CA keeps its name,
  `olf infra restore` brings the backed-up name back with it, and `olf infra access trust` uses the
  name as the NSS nickname (#2058).
- A failed read or write of the artifact store names the S3 error code and the
  endpoint. On `ovhcloud`, olf retries a refusal of the platform key
  (`InvalidAccessKeyId`, `SignatureDoesNotMatch`) for about two minutes before
  failing. On `ovhcloud`, `scaleway` and `onprem`, an empty S3 endpoint is now
  an error instead of a request to AWS (#1983).
- On `scaleway`, one governed stage can have alert receivers: its ops bucket policy
  now fits Scaleway's 10 statements. To make room, the quality reconciler's key can
  list all of its stage's object names in that bucket; what it reads and writes is
  unchanged. Two stages with receivers are still refused (#1947).
- On Polars, DuckDB and Spark, the dbt step of a job `jobs.yml` does not list now
  takes the `dbt` part of `spec.jobs.size`, not the run pod's resources (#1944).
- `olf infra deploy --phase artifacts` initialises the Terraform state backend, so it
  works from a machine that never deployed. It, `olf infra project build` and
  `olf infra project deploy` now stop when the platform contract cannot be read,
  before building an image, instead of using the default bucket names (#2057).
- The run pod of a job `jobs.yml` does not list now requests the `run` part of
  `spec.jobs.size`. It used to take the code server's 500m and 384Mi request,
  whatever the size (#1944).
- Upgrading a 0.8.0 stack no longer fails on the OpenMetadata chart with "Provider produced
  inconsistent result after apply": `olf` now passes the chart archive's version to the
  `openmetadata` and `superset` releases (#1982).
- The platform API answers 503, not 500, when the issuer's key set is not JSON or
  its discovery document is not an object.
- On `onprem`, a project that needs its image built but names no `spec.project.image.repository`
  is refused by `olf infra deploy` before anything changes, and fails `olf infra doctor`, instead
  of failing after the platform is applied (#2059).
- `olf infra maintenance run --layer gold` reports the expired snapshots and
  orphan files where Polaris catalogs Gold, and the orphan bytes with `--json`. It
  dropped them.
- `olf infra restore` no longer fails when the log collector ships a file into the ops bucket
  while it runs. Logs under `activations/<stage>/logs/v2/` and `platform/logs/v2/` that the
  backup does not hold are now kept (#2007).

### Security

- The log collector reads pods only in the namespaces it collects from, not in the whole cluster (#2032).
- `load_dlt_source` fails on a row with more than 16 lists directly inside one another. The image's
  `orjson`, which dlt writes rows with, can write past its buffer on such a row
  (CVE-2026-120506) and has no fixed release.
- The Python base of the project-code, platform API, query gateway and DuckDB query images, and
  the Redis image Superset uses, are repinned to rebuilds that carry the Debian fixes their scan
  waivers named. The versions stay at Python 3.12.16 and Redis 7.4.12. Superset's Redis pod
  restarts once on the next `olf infra deploy`.

### Migration notes

- **Before you deploy on `scaleway`, `ovhcloud` or `aws`, decide how long to keep logs.** The deploy sets
  lifecycle rules that delete archived pod logs older than
  `spec.observability.logs.archive.retention_days` (default 30), objects already stored included. Raise
  it first to keep more. Rules set by hand on these buckets are replaced.
- With governance on, the deploy moves OpenMetadata's database to 2.1, and going back to 1.13 on it is not
  tested. On `local`, `onprem`, `scaleway` and `ovhcloud`, run `olf infra backup` first, with the `olf` you
  deployed with: a backup restores onto the same release. The command does not cover `aws` and `azure`.
- If you enabled `silver_maintenance` or `gold_maintenance`'s weekly schedule, enable
  `iceberg_maintenance_weekly` after the upgrade: it starts `STOPPED`.
- Run `olf infra deploy` on each existing stage. The project-code image now has floe-python 1.7.0,
  dagster-floe 0.14.0 and Bergman: rebuild and redeploy the project revision to pick them up.
- On `onprem` with `spec.access`, the deploy may move Traefik to the node your `base_domain` points at.
  Check that the DNS record names the node you want before you deploy.
- On `aws` and `azure`, move your Terraform variables files into the profile: olf refuses them now and
  names each field. `spec.cluster.api_access_cidrs` is required on both, and
  `spec.provider.account.resource_group` on `azure`.
- Scripts that pass `--namespace` to the commands listed under Removed must drop it, and those that read
  the JSON report of `olf infra maintenance run` must read `layer` on each table.

## [0.8.0] - 2026-12-17

The first 0.8 release that is not a pre-release: PyPI and GitHub publish it as
a normal release. The project stays in the Beta lifecycle stage. It brings the
on-prem and glossary fixes found by the live runs after `0.8.0-beta.2`.

### Changed

- The release tooling accepts a final `<x.y.z>` version beside
  `<x.y.z>-alpha.<n>` and `<x.y.z>-beta.<n>`, and publishes it as a normal
  GitHub release instead of a pre-release.

- Scaleway and OVHcloud accept governance on several stages: the one shared
  OpenMetadata catalogues each of them, as on `local`. The deploy used to
  refuse a second one. A stage that turns governance off also loses its hourly
  crawl beside the shared Trino (#1906).

### Fixed

- On-prem with your own S3 store, a deploy that stopped before the OpenMetadata
  bootstrap can be rerun. Each rerun used to wait for Trino and Dagster pods
  whose Secrets only the bootstraps write, and stopped there (#1911).
- On-prem, OpenMetadata's and Superset's own sign-in reach the issuer from any
  node. With Traefik on a worker node and OpenMetadata on another one, the
  network policy refused the connection and OpenMetadata's sign-in stayed off
  (#1918).
- A glossary term declared `Draft` stays Draft after a deploy from a new
  commit. OpenMetadata's approval workflow approved it during the deploy, and
  only the next deploy set it back (#1921).

## [0.8.0-beta.2] - 2026-12-16

OVHcloud and on-prem K3s join Scaleway and `local` as supported targets, and
backup and restore cover both clouds. The rest is fixes from live runs on
OVHcloud, Scaleway and K3s.

### Added

- `SCW_ROOT_VOLUME_GB` sets the root disk of the Scaleway nodes. Unset keeps
  Kapsule's default and leaves an existing pool alone; changing it replaces the
  node pool. The disk rule in the deployment-profile reference now follows a
  measured run: about three times the Parquet being loaded at once on a node
  (#1845).

### Changed

- `olf infra backup` and `restore` cover Scaleway and OVHcloud. Their
  PostgreSQL and Polaris run in the cluster under the local root's names, so
  nothing backed them up before; the buckets are copied with the platform
  identity's key. Proven live on OVHcloud: back up, destroy, rebuild,
  restore. `olf infra e2e durability` checks both clouds too (#1871).
- OVHcloud is supported: the beta promise covers it, and `olf profile validate`
  no longer prints a preview notice for it. The published `v0.8.0-beta.1`
  passed deploy, the full e2e, a role-sync team change and destroy in `GRA11`
  with the Full preset (2026-12-14). The Dex perimeter drills run on local kind
  only (#1643).
- On-prem K3s is supported: the beta promise covers it with `local` and
  `scaleway`, and `olf profile validate` no longer prints a preview notice for
  it. Deploy, query and destroy passed on three real K3s VMs with Longhorn and
  the Slim preset, and an RKE2 smoke test passed (#804). The guides record
  what was tested and the node-loss drill, and there is still no high
  availability (#803).
- `olf init` no longer requires Docker, so an on-prem operator host without it
  can run it. The local `olf infra deploy` and `olf infra doctor` still check
  (#1831). On a project that already has files, it now points to
  `olf infra deploy` (#1832).
- On kind, each kubelet serves a certificate signed by the cluster CA and
  Prometheus verifies it. On-prem still skips that check (#1409).
- The Polaris token lifetime follows `spec.jobs.size`: one hour at `small`, as
  before, 6 hours at `medium` and 18 hours at `large`. A Gold statement longer
  than an hour was refused at commit (#1839).
- On-prem warns when `local-path` storage backs a cluster with more than one
  node, because each volume then stays on one node (#803).

### Fixed

- **OpenMetadata sign-in:** a person first seen through the portal or the CLI
  was registered with an email OpenMetadata's own login does not accept, and
  that login answered "Account already exists". They now get the email it
  expects, and `olf infra deploy` repairs the accounts already affected; see
  the migration notes (#1397).
- **On-prem:**
  - On K3s with several servers, an API server on another node can reach
    cert-manager's webhook; a deploy with `spec.access` used to fail at random
    (#1890).
  - The catalog crawl's Polaris token request and the OpenMetadata role sync
    retry a connection refused while a new pod's network rules are applied
    (#1880).
  - With your own S3 store, a deploy no longer restarts the platform API and the
    log collector each time (#1897).
- **OVHcloud:**
  - `olf infra destroy` deletes the cluster's private network (#1834), skips a
    bucket that is already gone, and stops before removing the platform when
    buckets or users remain and the key to delete them is missing (#1838).
  - A node pool the API created but Terraform did not record is adopted instead
    of failing the next deploy (#1885).
- **Scaleway and OVHcloud:**
  - `olf infra destroy` resumes after a foundation destroy that stopped partway
    (#1886).
  - `olf openmetadata quality-sync` and `olf project revision inspect|verify`
    reach the provider's object store without `--via` (#1863).
  - The Terraform state-bucket client retries a transient S3 error (#1864).
  - `olf infra backup` no longer fails on a stage with Superset. It asked for
    the Secrets of a platform API user that only `local` and on-prem create.
- `olf` never uses another process's listener on a fixed port-forward port: it
  could send a command to a different cluster. It now stops and names the port
  and the variable that chooses another (#1884).
- A port-forward that still listens but carries nothing is relaunched (#1840).
- With an installed `olf`, deploys by operators with different `OLF_HOME`s no
  longer upgrade every Helm release each time (#1896).
- A deploy rebuilds OpenMetadata's search index when the data products are
  missing from it, as after a node restart (#1888).
- A quality result that waits for its table to be registered in OpenMetadata is
  retried on every pass, without backoff and without using up an attempt
  (#1862).

### Security

- The project-code image upgrades `cryptography` to 51.0.1, `pyOpenSSL` to
  26.5.1, `gitpython` to 3.2.1, `urllib3` to 2.8.1, `filelock` to 4.6.1,
  `oauthlib` to 4.0.1, `graphql-core` to 3.2.14 and `msgpack` to 1.2.4, which
  clears their known vulnerabilities (#1878).
- AWS: the RDS security group no longer allows any outbound traffic. Validated
  with `terraform validate` only, not applied on AWS (#1878).

### Migration notes

- Run `olf infra deploy` on each existing stage. It brings the network policy,
  Polaris token lifetime and OpenMetadata changes above.
- `local`: that deploy restarts the kubelet once on each kind node, to turn on
  CA-signed serving certificates. The cluster and its data stay.
- With an installed `olf` on `local` or `onprem`, the first deploy updates every
  Helm release once, because the recorded chart path changes (#1896).
- With GitHub sign-in, that deploy deletes and recreates the OpenMetadata
  accounts registered with the wrong email. Roles, teams, display name,
  description and time zone are kept. An account that owns or follows assets,
  or has a domain, persona or profile, is not touched: the deploy warns and
  names it, and an administrator must fix it by hand.
- At `spec.jobs.size` `medium` or `large`, every Polaris token of the
  deployment now lives 6 or 18 hours instead of one.
- The project-code image changed: rebuild and redeploy the project revision
  (`olf infra deploy`) to pick up the upgraded packages.
- If `olf` now stops because a port-forward port is in use, stop the process
  that holds it or set the `*_LOCAL_PORT` variable the error names.

## [0.8.0-beta.1] - 2026-12-12

The 0.8 line opens with Scaleway as a supported deployment target, next to
`local`, and previews of OVHcloud and of an existing on-prem K3s cluster.

### Added

- **Scaleway** (`spec.provider.type: scaleway`): a Kapsule foundation, Scaleway
  Object Storage in keyed mode (no STS, ADR 0019 D4) with keys minted in the
  cluster, the in-cluster Polaris, PostgreSQL and Trino, published access with
  Traefik on a LoadBalancer, ACME (HTTP-01, or DNS-01 through Cloudflare) and
  GitHub sign-in, default-deny NetworkPolicies, the node log collector and
  Prometheus. `olf infra auth status`, `doctor`, `e2e run --env scaleway` and
  `olf infra github connect` cover it. See
  [Deploy to Scaleway](docs/guides/cloud/deploy-to-scaleway.md).
- **OVHcloud** (`ovhcloud`, preview): the same platform on Managed Kubernetes
  (MKS) and OVHcloud Object Storage. See
  [Deploy to OVHcloud](docs/guides/cloud/deploy-to-ovhcloud.md).
- **On-prem** (`onprem`, preview): deploy onto an existing K3s cluster, with
  the project image pulled from your registry, Pod Security `restricted` on
  OLF's namespaces, a StorageClass of your choice, and SeaweedFS or your own
  S3-compatible store. `olf infra destroy` removes only what OLF created. A
  local k3d lab (`tools/lab/onprem-k3d`) reproduces it for development.
- **Remote Terraform state:** Scaleway and OVHcloud keep it in a versioned
  bucket of the provider's Object Storage with S3-native locking. Onprem keeps
  it locally unless `spec.state` selects a Kubernetes Secret with a Lease or
  your S3-compatible store. `olf infra state init|status` manage it;
  `export|restore` are onprem only, and also move local state to a remote
  backend.
- `olf infra destroy` on Scaleway and OVHcloud counts the objects in the data
  and ops buckets and asks before deleting them; `--empty-buckets` answers yes.
  The state bucket is never touched.
- `spec.query.size` (and `stages.<stage>.query.size`) accepts `medium` and
  `large` on `local`, `onprem`, `scaleway` and `ovhcloud`: one coordinator
  with an 8G or 16G heap instead of 2G, and a run queue of 4 or 6. Scaleway
  and OVHcloud size their one shared Trino from the largest enabled stage, and
  their node pool follows `query.size` (`release/node-sizes.yaml`).
  `aws` and `azure` still accept only `small`. Workers stay with #324.
- `spec.jobs.size` (`small`, `medium`, `large`) sizes every stage's Dagster run
  limit, run pods (dlt, dbt) and Floe Jobs from `release/job-sizes.yaml`. The
  larger sizes are not measured yet: `large`, aimed at about 1 TB, gives each Floe Job
  16 GiB requested, 24 GiB limit and an 18 h deadline, and runs 24 h. `small`
  keeps today's values and changes nothing on a running stack. `aws` and
  `azure` still accept only `small`.
- A generic S3-compatible storage contract, selected by `local` against
  SeaweedFS, and a keyed storage mode in which Trino reads with the stage's
  key where the store has no STS.

### Changed

- Scaleway is supported: the beta promise covers it with `local`, and
  `olf profile validate` no longer prints a preview notice for it. It is
  validated on DEV with the Slim preset (deploy, full e2e and destroy in
  `nl-ams`, 2026-12-11); the deploy guide lists monthly costs per size (#1628).
- The project-code image and `olf` pin `floe-python` 1.3.0 and `dagster-floe`
  0.10.0 (from 0.10.2 and 0.6.1). The Floe profile sets
  `lineage.allow_plain_http_api_key: true`, since Floe 1.2 and later drop the
  lineage key over `http://` otherwise and OpenMetadata's in-cluster URL is
  plain http. dagster-floe 0.9 and later create a Secret
  `<job>-profile` for each Floe Job, so the Dagster module grants the `dagster`
  service account `create` on Secrets in its stage namespace; an existing
  stage needs `olf infra deploy` to receive it. Each Silver table now carries
  twelve Floe asset checks instead of five.

- **Breaking:** `spec.provider.region` is required for every cloud provider,
  `aws` and `azure` included (#1688).
- The node log collector runs in its own namespace, `olf-log-collector`, so
  `olf-system` no longer needs a privileged Pod Security level.
- The platform API image deployed on onprem, Scaleway and OVHcloud is the one
  the release catalog pins. `PLATFORM_API_IMAGE` deploys another existing
  image instead; `BUILD_PLATFORM_API_IMAGE=true` builds one from the checkout
  on kind only, and onprem refuses it.

### Fixed

- Polaris waits 90 s before its first liveness check, so a JVM that starts
  slowly on a busy node is no longer restarted before it listens (#1820).
- The Dagster code server's readiness probe asks its gRPC health service with
  grpc alone instead of importing Dagster on every check, and the code server
  requests 500m CPU and 384Mi; under load the old probe timed out and dropped
  it from its Service (#1778).
- Ctrl-C stops `olf infra deploy` cleanly by forwarding SIGINT to Terraform
  (#1803).
- Superset starts with the OIDC config override (#1812).
- `olf` hints at a source-tree deployment when the installed `olf` refuses a
  project, and keeps `--cluster-name` in the rerun hints of an unreachable
  cluster.

### Migration notes

- Add `region` under `spec.provider` to an `aws` or `azure` profile that has
  none; `olf profile validate` names it.
- Run `olf infra deploy` on each existing stage: the `dagster` service account
  gets `create` on Secrets for dagster-floe's per-Job profile Secret, the log
  collector moves to `olf-log-collector` (log lines from the move's seconds may
  be missing from the archive), and the code server's probe and requests change.
- The project-code image now pins `floe-python` 1.3.0 and `dagster-floe` 0.10.0:
  rebuild and redeploy the project revision (`olf infra deploy`) to pick them up.

## [0.7.5-beta.2] - 2026-12-03

### Changed

- Azure: the AKS foundation runs Calico, so NetworkPolicies are enforced, and
  requires `api_server_authorized_ip_ranges`, the addresses allowed to reach
  the API server, which was open to every address (#1527).
- AWS: the EKS foundation turns on the API's private endpoint, so nodes reach
  it inside the VPC, and requires `public_access_cidrs` instead of defaulting
  the public endpoint to `0.0.0.0/0`. Kubernetes Secrets are envelope-encrypted
  with a new KMS key (#1526).
- **Breaking:** the minimum Terraform version is now 1.11.0 (was 1.10.0). The foundation test files use
  `override_during` in `mock_provider` blocks, which Terraform 1.11.0 added (#1539, #1541). `olf` runs its managed
  Terraform 1.16.4, so it is unaffected; only a self-run Terraform older than 1.11 must be upgraded.

### Migration notes

- Azure: add `api_server_authorized_ip_ranges = ["<your address>/32"]` to the
  file `AZURE_TFVARS_FILE` names before the next `olf infra deploy` or
  `olf infra destroy`, and include every address you run `olf` from: the
  apply locks any other address out of the API.
- Azure: `olf infra deploy` applies without asking, and the Calico change can
  replace the AKS cluster. azurerm adds Calico in place when the foundation
  state records no network policy, but destroys and recreates the cluster,
  with every workload and in-cluster database on it, when the state records
  any other value, `none` included. Run
  `olf infra plan --provider azure --phase foundation` first; if it shows the
  cluster being replaced, back up or redeploy from scratch instead.
- AWS: add `public_access_cidrs = ["<your address>/32"]` to the file
  `AWS_TFVARS_FILE` names (or the foundation's `sandbox.tfvars`) before the
  next `olf infra deploy` or `olf infra destroy`; the foundation refuses to
  plan without it. The next apply updates the cluster in place to add the
  private endpoint and Secrets encryption, which takes several minutes, and
  cannot be undone: EKS does not remove Secrets encryption from a cluster.
- Upgrade a self-run Terraform older than 1.11 to 1.11 or newer before running `terraform` against the foundation
  roots yourself; `olf` runs its managed Terraform and needs no action.
- A local deploy that recovered from lost Terraform state on its own now needs `--allow-platform-reset` to do
  so, and that reset still deletes the platform's data.

### Fixed

- A Dagster chart sidecar that is not valid UTF-8 is now a cache miss, and the chart is rebuilt. It used to raise
  `UnicodeDecodeError`, failing chart preparation on every retry until the file was deleted by hand (#1595).
- `olf` no longer reads a `kubectl get` that fails (an unreachable, forbidden or timed-out API server) as "the object is
  absent". Polaris bootstrap used to rotate the credentials of a principal whose Secret it could not read, and the
  stage-isolation e2e dropped a sibling stage from its probes and still passed; both now stop with an error (#1550).
- A project activation that fails after its Helm upgrade no longer uninstalls a release that was serving when the
  stage has no `ACTIVE.json`: it rolls that release back to its own Helm revision, which restores the chart, values
  and manifests it ran. A `helm status` that fails for any reason other than `release: not found` now refuses the
  upgrade before anything changes, instead of reading as "no release" and uninstalling on failure (#1522, #1596).
- `olf infra deploy` from a checkout now verifies each Helm chart against the sha256 pinned in
  `release/component-catalog.yaml`, on a cache hit and after a download, as an installed distribution already did.
  Only a `<CHART>_CHART_PACKAGE_PATH` override skips the check: it names the operator's own archive, which `olf`
  uses as given and never downloads into, so a missing or unreadable file there now fails the deploy naming the
  variable, and takes no cache lock, so it works from a read-only mount. A `<CHART>_CHART_VERSION` override that is
  not the catalog's version now fails the check, on a cache hit too (#1524, #1568). The
  cached Dagster chart records the upstream digest it was built from and is rebuilt when the pin changes, so a
  Dagster chart cached by an earlier run is downloaded again once.
- The OpenMetadata server image is pinned by digest and recorded in the
  component catalog as `openmetadata_server`, so `olf check components` and
  the catalog-image scan cover it; the server, its trust-store init container
  and the kind prefetch all run that one reference (#1528).
- A Dagster reply that is not JSON, such as the HTML page a restarting
  webserver or its proxy answers with, no longer stops the alert evaluator: that
  stage counts as unreadable and every other stage is still evaluated. The
  platform API's job and run reads answer 502 for it instead of 500 (#1519).
  A run lookup by tag that lists a run without a usable id, or a reply with empty
  `data`, is treated as unconfirmed or transient rather than a success.
- The alert evaluator gives each stage 40 seconds to read its Dagster jobs,
  schedules and runs; a stage that takes longer counts as unreadable, so a slow
  Dagster can no longer keep the evaluator past its CronJob deadline before it
  saves its state (#1543).
- The cloud foundation destroy guard fails closed: it proceeds to `terraform destroy` only when kubectl reports the
  server `NotFound` for the platform namespace. A timeout, an auth error, a missing credential helper or an
  unreachable API server now stops with an error and a pointer to `--force`. The local guard's namespace reads are
  not time-bounded (#1556, #1539, #1541).
- The project-code image bumps `semver` to 3.1.3 (via `dlt`) for CVE-2026-140095 (#1558 bumped it only in
  `tools/olf/uv.lock`).
- `olf` no longer hangs on an API server that stops answering: each `kubectl get` it runs carries
  `--request-timeout=60s`, and its `helm status`, `helm get values` and `helm list` calls stop after 120 seconds
  with an error (#1523). Applies, waits, rollouts, port-forwards and Helm installs keep their own timeouts.
- `SupersetClient` no longer defaults to the `admin`/`admin` credential: a
  caller must pass both the username and the password (#1536).
- `GET /api/v1/stages/{stage}/health/pipelines` reports as `last_success` the
  successful run that completed last, as the `latest_success` signal and SLA
  compliance already did, rather than the newest-created one; with overlapping
  runs the two disagreed (#1533).
- Superset's web, worker and init pods run as the image's `superset` user
  (uid 1000) instead of root, and its Redis requires a password, generated
  in-cluster into `superset-credentials` (`redis-password`). Redis was open to
  every pod on AWS and Azure, whose roots render no NetworkPolicy (#1529).
- The demo's `mart_customer_health_score` is one row per account again when an
  account holds several subscriptions: subscriptions are rolled up first (the
  latest one's status, the summed MRR of active, trialing and past-due ones,
  the past-due penalty when any is past due), and an account with no
  subscription keeps its row. `mart_churn_risk_by_segment` no longer counts
  such an account's ARR once per subscription (#1535).
- A GitHub Discussions receiver retries a GraphQL error that has no type or a
  type other than `FORBIDDEN` or `NOT_FOUND`, instead of dropping the
  notification as rejected after one attempt (#1531).
- AWS: the shared Trino role's Glue access is limited to the stage databases
  and tables (`database/lakehouse_<stage>_*`, `table/lakehouse_<stage>_*/*`)
  instead of every Glue resource in the account, and OpenMetadata moves to its
  own read-only role; the OpenMetadata Fernet-key Job loses its unused Pod
  Identity association (#1518).
- `olf infra deploy` and `olf infra platform apply` on the local provider no longer delete the platform when they
  cannot see its Terraform state. A platform running in the cluster that the state does not hold (deployed from
  another checkout or worktree, from an installed distribution instead of a checkout or the reverse, or after
  `git clean -fdx` removed the state file) used to be reset without asking: every owned namespace was deleted,
  PersistentVolumeClaims included. The deploy now stops, names the state path and explains the causes; the new
  `--allow-platform-reset` option accepts the reset. A state Terraform cannot read stops the deploy too, instead
  of reading as empty (#1520).

## [0.7.5-beta.1] - 2026-11-29

This beta is "Business Governance". A project now declares, in Git next to its
dbt models, who owns each domain and product, its classification and lifecycle,
its business glossary, its metrics as Apache Ossie semantic models, and its
freshness SLA. `olf infra deploy` publishes all of it to OpenMetadata natively,
owns only the fields it wrote, and writes nothing on a repeat deploy. The
platform API and `olf` serve that context back to people and agents with
`olf glossary`, `olf metric` and `olf product context`, together with what
OpenMetadata holds and what was observed: profile statistics and SLA compliance.
A breached SLA opens an alert. The demo Gold layer is remodelled as a star
schema: a `sales_core` product of facts and conformed dimensions, a fiscal
calendar, and marts built on them.

### Added

- Governance fields on the v1beta2 descriptor: a domain's and product's `owner`,
  `experts` and `reviewers`, `tier`, `lifecycle`, `classification` and type; a
  product inherits its domain's people unless it sets its own (#918, #1469).
  `olf infra deploy` publishes them to OpenMetadata's native owners, experts,
  reviewers, domain type, tier and classification tags. OpenMetadata 1.13.6
  cannot write `lifecycleStage`, so the lifecycle is kept in the `olfLifecycle`
  extension (#1476). Outside the local demo, OLF never creates OpenMetadata
  users or teams: a deploy that names one that does not exist fails and names
  it. On the `local` provider, the demo's users and teams are created first
  (see below).
- OLF ownership markers and patch-only writes: a deploy changes only the fields
  OLF owns, keeps what a person edited elsewhere, and a repeat deploy at the same
  revision writes nothing. A read-only drift report lists what differs from Git
  without writing, and after a deploy the classification tags are read back and
  any drift is reported (#55, #1471, #1472, #1495).
- Business glossaries in `lakehouse_code/glossaries/*.yml`: terms with display
  names, synonyms, related terms and an approval status, linked to dbt columns
  through `meta.openlakeforge.glossaryTerms`. `olf check contracts` validates
  them offline, and a deploy publishes the glossaries, terms and links (#919,
  #1473, #1478).
- Apache Ossie 0.1.1 (osi-0.1.1-rc1, vendored with provenance) semantic models
  in `lakehouse_code/semantic/<product>/*.ossie.yaml`. They are validated
  offline against the dbt models, including that each declared relationship is
  proved by a dbt `relationships` test. A deploy publishes the metrics with
  their expression, `ai_context`, owners and glossary terms, metric lineage, and
  primary and foreign key constraints on the tables (#920, #1474, #1481). The
  models are frozen in the project revision (#1486).
- Product dependencies (`consumesFrom`, from the cross-product refs) and each
  Gold model's role (Fact, Dimension, Mart) are published to OpenMetadata
  (#57, #1482), and the Trino crawl refreshes table and column descriptions from
  dbt (#1480).
- A per-product profiling policy and a profiler Job per governed stage that
  profiles the tables the policy selects; statistics that a product's
  classification does not allow (minimum, maximum, mean) are not served (#1465,
  #1484, #1485).
- Declarative product freshness SLAs in `governance.yml` (`maximum_age`,
  `ready_by`, schedule, grace period, minimum quality score), published to the
  data product (#921, #1483). Observed compliance (`compliant`, `breached` with
  its cause, `unknown`, `not_applicable`) is evaluated across product
  dependencies (#1488) and served at `GET /api/v1/stages/{stage}/sla` (#1491).
- An `sla` condition in `alerts.yml` opens a critical `sla_breach` incident when a product's declared `sla` is
  observed breached, naming the cause (`max_age_exceeded`, `run_missed`, `ready_by_missed`, `quality_below_minimum`,
  or `upstream:<product>`) (#921). An `unknown` observation opens nothing and holds an open incident; a stopped
  schedule closes it silently.
- A product can `ref()` another product's `access: public` Gold model (#1464). Its job reads the
  model without rebuilding it and fails before dbt starts if the owner has never built it or is running.
  `olf check contracts` reports the product dependencies and the inventory exports them.
- Governed context for people and agents: `olf glossary search|show`,
  `olf metric list|show` and `olf product context`, backed by new platform API
  routes. Each answer has a `declared` section (Git, from the revision the stage
  runs), a `published` section (what OpenMetadata holds for that item) and an
  `observed` section (profile statistics and SLA compliance), each with its own
  state (#922, #1487, #1489, #1490, #1493). The `exploring-openlakeforge` agent
  skill reads them before writing SQL.
- The demo `governance.yml` declares Group-team owners, experts and reviewers.
  On the `local` provider only, `olf infra deploy` creates the demo users and
  teams in `lakehouse_code/local-demo-teams.yml` before the governance deploy,
  reading before it writes (#1499).
- The demo semantic layer declares the company's business rules: ten glossary
  terms (fiscal quarter, bookings, promotion cost, average order value, gross
  margin percent, discount rate, sales region, repeat customer, net promoter
  score, ARR at risk), five more `sales_core` metrics, a `customer_health` model
  with `net_promoter_score` and `arr_at_risk`, and `sales_core.dim_date`, a
  fiscal calendar (FY2024 to FY2030, the fiscal year starting on 1 February)
  joined to `fct_order_lines.order_date` (#1500).

### Changed

- `governance.yml` no longer accepts `status` on domains and products; use
  `lifecycle` on products (#918). `olf project migrate` rewrites it, in
  `v1beta1` and `v1beta2` files: dropped on domains, `lifecycle` on products
  (`planned` becomes `DEVELOPMENT`); a status with no lifecycle equivalent is
  refused.
- The demo Gold layer is a star schema: a new `sales_core` product holds the
  order-line fact and the conformed account, channel, product and promotion
  dimensions, with `persist_docs` (#1464, #1468).
- `customer_health` gets `fct_support_tickets`, `fct_nps_responses` and `fct_subscriptions` (one row per Silver
  record, keyed, `account_id` tested against `sales_core.dim_account`), and its marts read them and
  `dim_account` with the same names, columns and types (#1464). Account attributes now come from `sales_core`, so
  `customer_health` needs `sales_core` built first. `monthly_recurring_revenue` is summed from `decimal(18,2)`.
- `inventory_reliability` gets `dim_warehouse`, `dim_supplier`, `fct_inventory_snapshots` (a periodic snapshot whose
  `on_hand_units` is semi-additive over time), `fct_purchase_order_receipts` (one row per purchase order, with its
  shipments summed) and `fct_stockout_events`, all keyed (#1464). Their `product_id` is tested against
  `sales_core.dim_product`, so `inventory_reliability` needs `sales_core` built first. Its marts read them with the
  same names, columns and types; an order shipped in parts now counts once in `mart_supplier_delivery_reliability`
  instead of once per shipment.
- The `order_revenue` marts read the `sales_core` fact and dimensions instead of Silver, with the same
  names, columns and types (#1464). `order_revenue` now loads no Silver of its own and needs `sales_core` built first.
  Money is summed from `decimal(18,2)` amounts and cast to `double`, so totals can differ from before in the last cent.
- A generic dbt test runs only in the job of the product that owns the model it is declared on, so a consumer's
  relationships or reconciliation test no longer makes the upstream product's job wait on the consumer.

### Fixed

- `mart_order_revenue_margin_by_product` counted order lines of every order status, while the other three
  `order_revenue` marts count fulfilled orders only. It now filters fulfilled orders too, so its `net_revenue`,
  `total_cost` and `gross_margin` fall for stacks that have unfulfilled orders (#1464). A new
  `net_revenue_matches_fact` test checks each mart's `net_revenue` total against `fct_order_lines`.

### Migration notes

From 0.7.0-beta.2, upgrade `olf`, run `olf project migrate`, then
`olf infra deploy`. `governance.yml` no longer accepts `status`, which
0.7.0-beta.2's `olf init` wrote on every domain and product: `olf project
migrate` drops it on domains and turns it into `lifecycle` on products
(`planned` becomes `DEVELOPMENT`). Every new descriptor field, glossary and
semantic model is optional: a project without them deploys as before. The
deploy registers OLF's OpenMetadata custom properties and starts a profiler Job
per governed stage.

- A project that copied the demo products: `order_revenue`, `customer_health`
  and `inventory_reliability` now read `sales_core`, so `sales_core` must be
  built first, and `mart_order_revenue_margin_by_product` now counts fulfilled
  orders only, so its totals fall where orders are pending or cancelled.
- A project that copied the demo `governance.yml` onto a non-local provider:
  it names the teams `sales-analytics` and `supply-chain-ops` as owners and the
  users `demo-analyst` and `demo-data-engineer` as experts and reviewers. Create
  those teams and users in OpenMetadata or your identity provider first, or
  replace or remove every `owner`, `experts` and `reviewers` entry that names
  them; OLF creates them only on the `local` provider.

## [0.7.0-beta.2] - 2026-11-26

This beta makes alerting easy to set up and try: `olf` binds a receiver's
Secret and sends a test notification, and a new receiver posts to GitHub
Discussions through the GitHub App `olf` already creates. It also redesigns the
Portal's Monitoring page (Portal 0.7.7), gives Dagster's coloured log lines
their level again and lets a platform admin read the shared services' archived
logs through the platform API.

### Added

- `olf infra alerts bind <receiver>` writes a webhook receiver's URL into the
  Secret its `secret_ref` names, from a hidden prompt, `--from-env` or
  `--from-file`, never the command line, and keeps the other keys of a shared
  Secret. It refuses a URL that is not `https` and never prints it.
  `olf infra alerts bindings` reports each receiver as bound or missing. A deploy
  that misses a receiver's Secret now names `bind` instead of a `kubectl`
  command. On a first deploy, run `olf infra deploy` first: `bind` never creates
  the `olf-system` namespace (#1425).
- A `github-discussions` alert receiver: `repository` and `category` in
  `openlakeforge.yaml`, no Secret of its own, and `spec.identity.issuer: github`
  required. It posts as the GitHub App, with a token limited to that repository
  and `discussions: write`: one discussion per incident, opened when the
  incident opens, commented on when it escalates, and commented on and closed
  when it resolves. Incidents opened by the same run, such as a blocking
  quality check and the run it failed, share one discussion, which closes once
  all of them resolve. A post opens with one sentence (severity, product, stage
  and what happened), then when, then links to the Portal, the Dagster run and
  the runbook, with the raw fields folded under Details; a resolve is one line.
  Its hidden markers count only in posts the App wrote, so a comment in a
  public repository cannot suppress or redirect an alert. The evaluator pod now
  holds the App's private key (#1428, #1429, #1430, #1446).
- A notification links the incident in the Portal (`links.portal`,
  `/monitoring?stage=<stage>&incident=<id>`), which opens its row (#1446).
- `GET /api/v1/stages/{stage}/alerts/incidents` lists each receiver of an
  incident's latest notification as `delivery.targets`: its name in
  `openlakeforge.yaml`, its status (`delivered`, `rejected`, `retrying`,
  `expired`), its attempts and, for a GitHub discussion, its URL. A webhook's
  URL and headers are still never answered (#1446).
- `olf infra alerts test <receiver> [--stage]` sends one test notification
  through the deployed evaluator, the same image, Secrets and network path as a
  real alert, and prints what the receiver answered. A GitHub test discussion is
  created and closed. A webhook that filters on `event` sees the new value
  `test` (#1431).
- `GET /api/v1/platform/logs` reads the archive of the shared `olf-system`
  namespace (Polaris, object storage, the log collector and the alert
  evaluator), with the stage log route's filters except `product` and `run_id`.
  Only `platform-admin` may call it (`list_platform_logs`); with authentication
  off every caller holds that role. The API's read-only log key gains `Read` and
  `List` on `platform/logs/v2/`. The Portal does not show these logs yet (#1423).

### Changed

- The GitHub App `olf infra github connect` creates also asks for
  `Discussions: write`. An App created earlier keeps its permissions: add
  Discussions write in its settings and have an organization owner accept the
  request before using a `github-discussions` receiver (#1429).
- Portal 0.7.7 redesigns Monitoring (openlakeforge-portal#52, #54, #56). The
  overview has four gauges (services, runs of the last day, quality checks, open
  incidents), one list of what needs attention that now includes services, and one
  table of pipelines with their quality checks, with details on demand. Dagster
  and Trino link to their logs; a failing one opens just before its alert opened,
  or just before the last check when no alert is open. Logs is one search bar
  with removable filters and one row per line. The Alerts gauge filters the list
  to open incidents; an incident shows one line per receiver, with a link to its
  GitHub discussion. A quality row says whether failed checks were blocking and,
  opened, names them. A run's page keeps the Monitoring tabs.

### Fixed

- A log line that carries terminal colour codes, as Dagster's daemon writes, has
  its level again, so a severity floor no longer drops it, errors included. The
  log API and `olf` return lines without the codes; archived objects are not
  rewritten. Continuation lines of a stack trace still state no level (#1422).

### Migration notes

From 0.7.0-beta.1, upgrade `olf` and run `olf infra deploy` again: it grants the
API's log key the platform prefix and sets the new Portal image. No data is
moved or rewritten, and no project file changes. Webhook receivers work as
before. To post alerts to GitHub Discussions, see [Send alerts to GitHub
Discussions](docs/guides/operations/alerts.md#send-alerts-to-github-discussions).

## [0.7.0-beta.1] - 2026-11-24

This is the first beta release. It closes the v0.7-beta milestone
(Observability and Data Quality), and from here forward migration within the
beta line is best effort and the upgrade drill gates each tag. The promise
covers the `local` provider, Slim and Full presets; `aws` and `azure` stay
preview (see [lifecycle
stages](docs/release/releasing.md#lifecycle-stages)). The release adds
monitoring that ships with the platform: a Monitoring page in the Portal read
through new platform API routes, a continuous pod log archive, optional
metrics, alerts to a webhook chosen by a project's `alerts.yml`, and Floe and
dbt quality results published to OpenMetadata. The metrics backend was
measured over 24 hours on a Full `small` deployment: Prometheus averages 4.4m
CPU and 96 MiB, kube-state-metrics 0.8m and 39 MiB, the volume grows about
8 MiB a day, and head series stay near a tenth of the 10,000 budget (#21,
#1418).
The platform images move to their latest stable versions, including
PostgreSQL 18, Trino 484, Dagster 1.13.31, Polaris 1.9.0 and SeaweedFS 4.54.
PostgreSQL 18 cannot start on a PostgreSQL 16 volume, so a local stack from an
earlier release must be destroyed and redeployed, and its data is not carried
over. The Dagster code location moved, which breaks a project created on
0.6.0-alpha.3. Migration below lists the steps for both.

### Added

- Stage and pipeline health in the platform API (#1148):
  `GET /api/v1/stages/{stage}/health` rolls a stage up from its pipelines and
  services, and `.../health/pipelines` gives each job's latest run, last
  success, failed runs, schedule and freshness. Anything not observed reads
  `unknown`, never `healthy`. Both take `range` (`1h`, `6h`, `24h` or `7d`,
  default `24h`), which scopes `failed_runs` only; a Dagster that cannot be
  read gives `failed_runs: null` (#1260). See [health
  signals](docs/reference/health-signals.md).
- Pipeline signals derived from the schedule. A run is due at the cron's latest
  occurrence in the schedule's timezone, across daylight-saving changes as
  Dagster fires it, and `expected_run` carries that `due` time (#1304).
  Freshness follows the product's cadence and a stale pipeline is critical
  (#1180). A stopped PROD schedule that the cadence declares running is a
  warning, `schedule_mismatch` (#1187). A manual, stopped or absent schedule is
  `disabled`, never stale.
- Service probes in the stage health route (#1154, #1158, #1214): Dagster
  workloads and read API, Trino workloads and readiness, Polaris readiness on
  its management port, and an object-store listing, read through one
  namespaced Role per stage. A controller scaled to zero beside a ready one
  reads `warning` (#1256). Each row names its source, when it was observed,
  how long the answer stays usable, a display name and its service, and for
  the log archive and quality publication its last durable write (#1213,
  #1287). `GET .../health/services` returns the service rows alone, without
  a Dagster read (#1223). See [service
  health](docs/guides/operations/service-health.md).
- Quality evidence per run (#1137, #1149, #1153, #1166): each product run
  writes a quality manifest of its Floe and dbt results to
  `activations/<stage>/run-artifacts/quality/<domain>/<product>/<run>/manifest.json`,
  a failed run included. The latest run's manifest gives each product pipeline
  a quality signal: a blocking error is critical, a warning or non-blocking
  error is a warning, and a missing or partial manifest is unknown (#1194).
  `GET .../health/quality` counts each stage's passing and failing checks
  (#1288). Each stage has its own read-only key for its manifests (#1193).
- Run reads for the Portal's Failed-run screen.
  `GET .../runs/{run_id}/failure` gives up to five failed steps with the
  innermost cause's class and the first line of its message, redacted and cut
  to 300 characters, and the run's rejected and accepted rows (#1306).
  `GET .../runs/{run_id}/quality` lists the run's checks with links to the
  reports it retained, streamed by `.../quality/reports/{report_id}` (#1334),
  and a runbook link (#1340). Jobs, pipelines, incidents and run failures
  carry their domain and product from the job's `openlakeforge/silver-domain`
  and `openlakeforge/product` tags (#1307, #1308, #1333).
- `GET /api/v1/monitoring-capabilities` lists the stages where the caller's
  role allows a monitoring route, the routes allowed there, each stage's
  sources and its log retention (#1291, #1333).
- `olf health <stage>` and `olf pipelines health <stage>` print what the
  health routes evaluated: services grouped by service, with when each was
  observed, until when the answer is usable and its last write, then each
  pipeline (#1165, #1211, #1312). They exit 1 when the stage, or a pipeline,
  is critical or unknown; `--json` prints the API's response unchanged.
- A continuous pod log collector (#1160, ADR 0022). A Fluent Bit 5.2.0
  DaemonSet in `olf-system` reads every container's log file in the stage
  namespaces and `olf-system`, routes it by the namespace in the file's name,
  and writes archive format v2: gzipped NDJSON under
  `logs/v2/namespace=<ns>/date=<YYYY-MM-DD>/hour=<HH>/`, partitioned by each
  line's own time (#1348). A Job pod deleted by its TTL keeps its output. The
  spool is bounded on disk, and the stage health route reports
  `log-archive.spool-age`, `log-archive.spool-size` and
  `log-archive.newest-object` from a probe sidecar and the archive listing
  (#1198, #1199). See [log archive](docs/guides/operations/log-archive.md).
- Archive retention on the local provider (#1248):
  `spec.observability.logs.archive.retention_days` (default 30) expires v2
  objects through a SeaweedFS filer path TTL. Above 255 days the TTL is in
  whole weeks, months or years, rounded up.
- Reading the archive. `olf logs` and the logs route read the v1 and v2
  layouts and return each line once, filtered by `--run-id`, `--product`,
  `--component`, `--severity`, `--since` and `--until` (#1181, #1183), and by
  `--grep` (`q`: a case-insensitive substring of 1 to 200 characters, #1349).
  Each line carries `timestamp` and `level` when its text states them, null
  otherwise (#1335). `GET .../runs/{run_id}/logs` reads a run's window across
  up to three UTC days and pages with a cursor (#1335).
- Bounded log reads. A read lists only the hours its window touches, skips
  objects uploaded before the window (#1342), fetches up to eight objects at
  once (#1354) and decompresses them a line at a time (#1364). Both log routes
  share a two-worker pool with a 20-second deadline, stop when the client
  disconnects, and answer 503 with `Retry-After` when a read waits more than 5
  seconds for a worker (#1365). `olf logs` sends a GET once more after a 503,
  and turns a 502 into a hint to narrow the read with `--hour`, `--since` or
  `--until`.
- `spec.observability` in the Deployment Profile (#1133, #1150): the log
  archive's retention, metrics, log search, Grafana and alert receivers, as
  capabilities with no backend named. The archive is always on. The resolved
  block reaches the provider contract as `shared.observability`, with whether
  the provider supports each capability. Log search and Grafana change no
  running component yet.
- Optional metrics on the local provider (#1250, #1251, #1265, #1266,
  ADR 0024). With `spec.observability.metrics.enabled` (default on for
  `preset: full`, off for `preset: slim`), the platform runs Prometheus
  3.13.5 on a volume sized by `spec.storage.size`, keeping
  `metrics.retention_days` (default 7), and kube-state-metrics v2.20.0 on
  namespaced Roles. It scrapes the kubelet, Trino, SeaweedFS and
  kube-state-metrics with label allowlists and sample limits, and records
  `olf:` series summed by stage, component or service. With metrics off
  nothing of it is rendered. Its 24-hour footprint per size is in the [metrics
  reference](docs/reference/metrics.md#measured-over-24-hours) (#1418).
- Metrics through the platform API (#1247, #1263, #1267, #1268, #1269):
  `GET /api/v1/stages/{stage}/metrics` lists a stage's series and whether each
  answers; `.../metrics/{series}` and `GET /api/v1/platform/metrics/{series}`
  serve the catalog's named series over `1h`, `6h`, `24h` or `7d`. No route
  takes a query. A backend that is off, down or without samples answers a
  state and a reason, never zeros. `pipeline_runs` and
  `pipeline_run_duration_seconds` come from Dagster, so they also answer on
  Slim. See [metrics](docs/reference/metrics.md).
- Alerts to a webhook (#1172, #1176, #1185, #1192, ADR 0023). With at least
  one receiver in `spec.observability.alerts.receivers`, the local provider
  runs an alert evaluator CronJob in `olf-system` every 5 minutes. It reads
  each stage's Dagster, quality manifests and service health, keeps incidents
  and history under `alerts/` in the ops bucket, and posts to HTTPS webhooks
  when an incident opens, escalates or recovers, retrying on 408, 429 and 5xx.
  A receiver is `webhook` only, names a Secret in `olf-system` that holds its
  URL, and may take `stages` (#1179); a deploy fails when a referenced Secret
  or key is missing. See [send alerts to a
  webhook](docs/guides/operations/alerts.md).
- Alert policy: `lakehouse_code/alerts.yml` (`AlertPolicy`) declares which
  conditions alert for which products and stages, their thresholds, and the
  routes that name the profile's receivers. A rule matches a domain and a
  product, or `"*"`, and the most specific rule wins per condition. `olf alert
  explain --stage <stage> --product <id>` prints what a product gets, and `olf
  check contracts` validates the file. See [send alerts to a
  webhook](docs/guides/operations/alerts.md#write-the-alert-policy) and ADR
  0023.
- `olf alert explain --job <name>` shows what a job of no product, such as
  `gold_maintenance`, gets from the global rules (#1284).
- `spec.observability.alerts.platform_receivers` lists the receivers told about
  platform conditions. Omitted means every receiver; an empty list is invalid.
- Platform service alerts: `service_degraded` (a Dagster or Trino workload, the
  object store or the log archive degraded, one incident per stage and
  component) and `health_unreadable` (the platform API's services route could
  not be read in 3 consecutive evaluations), both to the platform receivers
  only. They need the platform API, so on the local provider a profile with
  `spec.identity`. `policy_unreadable` reports a stage whose alert policy cannot
  be used.
- `GET .../alerts/incidents` lists a stage's open alert incidents and whether
  their notifications were delivered, read with its own read-only key
  (#1292, #1293). Each incident and notification links its condition's section
  of the alerts guide, which is the runbook (#1340, #1361).
- `olf infra openmetadata quality-sync` publishes a stage's Floe and dbt quality
  results from the ops bucket to OpenMetadata test cases, with retry, idempotent
  replay and a sync-lag summary, without rerunning a pipeline. A stage without
  governance makes no request. See [quality
  publication](docs/reference/health-signals.md#quality-publication-to-openmetadata)
  and ADR 0007.
- Scheduled quality publication: on the local provider, each stage with
  governance gets a `quality-reconciler-<stage>` CronJob that runs the same
  publisher every 5 minutes with a bounded batch, so results reach OpenMetadata
  without an operator. It has its own ops-bucket key limited to that stage's
  quality manifests and `quality-sync/` state, egress to OpenMetadata and the
  object store only, and publishes as its stage's quality writer bot (below).
  Slim renders none of it. The stage health route reports its lag as
  `quality-sync.publication` (#1252). See [scheduled
  publication](docs/reference/health-signals.md#scheduled-publication).
- Quality results are published as `olf-quality-writer-<stage>`, one
  OpenMetadata bot per governed stage whose role may only view tables and
  tests, edit tests and create test definitions (#1322). OpenMetadata's
  default bot role is removed from it.
- Rejection-rate threshold (#345): a Floe contract's `policy` may set
  `max_rejection_rate` (a fraction, with `severity: reject`) per domain or per
  entity. Above it the entity ends `aborted`, accepted rows are still written,
  and Gold is skipped. The quality record carries the limit, the observed rate
  and whether it was exceeded. See [Floe
  validation](docs/architecture/floe-validation.md#rejection-rate-threshold).
- The reference Gold marts test their grain and describe their columns
  (#1134, #1201). The `openlakeforge_dbt` package adds
  `unique_combination_of_columns`, the `olf product new` scaffold carries a
  commented grain block, and `olf check dbt` warns for every model no test
  depends on.
- A product's PROD schedule follows `ProductCadence(cron, timezone,
  enabled_in_prod)` (#1140, #1157). A cadence ships `STOPPED` unless
  `enabled_in_prod` is set, and `cron=None` makes the product manual-only.
  `olf check project-code` allows at most one PROD schedule per product,
  `RUNNING` only when its cadence declares it, none on another stage, and no
  sensor.
- A files explorer in the platform API (#1114): list a stage's buckets and
  their files, download, upload, create folders, rename and delete, each write
  audited. A `data-engineer` works on DEV and a `platform-admin` on every
  stage; a permission row can now limit a role to some stages (#1130). An
  upload does not replace an existing file unless asked, and a rename does not
  overwrite a concurrent write. `olf bucket list|ls|get|put|mkdir|mv|rm`
  calls it (#1136).
- `--json` on `olf infra doctor`, `olf infra plan` and every `olf check`
  target prints one report of `command`, `ok` and `checks` on stdout; other
  output moves to stderr and exit codes do not change (#1316).
- [Walk through a failed run](docs/guides/operations/monitoring-walkthrough.md)
  follows one failed run from the Portal's Monitoring page to its logs,
  quality report, recovery and resource history, with screenshots from the
  full e2e (#1341, #1359, #1367).
- `local-full-e2e.yml` manual runs are opt-in. New dispatch inputs: `profile`
  (a Deployment Profile as YAML text, so an agent can run the platform with
  `-f "profile=$(cat openlakeforge.yaml)"` without committing it), `profile_path`
  (a profile committed to the dispatched ref) and `registry_pull_check`. `checks`
  accepts `none` to deploy and activate without e2e assertions. With a custom
  profile the PROD steps run only when it enables PROD.
- The full e2e checks alert notifications against a stub receiver, a failed
  run read back through the API after its pods are gone, real Floe, dbt and
  OpenMetadata quality evidence, stage isolation between every pair of enabled
  stages, and outage and footprint drills for the log collector and metrics
  (#1196, #1241, #1295, #1320, #1321, #1338).
- Bug report and enhancement proposal issue forms (#1202, #1207).

### Changed

- Trino 484 (chart 1.45.0), from 480 (chart 1.42.2). The 484 image has no
  `sed`, so the coordinator-side Polaris token mint behind `olf infra query` and
  the e2e Trino calls now parses with shell builtins. Catalogs set
  `fs.s3.enabled`, the name Trino 481 gave `fs.native-s3.enabled`. Trino's Web
  UI is the redesigned one at `/ui`; the previous UI is off.
- Dagster 1.13.7 → 1.13.31: the `dagster/dagster` Helm chart, the
  `dagster-celery-k8s` control-plane image, and the `dagster` / `dagster-*`
  (0.29.31) pins of the project-code image and the `olf` Dagster test group.
  `dagster-dbt` no longer installs dbt-core, so the project-code image pins
  `dbt-core==1.11.17` directly. `olf infra backup` and `olf infra restore`
  count a run in Dagster's new `SUSPENDED` state as in flight.
- SeaweedFS 4.48 → 4.54 (image `chrislusf/seaweedfs:4.54`, Helm chart 4.48.0 →
  4.54.0). Putting or deleting a bucket's lifecycle rules now needs `Admin`, and
  its CORS or versioning configuration an action of its own, instead of `Write`;
  no OpenLakeForge identity calls them.
- Apache Polaris, its admin tool and its Helm chart move from 1.8.0 to 1.9.0.
  The relational JDBC schema stays at v6, so an existing metastore needs no
  migration. Polaris now accepts up to 5 s of clock skew on a token's `iat`, so
  stopping `systemd-timesyncd` is no longer a WSL2 prerequisite: `olf infra
  doctor` reports a second time source as information and a local deploy no
  longer warns about it.
- **The shared PostgreSQL is PostgreSQL 18** (`postgres:18.7-alpine`, pinned by
  index digest; was the floating `postgres:16-alpine`). It serves Dagster,
  Polaris, Superset, OpenMetadata and Dex, and its image also runs Dagster's
  `check-db-ready` wait, the bootstrap Jobs and the backup's `pg_dump` /
  `pg_restore`. PostgreSQL 19 waits for consumers released after its 19.0
  (2026-11-19). The AWS preview's RDS `engine_version` stays `16`. `olf infra
  deploy` refuses to roll a PostgreSQL 16 StatefulSet onto 18 and says to
  redeploy, instead of leaving `postgresql-0` crash-looping on an incompatible
  data directory until the apply times out. See the migration note.
- Image pins: Dex v2.46.1, oauth2-proxy v7.15.6, cert-manager v1.21.3 (all
  five images and the chart), Traefik v3.7.19 (chart stays 41.6.1), and
  alpine/k8s 1.31.13 for the bootstrap Jobs and e2e probe pods. The Python
  base is pinned to the explicit `python:3.12.16-slim` tag. Fluent Bit 5.2.0
  and Redis 7.4.12 are repinned to their rebuilt digests.
- **The Dagster code location moved to `lakehouse_code.pipelines.definitions`,
  and a product no longer has a module of its own.** `lakehouse_code/definitions.py`
  and `pipelines/dagster/<product>.py` are gone. `pipelines/definitions.py` builds
  a job for every product in `governance.yml` through
  `openlakeforge_runtime.code_location.build_code_location`, and
  `pipelines/products.py` holds the optional per-product overrides (cadence,
  input lists). `olf product new` writes no Dagster file. The example products
  now declare enabled PROD cadences (02:00, 02:30 and 03:00 UTC), so their
  schedules are `<product>_schedule` and `RUNNING` on deploy.
- The project-code image and `olf` pin `floe-python` 0.10.2 and `dagster-floe`
  0.6.1. A `job_scope: domain` step on Kubernetes now writes each entity's
  checks as that entity finishes.
- **Product alerts are silent unless `alerts.yml` declares them.** A project
  without the file gets only platform alerts. Before the policy, every
  product's failed runs, missed runs, stale output, quality results and
  schedule mismatches alerted. The first evaluation after an upgrade resolves,
  without a notification, every firing product incident that no rule covers.
  The health routes are unchanged and still show everything.
- The portal is 0.7.4: a Monitoring page second in the navigation, with stage
  health, pipelines and needs-attention, services grouped by service, data
  quality counts and open alert incidents, all read through the platform API
  (openlakeforge-portal#6, slices 1 to 3b), a Failed-run screen with incident
  detail (slice 4), and a Files explorer under Queries
  (openlakeforge-portal#23). It reads the health routes' `range` window and a
  `failed_runs` that can be unknown (#1260). A Metrics tab charts stage and
  cluster resources, Trino load and errors, and pipeline runs and duration
  when metrics are enabled (slice 5). The Failed-run screen lists the run's
  quality checks with links to its reports (#1325), reads the run's logs
  across UTC days with each line's time and level (#1326), and shows the log
  archive's retention and the run's domain and product (#1327, #1328).
  Monitoring opens on one list of what needs attention, with count-only
  cards and healthy services collapsed; a Runs page browses and filters a
  stage's runs; the Failed-run screen leads with the failure and shows only
  the checks that did not pass; a Logs page browses the archive by UTC day
  and hour or by one run's window and searches it through the API (#1347);
  and every Monitoring time is in one labelled zone, UTC or the browser's
  (openlakeforge-portal#36 to #40). Each
  alert incident links its runbook section (#1344), and a pipeline whose run
  ended before its quality checks finished reads as such, with its partial
  counts marked incomplete (#1346; openlakeforge-portal#47, #48).
- The local provider no longer runs the `*/15` polling log archiver; the node
  collector archives every pod, and a second writer duplicated lines (#1248).
  Logs it archived before stay readable. AWS and Azure have no collector yet
  and keep it.
- A `data-engineer` reads archived logs, run logs and run quality reports on
  DEV only; a `platform-admin` reads them on every stage (#1181, #1334).
- Without `spec.identity`, the local provider now deploys the platform API
  with `spec.access`, answering anonymous calls on a `*.localhost` origin with
  the highest role (#1274). Each `lakehouse_<stage>` catalog then uses Trino's
  own Polaris credential, so the Trino UI, Superset, the platform API and the
  pipelines all read and write it (#1278). Adding `spec.identity` turns both
  back off. It is meant for a local test stack only (ADR 0019, ADR 0021).
- Each stage's Dagster run queue is limited to `max_concurrent_runs` from
  `release/query-sizes.yaml`, picked by `query.size` (#1151). Run monitoring
  fails a run whose pod is gone, one that does not start within 5 minutes and
  one past 4 hours. A Bronze step retries network and storage errors up to 3
  times; Silver and Gold steps never retry.
- The OpenMetadata server and ingestion images are pulled from `docker.io`
  instead of `docker.getcollate.io`, at the same digests (#1254, #1255).
- `olf` and the project-code image pin `dbt-core` 1.11.17 and `sqlparse`
  0.6.1 (#1226).
- Release tooling accepts `x.y.z-beta.N` versions alongside `x.y.z-alpha.N`; a
  beta is published to PyPI as `x.y.zbN` (#1375).
- The Quickstart asks for about 35 GB of free disk for Slim, measured, instead
  of the Full figure of 100 GB (#1111).

### Fixed

- Alert history under `alerts/history/` in the ops bucket now expires after 30
  days, as ADR 0023 states; open incidents and the notification outbox under
  `alerts/state/` never expire (#1413). History written before the upgrade is
  not expired.
- Network flow F4 no longer lets every pod of a stage namespace reach Traefik,
  and through it the Dex route: only the Superset web pods, the one stage
  workload that calls a public route, may (#1399, ADR 0017).
- An AWS profile's bucket-name length check now counts the suffix the
  provider appends, so a name too long for S3 is refused by profile validation
  instead of failing at apply (#1398, ADR 0004).
- A running schedule switched on after its latest due time, such as a PROD
  stage activated after the day's run, no longer reads `unknown` freshness and
  sits under *Needs attention* until its cron next fires (#1345). It reads
  `healthy`, "no scheduled run due yet; next run due 02:00 UTC tomorrow". A
  cron that cannot be read stays `unknown` and the reason names it.
- A product whose latest run failed before its quality checks finished reads
  quality `unknown` for that run, not `healthy` from an older success, and an
  open quality incident stays open (#1346).
- A failed dbt build still uploads `manifest.json` and `run_results.json`,
  keeping the results of earlier generations, and writes
  `artifacts_incomplete.json` when dbt left no results (#1132).
- Gold lineage reaches OpenMetadata again: a documented Gold column without a
  `data_type` made OpenMetadata 1.13.6 reject the model's lineage event. The
  reference marts declare their Trino types, and the scaffold asks for one
  (#1233).
- A person's query through the ingress no longer fails intermittently with
  `ChunkedEncodingError`: Trino serves its responses uncompressed (#1289).
- Removing `spec.identity` puts OpenMetadata back on basic login instead of
  redirecting to an issuer that no longer exists, and the admin password is
  reset to the one in Secret `openmetadata-admin` (#1276, #1286).
- Turning governance off for every stage deletes the stage OpenMetadata bot
  Secrets, which stayed behind as live credentials (#1332).
- `olf infra deploy` and `olf infra destroy` name the kubeconfig and state they
  read when the kind context is unreachable, and point at the other mode's
  command when that one matches the running cluster (#1285, #1315). When kind
  confirms the cluster was deleted outside `olf`, both discard its stale state
  and carry on (#1353).
- A kind node pulls a pinned image itself when Docker cannot archive it for the
  prefetch, as Docker before 29.9 could not for kube-state-metrics (#1277).
- Two Superset charts rendered "invalid format" on their y-axis; they use a d3
  percent format (#1112).
- A source-tree `olf` runs the checkout's `packages/core` and
  `packages/lakehouse-services`, not the copy uv installed first (#1352).

### Known limitations

- Prometheus and kube-state-metrics keep the requests and limits ADR 0024
  proposed. Over 24 hours Prometheus used about 5% of its CPU request, and
  kube-state-metrics' memory peaked at 59 MiB, above its 32Mi request and
  under its 128Mi limit; the values are revisited under ADR 0024 D9. The
  footprint was measured on `small` only; `medium` and `large` have the same
  scrape targets and differ only in volume size.
- On AWS and Azure there is no log collector, metrics backend or alert
  evaluator; the polling archiver stays there.
- `logs.search.enabled` and `grafana.enabled` are accepted and change nothing.
- The alert evaluator runs inside the cluster, so it cannot report a cluster
  or platform API that is down as a whole; the [service
  health](docs/guides/operations/service-health.md#the-limit-of-in-app-monitoring)
  guide describes the outside-in check.
- An object-store outage that drops packets can lose log lines at the
  collector before its spool limit is reached (ADR 0022).
- The Prometheus and kube-state-metrics images carry HIGH findings fixed
  upstream but in no release yet, waived until 2027-01-15.
- A profile without `spec.identity` has no authentication: the platform API
  answers anonymous calls with the highest role, and every `lakehouse_<stage>`
  catalog is readable and writable through Trino's Polaris credential (#1274,
  #1278). Use it on a local test stack only.

### Migration

PostgreSQL 18: a local stack deployed before this release must be destroyed
and redeployed (`olf infra destroy`, then `olf infra deploy`). PostgreSQL 18
cannot start on the PostgreSQL 16 data directory and olf carries no
`pg_upgrade`; `olf infra deploy` stops before the apply and says so. The
destroy deletes the shared and stage namespaces with their volumes, so the
Dagster run history, the Polaris catalog, Superset dashboards, OpenMetadata
entities and Dex state are not carried over, and neither are the SeaweedFS
buckets with the tables' data. An `olf infra backup` taken on the previous
release does not help: `olf infra restore` only restores onto the release that
took it. After the redeploy, run the pipelines again to rebuild the tables.

The code location move, for a project created before it:

1. Delete `lakehouse_code/definitions.py` and `lakehouse_code/pipelines/dagster/`.
2. Copy `pipelines/definitions.py` from the distribution, and create
   `pipelines/products.py` with a `PRODUCTS` entry for each product that set a
   `cadence` or an input list in its old module.
3. A profile or contract that sets `definitions_module` to
   `lakehouse_code.definitions` must name `lakehouse_code.pipelines.definitions`.

Alerts, for a deployment whose profile declares `spec.observability.alerts`
receivers and that ran without a policy:

1. Add `lakehouse_code/alerts.yml`. `olf init` projects carry a sample that
   alerts on failed runs and quality in every stage, and on missed runs,
   freshness and schedule mismatches in PROD, routed through `on-call`; a
   project that already exists, or one made with `olf init --empty`, needs the
   file added by hand.
2. Make each route name a receiver of `openlakeforge.yaml`; the sample's
   `on-call` route needs a receiver named `on-call`. Activation fails and names
   the route when a receiver is missing.
3. Run `olf check contracts` and `olf alert explain`, build a revision and
   deploy it to each stage.

0.6.0-alpha.3 had no alert evaluator, so a deployment upgrading from it
declares no receivers and nothing alerts until it adds them and an
`alerts.yml` as above.

Other changes a 0.6.0-alpha.3 deployment notices:

- A Full profile now deploys Prometheus and kube-state-metrics, since
  `metrics.enabled` defaults to on with `preset: full`. Set
  `spec.observability.metrics.enabled: false` to keep the earlier footprint.
- On the local provider the polling log archiver is removed on the next
  platform apply. Its `logs/k8s/` history stays readable and is never expired;
  only v2 objects follow `retention_days`.
- A `data-engineer` who read PROD or UAT logs with `olf logs` is now refused;
  a `platform-admin` reads them.
- A documented Gold column needs a `data_type`, or OpenMetadata drops that
  model's lineage.
- **A profile without `spec.identity` is now open.** The next deploy adds the
  platform API, which answers anonymous calls on a `*.localhost` origin with
  the highest role, and switches each `lakehouse_<stage>` catalog to Trino's
  Polaris credential, so anyone who reaches the stack can read and write
  every stage (#1274, #1278). Add `spec.identity` before upgrading any stack
  that is not a local test stack.

## [0.6.0-alpha.3] - 2026-11-13

This release moves each Silver domain's `domain.yml` back to the domain root,
beside a `contracts/` folder that holds its entity files. That is a breaking
layout change for a project on 0.6.0-alpha.2; Migration below lists the moves.
It also fixes a portal that answered HTTP 431 after a redeploy, and ships portal
0.6.0.

### Changed

- A domain's Floe domain file is `lakehouse_code/silver/<domain>/domain.yml`,
  at the domain root, and its entity files stay in `contracts/`. The domain
  file names them with Floe 0.10.1's `entities: "contracts/*.yml"` glob, and
  `silver/floe.yml` includes `"*/domain.yml"`. `olf check contracts` refuses a
  domain file still in `contracts/` or a domain file without that glob, and
  names the move. `olf domain new` and `olf product new` write the new layout,
  and no longer refuse a resource named `domain`.
- The project-code image pins `floe-python` 0.10.1 (#1106), which adds the
  domain file's `entities` glob; `dagster-floe` stays at 0.6.0.
- The portal is 0.6.0 (#1107): one flat dark-blue page without the depth
  markers and ruler, and Trino listed as a Query service in each stage.

### Fixed

- The portal no longer answers HTTP 431 with an empty page once the
  perimeter's session and per-request CSRF cookies on `.<base_domain>` pass
  Node's 16 KiB header limit, which a browser reached after a destroy and
  redeploy until its cookies were cleared (#1103). It now accepts 64 KiB, as
  OpenMetadata does.

### Migration

Silver, for a project on the 0.6.0-alpha.2 layout:

1. For each domain, move `silver/<domain>/contracts/domain.yml` up to
   `silver/<domain>/domain.yml` and add `entities: "contracts/*.yml"` to it.
2. In `lakehouse_code/silver/floe.yml`, change the `include.domains` pattern
   to `"*/domain.yml"`.
3. Run `olf check contracts`. Table and asset names do not change; the project
   revision digest does.

## [0.6.0-alpha.2] - 2026-11-12

This release reorganises the user code under `lakehouse_code/`: Gold becomes
one dbt project with a folder per product, and each domain's Floe contracts
sit directly in `contracts/`. Both are breaking layout changes for an existing
project; Migration below lists the moves, and `olf check` names any file still
in the old place. Schema, table and Dagster asset names do not change. It also
moves Silver to Floe 0.10.

### Changed

- Gold is one dbt project at `lakehouse_code/gold/` instead of one per product
  (ADR 0004). `dbt_project.yml`, `packages.yml` and `macros/` are shared; each
  domain's Silver tables are declared once in `models/_sources/<domain>.yml`
  as a source named after the domain; each product owns
  `models/<product>/`. A model's schema is `<product>_gold`, from its folder,
  and every product is a dbt group whose models are private unless marked
  `access: public`. Schema, table and asset names do not change. `olf check
  dbt` and `olf check project-code` refuse a project still on
  `gold/<product>/dbt/`.
- A domain's Floe contracts sit directly in `lakehouse_code/silver/<domain>/contracts/`,
  and the domain file is `domain.yml` instead of `_domain.yml`; the `floe/` level
  is gone. Floe still reads a domain's entities from the files beside its domain
  file, so the domain file stays in `contracts/`. `olf check contracts` refuses
  a project still on `contracts/floe/` and names the move. `olf domain new` and
  `olf product new` refuse a resource named `domain`, whose entity file would
  be the domain file.
- The project-code image pins `floe-python` 0.10.0 and `dagster-floe` 0.6.0
  (#1098). Floe 0.10 refuses `profile.validation.strict`, so the rendered
  EnvironmentProfile no longer sets it.
- The OpenMetadata deployer builds its domains and data products straight
  from `governance.yml` and the source descriptors, instead of rebuilding the
  shape the removed `domains/` layout produced (#1100). A domain with no
  product yet now also registers the Bronze containers its Silver reads.

### Migration

Gold:

1. Create `lakehouse_code/gold/dbt_project.yml` as `olf product new` writes it:
   `name: gold`, `profile: gold`, the `models.gold` block of one of your
   product projects plus `+access: private`, and one
   `<product>: {+group: <product>}` entry per product. Move one product's
   `packages.yml` to `lakehouse_code/gold/packages.yml`, and add
   `lakehouse_code/gold/macros/generate_schema_name.sql` as the reference
   project has it: without it dbt puts every model in the profile's `gold`
   schema.
2. For each domain, merge its products' `models/sources.yml` into
   `lakehouse_code/gold/models/_sources/<domain>.yml`, renaming the source
   from `silver` to the domain, and in every model replace
   `source('silver', ...)` with `source('<domain>', ...)`.
3. Move each `gold/<product>/dbt/models/gold/` to
   `gold/models/<product>/`, and add to its `schema.yml` a
   `groups: [{name: <product>, owner: {name: <product>}}]` entry.
4. Delete the `gold/<product>/` directories, then run
   `olf check dbt` and `olf check contracts`.

Silver:

1. For each domain, move `silver/<domain>/contracts/floe/*.yml` up to
   `silver/<domain>/contracts/` and rename `_domain.yml` to `domain.yml`.
2. In `lakehouse_code/silver/floe.yml`, change the `include.domains` pattern
   to `"*/contracts/domain.yml"`.
3. Run `olf check contracts`. Table and asset names do not change; the project
   revision digest does.

## [0.6.0-alpha.1] - 2026-11-12

This release closes the v0.6 milestone (Workloads, Sizing and Scale) and ends
the alpha line: the next release is the first beta. The component table below
is the catalog for this tag; `docs/reference/compatibility-matrix.md` renders
the same catalog.

#### Acceptance evidence

| Gate | Evidence |
| --- | --- |
| Local end-to-end walkthrough (#182) | `local-full-e2e.yml` on `main`: runs `43070740290` and `43195461063` |
| Upgrade from v0.5 without data loss (#531) | `upgrade-drill.yml` run `43068688822` (#1087) |
| Backup and restore (#531) | Restore drill with `access_tls: none` (run `43070740290`) and `access_tls: local-ca` (run `43195461063`, after #1093) |
| Size envelope (#329) | OpenLakeForge/openlakeforge-bench `results/2026-11-01-*`: 15.2M rows (0.9 GB) exact on every pass, 41.4M rows (2.5 GB) on a first pass |

The release covers the `local` provider (kind), Slim and Full presets, with the
Deployment Profile, `governance.yml` and `source.yaml` frozen at the versions
below. `aws` and `azure` stay preview. The step-by-step upgrade is
[Migrate from v0.5 alpha](docs/guides/migrate-from-v0-5-alpha.md).

#### Frozen contracts

| Contract | Version | Schema |
| --- | --- | --- |
| Deployment Profile (`openlakeforge.yaml`) | `openlakeforge.io/v1beta1` | `docs/schema/deployment-profile.schema.json` |
| `governance.yml` | `openlakeforge.io/v1beta2` | `docs/schema/governance.schema.json` |
| `source.yaml` | `openlakeforge.io/v1beta1` | `docs/schema/source.schema.json` |
| ProjectRevision compatibility | runtime contract version, currently 1 (#992) | ADR 0012 |

#### Component versions (from `release/component-catalog.yaml`)

| Component | Version |
| --- | --- |
| Terraform (required) / managed | >= 1.10.0 / 1.16.4 |
| Helm / kubectl / kind | 3.18.6 / 1.31.4 / 0.32.0 |
| Polaris | 1.8.0 |
| Trino | 480 (chart 1.42.2) |
| SeaweedFS | 4.48 (chart 4.48.0) |
| Dagster | 1.13.7 |
| `floe-python` / `dagster-floe` | 0.9.0 / 0.5.0 |
| OpenMetadata | 1.13.6 |
| Superset | 6.1.0 base (chart 0.15.5) |
| Dex / oauth2-proxy | v2.46.0 / v7.15.5 |
| Traefik / cert-manager | v3.7.13 / v1.21.2 |
| PostgreSQL | 16 |

#### Migrations

- `olf project migrate` rewrites `openlakeforge.yaml` (v1alpha1 to v1beta1),
  `governance.yml` (v1beta1 to v1beta2) and `source.yaml` (v1alpha3 to v1beta1)
  in one run and changes nothing if any file cannot be migrated. A v1alpha1
  profile is refused with a pointer to it.
- Local and Azure bucket names change to `<metadata.name>-<stage>-<layer>`;
  `olf infra deploy` refuses to rename deployed buckets (#993).
- The Trino route is `trino-<stage>.<base_domain>`; each stage has its own
  coordinator, sized by `spec.stages.<stage>.query.size`.
- The people catalog `<stage>` is folded into `lakehouse_<stage>` (#1052).

#### Removed or renamed fields

- `spec.access.issuer` is `spec.access.tls`; `issuer` is no longer read.
- `openlakeforge.io/v1alpha1` profiles are no longer read.
- Trino has no password or HTTPS listener of its own; Polaris decides every
  caller's access.

#### Known limitations

- `spec.query.size` accepts `small` only; `medium` and `large` are rejected until
  workers are qualified (#324).
- `spec.expose` and a `query.engine` field do not exist: public gateway and DNS
  are deferred to the cloud beta, and DuckDB is not part of this beta.
- The adapter selectors (`cluster`, `catalog`, `metadata_database`, `storage`,
  `state`) accept only the provider's default; existing clusters, external
  PostgreSQL and S3, and remote state are not available.
- `aws` and `azure` are preview and outside the compatibility promise.
- The ProjectRevision manifest, the activation record and the component catalog
  still say `openlakeforge.io/v1alpha1`; their schemas are not part of this
  profile freeze.
- A provider contract already in Terraform state with the v1alpha1 `issuer`
  key is still read as `tls`.

### Changed

- Each stage's Trino coordinator serves one catalog, `lakehouse_<stage>`. The second name `<stage>` (the former people
  catalog) is gone. Superset's database URI, the platform API's `query_endpoints[*].catalog` and `olf query` use
  `lakehouse_<stage>` (#1052).

### Migration

- SQL that names the old catalog (`prod.order_revenue_gold.mart_order_revenue_by_day`) must say `lakehouse_prod.` instead.
  `olf query` makes `lakehouse_<stage>` the default, so `<schema>.<table>` is unchanged.
- Imported Superset reports carry the catalog in their dataset permissions. `olf infra deploy` imports them again in its
  artifacts phase, which points the database at `lakehouse_<stage>` and grants the data-access role the new
  permissions. Deploy the platform and artifacts phases together; a dashboard saved by hand in the Superset UI against
  the old `<stage>` catalog has to be exported (`olf report export`) and imported again.

## [0.5.1-alpha.3] - 2026-11-10

This release republishes the Superset image so a fresh install works again:
the image pinned since `0.5.0-alpha.1` predates #999, and Superset crashed on
it with `ImportError: cannot import name 'trino_settings'` (#1018).

### Added

- `spec.access.tls: none | local-ca | external` replaces `spec.access.issuer` (#989, #988). `external` means your own
  proxy terminates HTTPS: it needs a non-`.localhost` `base_domain`, and the provider contract's `tls_mode` is
  `edge-terminated`. The local provider does not deploy it yet (#990). A v1alpha1 profile that says `issuer` is read
  as `tls` (setting both is an error); rename the key. `olf infra access trust` refuses with `external`.
- A weekly and on-demand workflow, `external-project-e2e.yml`, deploys the external project
  OpenLakeForge/acme-lakehouse on the current `olf`: the image build installs its `requirements.txt`, the code
  location loads without `libs/`, and the `food_quality` product runs to a Gold table read through Trino (#557).
- `olf infra maintenance run --layer silver|gold` launches a stage's Iceberg maintenance job through Dagster,
  waits for it and prints per-table snapshots and orphans (`--dry-run`, `--json`); it exits non-zero when the run fails.
  The full e2e suite now reruns each job and asserts the rerun changes nothing.
- `olf infra e2e registry-pull` proves a stage's user-code pods pull the project image through its
  `spec.project.image.pull_secret_ref` Secret and not from a node-local cache: it checks the pod specs, removes the
  image from every kind node, restarts the code locations, launches a run and reschedules the code locations onto
  another node, and refuses an image that is publicly pullable unless `--allow-public` is given. The nightly runs it
  for DEV and PROD; its manual procedure for a private GHCR package is in the promote guide (#537).
- `olf infra backup --output <dir>` backs up a local deployment: each PostgreSQL database, every stage bucket and
  the ops bucket, and the data-bound Secrets (with `issuer: local-ca`, also `local-ca`) sealed under a passphrase, with a manifest and
  `SHA256SUMS`. It pauses the Dagster daemon while it runs and refuses to start with a run in flight (#910).
- `olf infra restore --from DIR` puts a backup back onto a local platform that is deployed from the same release
  and profile. It pauses the Dagster daemons and refuses while a run is in flight, suspends the CronJobs of the
  stages, scales the database clients down, replaces the backed-up Secrets, recreates and reloads every database with its grants, makes each bucket
  equal to the backup's (objects written after it are deleted), scales back up (shared services, then stages, then the daemons) and reconciles the platform (#911).
  When the backup holds `local-ca`, restore also republishes the `olf-local-ca` ConfigMaps, has cert-manager sign
  again every Certificate the CA issued, and restarts the workloads that mount them (#929).
- A guide, [Back up and restore](docs/guides/backup-and-restore.md), covers the backup and restore commands, where
  to keep the backup and its passphrase, rebuilding the cluster and restoring onto it, and the manual `pg_dump` and
  S3 fallbacks (#913).
- The nightly local full e2e ends with a restore drill (`.github/actions/restore-drill`): it records a durability
  baseline, backs up, destroys the cluster, creates the platform again, restores, verifies every stage and scans the
  logs and the backup for Secret values with the new `olf infra e2e secret-scan`. A manual run opts in with the
  `restore_drill` input (#913).
- `olf infra e2e durability capture` and `verify` record a local stage's tables, snapshot ids, Dagster runs,
  Superset dashboards, OpenMetadata entities, activation pointer and bucket contents (key and size), then report
  everything missing or changed afterwards, without launching a pipeline (#908).
- A `gold_maintenance` Dagster job expires snapshots and removes orphan files of the Gold tables through
  Trino's Iceberg procedures, with the stage's dbt Trino identity and a dry run. Its `gold_maintenance_weekly`
  schedule exists only on prod and ships `STOPPED`, like Silver's. See `docs/architecture/floe-validation.md`.
- A project can add Python dependencies in `lakehouse_code/requirements.txt`. They are installed in their own
  cached image layer on top of the platform lock, constrained to its exact pins; `olf check project-code` and
  the image build fail with a clear message when they conflict. The layer is not hash-verified (#557).
- `olf check resources`, part of `olf check all`, fails when a Terraform-defined container has no
  `requests` (cpu and memory) or no memory limit, so a new Job or Deployment cannot land unsized.
- `olf check disruption`, part of `olf check all`, fails when a Terraform module or Helm values file runs
  more than one replica without a PodDisruptionBudget. Single-replica pods get none, because
  `minAvailable: 1` on one pod blocks node drains (#351). Trino workers (`spec.query.size` medium and
  large) now get a PodDisruptionBudget with `maxUnavailable: 1`.

### Changed

- The perimeter proxy, Polaris and the platform API reach Dex at its Service (`identity.oidc.internal_url`) instead of
  through Traefik and the local CA; the platform API reads keys from a new optional `jwks_url` setting (#991).
  OpenMetadata, Superset and Trino's Web UI still use the public URL.
- Local and Azure bucket names follow one rule: `<metadata.name>-<stage>-<layer>` for the stage buckets and
  `<metadata.name>-ops` for the ops bucket (#993). They were `lakehouse-<stage>-<layer>` and `openlakeforge-ops`. The
  resolver derives every name once and the roots take it as the `bucket_names` variable; a provider contract whose
  names differ is rejected. `metadata.name` is limited to 51 characters. AWS bucket names are unchanged: S3 bucket names are
  global across accounts, so AWS keeps the suffix the `aws-s3` module appends (`<prefix>-<stage>-<layer>-<suffix>`).
  See Migration.
- `olf infra backup` leaves the local CA out unless the routes are signed by it (`spec.access.issuer: local-ca`).
  With plain-HTTP routes it signs only in-cluster certificates (Trino's), nothing persistent holds it, and a
  restore keeps the platform's own CA. Backups that already hold `local-ca` still restore it.
- `spec.access.issuer` defaults to `none` (plain HTTP on `*.olf.localhost`) for the local provider; the other
  providers keep `local-ca`. cert-manager and the local CA are unchanged: they still issue Trino's certificate
  (ADR 0016), so only the scheme of the routes differs. The conformance profile pins `issuer: local-ca`, so the
  nightly keeps exercising the HTTPS routes.
- Bronze no longer has a catalog namespace: `olf infra catalog sync-namespaces` stops planning `<source>_bronze`,
  because Bronze holds raw files in the Bronze bucket, not Iceberg tables. Existing `<source>_bronze` namespaces are
  not dropped: they are reported as undeclared and removed from the catalog only with `--prune`.
- `--provider` is now optional on `olf infra deploy|plan|doctor|destroy|status|forward` and on the commands that
  read a deployed stack's contracts (`olf infra dbt`, `catalog`, `superset`, `openmetadata`): it defaults to the
  Deployment Profile's `spec.provider.type` instead of silently to `local`, so `olf infra deploy` is enough.
  A `--provider` that contradicts `openlakeforge.yaml` now fails instead of warning and resolving a single DEV
  stage; with no `openlakeforge.yaml` the default stays `local`. `olf infra auth` still requires `--provider`.
- The platform phase now runs the Polaris bootstrap from `olf` once `terraform apply` finishes, as root
  through a port-forward from the operator's machine, with its inputs read from the applied provider
  contract (#562): the stage catalogs, the workload principals with their credential Secrets and grants,
  and people's roles. Trino reads its catalog credentials only at start, so `olf` stamps a digest of
  them on the Trino pod template: when a credential changed since the pods started, the Deployments roll
  out, and a rerun that finds the digest current restarts nothing. A run that failed after rotating a
  credential is caught up by the next one. The Terraform `polaris-bootstrap-*` and
  `polaris-credential-replication-*` Jobs, their shell templates, the Trino rollout trigger they fed and
  the `polaris-bootstrap` Roles in the stage namespaces are removed; the shared-namespace Role keeps only
  what the token-key Job needs. With a Polaris catalog, Helm no longer waits for Trino, whose pods wait in
  `CreateContainerConfigError` on a fresh install until `olf` writes their credentials; `olf` then waits
  for the Trino rollout on every deploy.
- With governance on, the platform phase now runs the OpenMetadata bootstrap from `olf` once
  `terraform apply` finishes, through a port-forward from the operator's machine, with its inputs read
  from the applied provider contract (#562). It then copies the `openmetadata-ingestion-bot` Secret
  into each governed stage's namespace and deletes it from stages no longer governed. The Terraform
  `openmetadata-bootstrap-*` and `openmetadata-credential-replication-*` Jobs, their shell templates and
  the `openmetadata-bootstrap` Roles in the stage namespaces are removed; the shared-namespace Role keeps
  only the `create` the fernet-key Job needs. On a fresh install the Dagster pods of a governed stage
  wait in `CreateContainerConfigError` until `olf` writes their ingestion-bot Secret after the apply.
- `olf check dbt` and `olf infra dbt parse` no longer put the project root on `sys.path`; dbt discovery
  never imported `lakehouse_code` (#557).
- The portal image is 0.5.1, the React Router app. `/` redirects to `/services`, and a new
  **Queries** page runs read-only SQL as the signed-in person on deployments with Dex-backed
  identity (`identity.issuer: github`); elsewhere it says the workspace is not available. The
  chosen schema is the query's default schema, so unqualified tables resolve in it. The portal
  takes the site's art direction: Fraunces titles, mono labels, stages shown by depth, a deep
  dark theme and a plain white light theme.
- `olf infra deploy --phase artifacts` now builds the project's ProjectRevision and
  activates it through the same path as `olf infra project deploy`, on local, AWS and
  Azure, with one step order: the optional layers first, then the Dagster rollout. On
  local, a project that names no image repository is built and loaded into kind without
  a push. Terraform no longer owns the Dagster user deployments for any entry point:
  upgrading a stack applied before this removes the Terraform-owned code location at
  the next platform apply, and the artifacts phase installs `openlakeforge-project` in
  its place. `PROJECT_CODE_IMAGE_TAG` no longer selects a prebuilt local image.
- `olf infra project image --no-push` now prints a reference a revision can pin
  (`olf.local/project-code@sha256:<image ID>`), so the local build-and-deploy loop
  needs no registry account. Such a revision activates on the local provider only,
  with pull policy `Never`, and needs the new `schema_version` 2 of the
  ProjectRevision manifest; version 1 manifests are still read.
- The domain model package is renamed: the PyPI distribution
  `openlakeforge-domain-model` is now `openlakeforge-core`, and its import
  package `openlakeforge_domain` is now `openlakeforge_core`. The old
  distribution stays on PyPI at `0.5.1a2` and receives no further releases.
- The project-code runtime that lived in the repository's `libs/` directory is
  now the `openlakeforge-runtime` package under `packages/runtime/`, imported
  as `openlakeforge_runtime`. It is built and attached to each release like
  the other packages; it is not published to PyPI.
- The project-code image installs `openlakeforge-runtime` as a package instead
  of copying `openlakeforge_runtime/` beside `lakehouse_code/`. The dbt profile
  step takes the project root from `--root` or `OPENLAKEFORGE_PROJECT_ROOT`
  (default: the working directory) rather than from the module's location, so
  Gold dbt products are found in a source checkout too.
- `openlakeforge` now depends on `openlakeforge-runtime` (pinned to its own version)
  instead of putting `packages/runtime` on `sys.path` for `olf check dbt` and
  `olf infra dbt parse`.
- The Terraform-owned Dagster user-code branch is deleted from the dagster module: the
  `manage_user_deployments` and `kubernetes_log_archive_schedule` variables, the user-deployment
  subchart values, the run launcher `job_image` and the Terraform log-archive CronJob, together with
  the variable in the local, aws-poc and azure-poc roots and `DeploymentContext`. The rendered
  Dagster Helm values are unchanged; `deploy_revision` already owned every code location.

- `governance.yml` is `openlakeforge.io/v1beta2`: each data product is declared under its domain in
  `domains[].products` and no longer names a `domain`; a root `products:` list is rejected. Every derived name
  (`<domain>_silver`, `<product>_gold`, jobs, buckets) is unchanged. `olf project migrate` rewrites a `v1beta1` file
  (#917).
- `source.yaml` is `openlakeforge.io/v1beta1`, frozen with `governance.yml`; no field was removed or renamed.
  `olf project migrate` rewrites a `v1alpha3` source in the same run as `governance.yml` and changes no file if
  any descriptor cannot be migrated (#995).

### Fixed

- Trino keeps its HTTPS-only listener. #932 had moved Trino's `PASSWORD` authentication onto the plain HTTP
  port with `http-server.authentication.allow-insecure-over-http=true`, which does not enforce it: on a request
  Trino does not consider secure, the authenticators are skipped, so a request with no credential was accepted
  as whatever `X-Trino-User` it named and a password was refused with `Password not allowed for insecure
  authentication`. That also failed the Superset report import in the full local e2e. The change to Trino's
  transport is reverted, so ADR 0016's isolation of the DEV and PROD catalogs holds again; the local default
  issuer stays `local-ca`. `olf infra diagnostics collect` also writes the Trino coordinator's rendered
  configuration (`trino-config.txt`).
- `olf infra deploy` reindexes OpenMetadata search when it finds the index empty. OpenSearch has no volume, so a
  pod restart, an upgrade or a restore used to leave search empty while the entities survived (#909).
- `olf infra restore` reactivates each stage's restored project revision instead of building the current checkout,
  so code newer than the backup no longer replaces the restored pipelines and dashboards, and it no longer needs
  the checkout the backup was taken with. A revision whose image no longer exists fails the restore, naming the
  stage, revision and image (#930).

### Removed

- `olf infra k8s set-project-code-image`. The artifacts phase activates a
  ProjectRevision through `deploy_revision` and nothing else patches Dagster's image
  in place. Build and deploy with `olf infra deploy --phase artifacts`, or with
  `olf infra project image`, `olf infra project build` and
  `olf infra project deploy`.

- Platform state written before v0.3 is no longer supported. `olf` no longer reads the schema `2.0.0`
  provider contract that earlier releases left in Terraform state: it refuses it, naming the supported
  version, and the v2 reader is removed (#114). The `2.0.0` environment contract that `olf` exports to
  runtimes is unchanged.

### Migration

- Local and Azure bucket names changed (#993). `olf infra deploy` refuses to rename deployed buckets and lists them:
  the objects are not carried over and Polaris keeps the old locations. Run `olf infra backup` if you need the data,
  then `olf infra destroy` and `olf infra deploy`, or pass `--allow-stage-removal` to apply the rename over the
  existing platform and start with empty buckets. See
  [Back up and restore](docs/guides/backup-and-restore.md#renaming-buckets).
- A `governance.yml` on `openlakeforge.io/v1beta1` no longer loads. Run `olf project migrate --dry-run` to review the
  diff and `olf project migrate` to nest each product under its domain; it keeps comments and refuses, changing no
  file, on an unknown domain, a duplicate product id or a layout it cannot rewrite safely.
- A `source.yaml` on `openlakeforge.io/v1alpha3` no longer loads. `olf project migrate` rewrites its version
  line (see the `governance.yml` entry above).
- A local profile that declared `spec.access: {}` or omitted `issuer` and relied on HTTPS now gets plain HTTP routes.
  Set `spec.access.issuer: local-ca` to keep HTTPS and `olf infra access trust`. Run `olf infra deploy` to apply the
  change; re-register the GitHub App (`olf infra secrets rotate github-app`) afterwards, because its callback URL
  names the scheme.

- If `olf` reports provider contract schema `2.0.0` as unsupported, the platform state predates v0.3,
  and its shared services still run in the `lakehouse` namespace. The platform apply refuses to
  replace that namespace, because it would destroy the SeaweedFS, PostgreSQL and Polaris data inside
  it. Either migrate that data by hand into the current shared namespace (`olf-system` by default)
  and then run `olf infra deploy --phase platform` from a current release, which writes a schema
  `3.0.0` contract; or, to start over and lose that data, run it with `--allow-stage-removal`.
- In a project's `lakehouse_code/` (for example `definitions.py`), replace
  `openlakeforge_domain` with `openlakeforge_core` in every import.
- A requirement on `openlakeforge-domain-model` becomes `openlakeforge-core`.
- In a project's `lakehouse_code/`, replace `libs` with `openlakeforge_runtime`
  in every import (`from libs.product_dagster import ...` becomes
  `from openlakeforge_runtime.product_dagster import ...`), and likewise in any
  `python -m libs.<module>` command.

## [0.5.1-alpha.2] - 2026-11-02

The platform surface: a platform API, a Platform CLI that signs people in
through Dex and acts as them, and per-person data access through Trino and
Polaris. `olf` splits into infrastructure, common and platform commands
(ADR 0020, ADR 0021), and the service clients move into a third published
package, `openlakeforge-lakehouse-services`.

0.5.1-alpha.1 was tagged in error and never published; this is the
first 0.5.1 release, and its notes include everything listed for it.

### Added

- `olf login`, `olf whoami` and `olf logout`: the Platform CLI signs a person
  in through the deployment's Dex (Authorization Code with PKCE and a
  loopback listener) and keeps the session under `OLF_HOME`. The identity
  contract gains the `olf-cli` public client, and the perimeter accepts its
  bearer tokens (ADR 0020).
- `olf query`: a person's own SQL through Trino's query route with their
  token. Trino accepts people's Dex tokens, each stage gets a people catalog,
  and Polaris maps each person to roles and grants from the role model's
  per-person data-access matrix, so what a person reads and writes is decided
  by Polaris (ADR 0019).
- The platform API (`packages/platform-api`, image `platform-api`), deployed
  behind the perimeter at `/api` on the local provider. It validates every
  token itself and checks each route against a permission matrix kept as
  data (ADR 0021):
  - reads: a stage's Dagster jobs, runs and run (data-engineer and above),
    its archived pod logs (data-engineer and above), and OpenMetadata domains
    and data products with the caller's own token (viewer and above). A
    person OpenMetadata has never seen is registered on first use;
  - writes, DEV only: launching a run, and importing a report as a non-admin
    Superset service user. Exporting a report works on every stage. Every
    state-changing request stores an audit record with a write-only key
    before it acts, and answers 503 without acting if it cannot;
  - an upload never brings a database: the import is sparse, so a report
    cannot replace or reconfigure a stage's Trino connection.
- Platform CLI commands as clients of the platform API: `olf jobs list`,
  `olf runs list|show|launch`, `olf logs`, `olf domain list`,
  `olf product list` and `olf report import|export`. Each runs with no
  kubeconfig and no infrastructure credential.
- `openlakeforge-lakehouse-services`, a third PyPI package holding the
  Dagster, OpenMetadata and Superset clients, report import and export,
  governance deployment and the log-archive reader, shared by `olf` and the
  platform API.
- `query.size` and `storage.size` in the Deployment Profile: Trino workers
  and memory follow `release/query-sizes.yaml`, and SeaweedFS volumes follow
  `release/storage-sizes.yaml`, growing in place on expandable storage
  classes.
- A stage declares the ports its sources reach in
  `spec.stages.<stage>.source_egress.ports`, and its run pods get egress to
  them (#660).
- `olf product run` and a run tag ask one run for a full refresh; a Bronze
  full refresh rebuilds Silver.
- Each Bronze resource declares its load mode in `source.yaml`
  (`resources[].load`): `full`, the default, or `incremental` with a `cursor`
  and a `primary_key`. `olf check contracts` rejects a Silver entity whose
  Floe write mode does not fit it (#342, #343).
- `libs.bronze_dlt.load_dlt_source` runs a dlt source as `source.yaml`
  declares: a full resource replaces its Bronze files, an incremental one
  appends only the rows past its cursor, and a load whose connector cursor is
  not the declared one fails (#342).
- Agent skills under `skills/`, in the open Agent Skills format, starting
  with `deploying-openlakeforge`: any coding agent that loads `SKILL.md`
  files can install `olf`, deploy, inspect, troubleshoot and tear down a
  stack. Install them with `npx skills add OpenLakeForge/openlakeforge`.
- `olf check skills` resolves every `olf` command a skill shows against the
  real command tree and its options, checks the frontmatter against the Agent
  Skills specification, and keeps links inside the skill directory. It runs
  in `olf check all` and on every pull request.
- `source.yaml` accepts an optional `runtime` block naming the settings
  (`config`) and credentials (`secrets`) a source's loader reads, as key names
  only. Each stage binds the values in a ConfigMap `olf-source-<source>` and a
  Secret `olf-source-<source>-credentials`, which reach dlt as
  `SOURCES__<SOURCE>__<KEY>` (#546).
- A product job puts the stage bindings of the sources it loads on its run
  pod, as ConfigMap and Secret key references, and an activation is refused
  while the stage lacks one; the check reads Secret key names, never values
  (#546).
- `libs.bronze_dlt.bronze_pipeline` runs a dlt source into the stage's
  Bronze bucket, with its incremental state stored there under a
  `<stage>__<source>` pipeline, so DEV and PROD cursors never mix (#546).
  The project-code image installs `dlt[s3]` for that bucket, with `boto3`
  pinned to 1.43.117, the newest `botocore` that `s3fs`'s `aiobotocore`
  accepts. `aiohttp`, which `s3fs` brings in, is held at 3.14.4 or later
  for CVE-2026-111064, CVE-2026-111066 and GHSA-2g87-pp6c-29x5.
- `libs.bronze_incremental`, the read side of an incremental connector:
  `newest_first_pages` for an API that sorts by modification time but cannot
  filter on it (stops at the cursor, backfills its page budget on a first run,
  fails rather than skip items when the budget runs out), `keyset_batches`
  for a table with an increasing key (a bounded slice per run), and
  `sql_engine` for a database source's bindings. A new guide, *Load an
  external source incrementally*, walks through a connector built on them.
- `olf source new --kind api|sql` scaffolds an incremental source: each
  resource declared `load: incremental` (`--cursor`, `--primary-key`), the
  `runtime` keys the kind reads, and a connector on `libs.bronze_incremental`.
  `olf domain new` gives an incremental input a Parquet `sources.yml` entry and
  an entity that reads new files and merges them on the primary key.

### Changed

- The project-code image pins `floe-python` 0.8.9. A domain Job opens each
  existing Iceberg table with one catalog call instead of three, lists its
  entities' inputs on the worker pool, and no longer slows down as a table's
  overwrite history grows (OpenLakeForge/floe#1129).
- Commands that need cluster or cloud permissions live under `olf infra`
  (`deploy`, `destroy`, `doctor`, `forward`, `project build|deploy`,
  `report import|export` and the rest); commands that need none stay at the
  top level. Each earlier top-level path still works as a hidden alias that
  prints where the command moved (ADR 0020).
- `governance.yml` is the only project descriptor; `lakehouse.yaml`, its
  schema and its loader are gone, and `olf init` and the scaffold maintain
  `governance.yml`.
- Credentials are created in-cluster instead of in Terraform state: the
  SeaweedFS S3 keys and auth config, the OpenMetadata admin password (no
  longer the literal `admin`) and the AWS RDS credentials.
- AWS and Azure deploy the pinned example project image, and an immutable
  revision takes that published image as its input; the cloud Superset image
  build and registry are gone.
- A service client waits out a 429 (up to three times, honouring
  `Retry-After`) instead of failing a deploy.
- Floe 0.8, the Python core, runs inside the project-code image
  (`floe-python` 0.8.8, `dagster-floe` 0.4.3). The code location builds the
  Floe manifest in memory from the project's contracts and a profile it
  renders for its own stage, and each domain runs as one Kubernetes Job on the
  same image, which receives that profile as text and runs plain `floe`: a
  whole-domain run passes `--domain`, a partial one only the entities it
  needs. Terminating a Dagster run, or its timeout, deletes the domain's Job.
  Each Job requests 500m CPU and 1 GiB and is limited to 6 GiB of memory,
  room for Floe's 4 GB DuckDB cap. Its Silver lineage events name the Dagster
  run as their parent, and the Job and its pod carry a `dagster/run-id` label. There is no Floe runner image, no Job per
  entity, and no generated, published or versioned manifest (#533, ADR 0006).
- A domain's Floe Job writes up to four entities at once (`parallel`
  orchestration, `max_concurrent_entities: 4`) instead of one after another.
  Floe never runs two entities that write the same table together, and runs
  merge entities one at a time, so at most one DuckDB merge shares the Job's
  memory. The same limit is each product job's step concurrency.
- The Silver contracts are one Floe project: `lakehouse_code/silver/floe.yml`
  with named Bronze sources in `silver/sources.yml`, and per domain a
  `_domain.yml` of sink defaults plus one file per entity. `olf domain new`
  and `olf product new` write this layout. Each Silver asset depends on the
  Bronze resource its entity reads, and its quarantined rows are the asset
  `<domain>/rejected/<table>`.
- Silver runs on AWS Glue stages: each domain writes into its stage-prefixed
  Glue database (`overwrite` and `append`; merges need a REST catalog).
- Stage activations are written as `ACTIVATION.json` schema 2, without a Floe
  manifest revision; schema-1 records still read and verify as published.
  `olf project status --json` no longer reports `floe_manifest_revision`.
- Floe run reports of an activated stage are written under its own
  `activations/<stage>/` prefix, and Silver assets carry their row, accepted
  and rejected counts again.
- A dbt `profiles.yml` is no longer part of a project revision, and the
  reference products no longer track a rendered copy. `olf dbt parse` and
  `olf check dbt` render the profile into a temporary directory, so running
  them no longer changes the next `olf project build` (#546).
- dbt reads its connection from the run pod's environment. One profile,
  `libs/dbt/profiles/trino.yml`, replaces the `local`, `aws` and `azure`
  templates; every stage value in it is an `env_var()` reference with no
  default, so an unset variable fails the run instead of reaching the DEV
  catalog. The image bakes each product's manifest once with placeholder
  names and no longer depends on the provider. Each run re-parses with its
  stage's values and uploads its own manifest, run results and log rather
  than the baked manifest (#546).
- The reference products' `dbt_project.yml` and `sources.yml`, and those
  `olf product new` writes, read the stage catalog with no `lakehouse_dev`
  fallback. A scaffolded product's Silver source now carries the stage
  schema prefix as the reference products do, so it resolves on an AWS
  stage (#546).
- Activation puts only the contract values the project-code runtime reads on
  the code location and its run pods, rather than every `OPENLAKEFORGE_*`
  variable in the operator's environment, and takes `OPENLAKEFORGE_STAGE`
  from the activation itself. Bronze loads read
  `OPENLAKEFORGE_STORAGE_BRONZE_BUCKET`, with no `lakehouse-bronze` fallback
  (#546).
- The project-code image pins `floe-python` 0.9.0 and `dagster-floe` 0.5.0.
  For entities with `incremental_mode: file`, an empty source prefix now
  finishes with nothing pending instead of failing the run, and with
  `source.partitioning` the state file no longer grows with every ingested
  file (OpenLakeForge/floe#1139, #949). The manifests dagster-floe builds move
  to `spec_version: "0.9"`; `floe.yml` files at `version: "0.8"` load
  unchanged.

- A `bronze` full refresh re-ingests Bronze instead of re-extracting it: Floe
  rebuilds Silver from every Bronze file and dbt rebuilds Gold, while the
  sources' cursors and Bronze files are left as they are. Re-extraction had
  replaced a source's history with whatever its connector could still fetch.
  `libs.bronze_dlt.load_dlt_source` loses its `full_refresh` argument, and a
  loader's contract is `load_<source>_entities_to_bronze(resources)`.

### Fixed

- dbt incremental models no longer fail on their second run with "Failed to
  drop view '<model>__dbt_tmp'". Trino drops Iceberg views and tables as a
  purge, which Polaris refused; its `DROP_WITH_PURGE_ENABLED` feature is now on.
- Floe merge write modes no longer download DuckDB extensions at run time,
  which failed in Floe Jobs with no egress: the project-code image ships
  `httpfs`, `aws`, `iceberg` and `avro` for its DuckDB (#725).
- `olf infra project build` no longer reads a Python secret passthrough
  (`password=password`, `password: str`) as an embedded credential (#659).
- On `local`, `olf infra project image` pushes to the profile's
  `spec.project.image.repository`, and refuses to push edited project code
  over OpenLakeForge's example image (#661).
- dlt Bronze loads no longer fail on a platform deploy with "OPENLAKEFORGE_STAGE
  is not set". The Dagster module now exports the stage to its pods, as
  project activation already did, so `olf infra deploy --phase artifacts`
  gives run pods the stage that names each dlt pipeline and its state.
- A run launched after `olf infra project deploy` no longer uses the previous
  revision's image. Activation reloads every code location through the stage
  webserver and waits until each reports the activated digest, restoring the
  previous release if one does not (#740).
- Floe Jobs get `AWS_REGION` and, on self-hosted storage, skip the EC2
  metadata lookup, which had cost about 4 s per entity on kind.
- Trino's `query.max-stage-count` now reaches `config.properties` from
  `release/query-sizes.yaml`. The Trino chart reads free-form properties only
  from its top-level list, so the coordinator-level list it was rendered into
  was ignored and the server kept the default of 150 stages (#706).
- `olf check project-code --repo-root <project>` parses a customer
  repository's dbt products. Each `packages.yml` reaches the shared
  `openlakeforge_dbt` package through `OPENLAKEFORGE_DBT_PACKAGES_DIR`, which
  olf and the project-code image set to the distribution's `libs/dbt`, and the
  check renders the project's own dbt profiles into its cache instead of
  reading the distribution's baked ones (#627).
- The reference CSV Bronze loader streams each file to the Bronze bucket
  with a managed multipart upload instead of parsing every row into memory
  and rebuilding the file; it counts rows in one pass. The object is now the
  source file byte for byte, so original line endings are kept (#756).
- The Trino coordinator's memory limit is 4Gi in every query size, with the
  2G heap unchanged: at 3Gi the kernel OOM-killed it during a large Gold
  rebuild, because off-heap memory did not fit beside the heap (#755).
- `olf check dbt` passes on products with incremental models: they are
  parsed (refs, sources, Jinja) but no longer compiled, because
  `is_incremental()` needs a warehouse connection the check does not have
  (#752).
- `olf infra project deploy` on `local` pulls a private project image with
  the developer's own Docker credentials: OLF's scoped `DOCKER_CONFIG` no
  longer leaks into the environment the pull reads (#754).
- Pre-loading digest-pinned images into kind no longer fails on hosts whose
  kind nodes have no egress: the imported image is tagged with its digest
  name instead of re-pulled with `crictl pull` (#757).
- A platform apply re-imports Kubernetes resources that a failed create left
  in state with a null identity, which made every later refresh abort with
  "Unexpected Identity Change" (#759).
- The local NetworkPolicy canary also requires an allow rule to admit
  traffic, so a dataplane that only drops is refused up front instead of
  surfacing later as storage and DNS timeouts (#622).

### Removed

- `olf floe render-profile|generate-manifests|revision`, `olf artifacts
  upload-manifests`, `libs/floe/profiles/`, and the generated manifests under
  `silver/<domain>/contracts/floe/manifests/`. The runtime patch of
  `floe_dagster.assets._fsspec_read_text` for S3-compatible stores is gone.
- The provider-contract fields `floe_manifest_*`, `floe_report_base_uri` and
  `domain_floe_manifest_uris`, their Terraform outputs and Dagster env, and
  the bucket-root `floe/manifests|revisions|reports` storage grants.
- The `PROJECT_CODE_DBT_PROFILE_ENV` image setting and the
  `OPENLAKEFORGE_DBT_TARGET`, `OPENLAKEFORGE_DBT_PROFILE_ENV` and
  `DBT_PROFILES_DIR` variables on Dagster pods. The dbt profile no longer
  depends on the provider (#546), so nothing reads them.

### Migration

- Call infrastructure commands as `olf infra <command>`. The old top-level
  paths keep working for now and print the new one, except `olf query` and
  `olf report import|export`, which are now platform commands that act as
  the signed-in person: use `olf infra query` and
  `olf infra report import|export` for the workload path.
- Delete `lakehouse_code/lakehouse.yaml`; `governance.yml` must declare the
  project's domains and products.
- Register a PyPI trusted publisher for `openlakeforge-lakehouse-services`
  (environment `pypi-lakehouse-services`) before publishing from a fork.
- Move each domain's `<domain>.yml` into `_domain.yml` plus one file per
  entity, and declare its Bronze sources in `silver/sources.yml`; the seed
  `sales` and `supply_chain` domains show the shape. Delete
  `contracts/floe/manifests/`.
- The upgrade is one-way: a deploy never rolls a stage back to an activation
  made before Floe 0.8. If its pointer fails to commit over one, the new
  release stays installed and the deploy asks to be rerun.
- Dagster asset keys of Floe's quarantined rows move from
  `<domain>/<table>_rejected` to `<domain>/rejected/<table>`; their history
  stays under the old keys.
- Delete any `lakehouse_code/gold/<product>/dbt/profiles.yml` from version
  control; OpenLakeForge renders it for each stage.
- In each `lakehouse_code/gold/<product>/dbt/packages.yml`, replace
  `local: ../../../../libs/dbt/openlakeforge_dbt` with
  `local: "{{ env_var('OPENLAKEFORGE_DBT_PACKAGES_DIR') }}/openlakeforge_dbt"`.
  `olf check dbt` and `olf check project-code` refuse the old path and name
  the files that still use it. A plain `dbt` run outside olf needs the
  variable set to the distribution's `libs/dbt`.
- A Bronze loader that took `full_refresh` and passed it to
  `load_dlt_source` drops the argument: the runtime calls
  `load_<source>_entities_to_bronze(resources)` only.

## [0.5.0-alpha.1] - 2026-10-23

The identity and authorization release (Milestone 5). People sign in with
GitHub through Dex, their GitHub team decides their role, and a perimeter at
the ingress decides which services each role reaches. Authorization is at the
service level: nothing below Superset and OpenMetadata applies a per-user data
rule. The first run is simpler: plain HTTP and no sign-in by default. The AWS
and Azure deployments still publish no routes and are reached with
`olf forward`.

### Added

- GitHub sign-in through Dex. `spec.identity` takes `issuer: github` with the
  organisation, a map of canonical roles (`platform-admin`, `data-engineer`,
  `analyst`, `viewer`) to team slugs, and `oauth_app_secret_ref`; or
  `issuer: external` for your own OIDC issuer with a `role_claim` and
  `role_mapping`. The `identity.oidc` provider contract carries the issuer to
  every consumer (#24, #384, #388, ADR 0014).
- `olf github connect` creates the GitHub App through the browser (manifest
  flow) and stores its credentials in the Secret `oauth_app_secret_ref` names.
  `olf deploy` runs it inline when that Secret is missing, opens the browser on
  WSL, and ends with the sign-in steps. Dex explains a refused sign-in
  (#420, #428, #433, #438, #448).
- The oauth2-proxy perimeter: every service route is authorized at the
  ingress by role (`release/identity-roles.yaml`). Only `platform-admin` and
  `data-engineer` reach Dagster. The portal at the base domain lists the
  services your role reaches, has an Admin link and a Sign out button, and is
  served from the `openlakeforge-portal` image. Superset's Logout signs out of
  the platform (#176, #363, #431, #512, #528).
- Authentication off: a local profile without `spec.identity` publishes
  nothing beyond `*.localhost`, and Superset admits everyone as Admin.
- Plain HTTP by default. `olf init` and the repo profile declare
  `spec.access: {issuer: none}`; HTTPS with the local CA is `spec.access: {}`
  plus `olf access trust`. `issuer: none` is local-only (#399, #403, #417).
- Superset signs users in through the issuer and maps roles. OpenMetadata
  signs users in, a CronJob syncs its admins (`platform-admin`) and data
  stewards (`data-engineer`) from the GitHub teams every five minutes, and the
  local `admin` account is demoted once SSO is on (#25, #409, #427, #469, #518).
- Trino: the Web UI signs in through the issuer on HTTPS, or uses a fixed user
  on plain HTTP (Trino allows OAuth2 only over HTTPS). Trino serves HTTPS and
  workload clients (dbt, Superset, `olf e2e`) authenticate with a per-stage
  password; it is the default when `spec.access` is set. OLF-owned Jobs run
  the metadata ingestion (#26, #377, #425, #459, #471).
- `olf query` runs SQL against a stage's Trino catalog (#447).
- NetworkPolicy and RBAC: default-deny policies for `olf-system` and every
  stage namespace, driven by `release/network-flows.yaml`, with least-privilege
  service accounts. `olf deploy` first proves the CNI enforces policy, and the
  e2e holds flow and RBAC conformance tests (#46, #386, #392, #404, #408,
  #463, #466, ADR 0017).
- `olf break-glass` opens a time-boxed port-forward or shell (30 minutes by
  default, `--reason` required) and records each use; `olf status` lists
  recent uses. `olf secrets rotate` rotates a Dex client or the GitHub App
  (#178, #510, #519).
- Recovery drills in the local e2e: issuer outage and recovery, secret
  rotation, perimeter latency, and Trino stage-isolation probes
  (#176, #177, #516, #520).
- `olf e2e run --checks core|all` selects the check tier. Manual runs of the
  full local workflow default to DEV only; the nightly keeps DEV and PROD
  (#525, #526).
- `olf check docs` validates the docs manifest and every relative link
  (#439). The identity guides, roles reference and tutorial lesson 08 are new;
  the documentation is restructured for first-time users and the tutorial
  covers lessons 1 to 10 (#442, #444, #508).
- Credential scans of state, artifacts, diagnostics and logs, and a check
  that provider contracts carry no secret values (#181, #348, #365).

### Changed

- **Local hostnames are flat.** Stage routes are
  `<service>-<stage>.<base_domain>` (for example `dagster-dev.olf.localhost`),
  so one wildcard certificate covers them (#389, #395).
- **Local stage buckets are named `lakehouse-<stage>-<layer>`** in every
  stage; DEV was `lakehouse-<layer>` (#396, #401). Azure uses the same scheme.
- **A profile without `spec.access` has no ingress**: no Traefik, local CA or
  portal, and services are reached with `olf forward`. Likewise, no
  `spec.identity` deploys no issuer and no perimeter. Block presence is the
  switch (#406).
- **The default AWS cluster name is `eks-openlakeforge`**, was
  `limited-eks-openlakeforge-poc`. With `AWS_CLUSTER_NAME` unset, `olf` keeps
  the name an existing foundation's Terraform state records, so no migration
  is needed (#514).
- Trino keeps writing after a Polaris restart; `olf report export` writes a
  stage-neutral Superset bundle; the local Superset image is tagged by content
  so a change rolls the pods; `olf deploy` preloads the catalog's images into
  kind and retries after a failed release (#412, #416, #430, #456).
- Dependencies: certifi 2026.10.19 (#509). New pins: Dex v2.46.0, oauth2-proxy
  v7.15.5 and the portal image 0.3.0.

### Removed

- Keycloak, `spec.identity.smtp` and the `OLF_SMTP_*` variables: Dex and
  external issuers are the only identity options. Keycloak and `olf users`
  (invite, grant, revoke) were never in a tagged release; roles now come from
  GitHub teams (#331, #383, #419).

### Migration notes

- A profile with no `spec.access` used to get the HTTPS ingress. It now has
  none. To keep the 0.4 behaviour, add `access: {}` and run `olf access trust`;
  for plain HTTP, add `access: {issuer: none}`.
- Update bookmarks and scripts: `dagster.dev.olf.localhost` is now
  `dagster-dev.olf.localhost`. Trino and OpenMetadata keep
  `trino.<base_domain>` and `openmetadata.<base_domain>`.
- Recreate the local cluster: `olf destroy --provider local`, then
  `olf deploy`. The DEV buckets are renamed and Polaris keeps the storage
  locations its warehouse was created with, so an in-place apply leaves the
  catalogs on the old buckets.
- Without `spec.identity` on `*.localhost`, everyone who reaches Superset is
  Admin and OpenMetadata keeps its default login. To require sign-in, add
  `spec.identity` (with `spec.access`), create the GitHub App with
  `olf github connect`, and map teams to roles. `external` needs your own
  client Secrets; see ADR 0014.
- A profile that sets `base_domain` outside `.localhost`, or targets AWS or
  Azure with `spec.access`, now requires `spec.identity`. AWS and Azure
  profiles without `spec.access` need none.
- With `spec.access` set, Trino workload clients need passwords: callers
  outside `olf` that query Trino directly must use the HTTPS listener and the
  stage's credential Secret (ADR 0016). Without `spec.access` it stays off.
- `olf superset deploy-reports` and `olf superset export-reports` are still
  deprecated aliases of `olf report import` and `olf report export`.

### Known limitations

- **Dagster has no per-user authorization.** Dagster OSS has no native
  authentication or authorization. The perimeter decides who reaches it: only
  `platform-admin` and `data-engineer` hold the Dagster grant. Anyone admitted
  has the full Dagster capability, including launching any job and reaching
  the credentials its run pods hold, so assign `data-engineer` only to people
  you would trust with that. Callers inside the cluster (`olf e2e`, and any
  pod) reach Dagster without a session through its cluster-internal Service;
  that path is bounded by the stage namespace's default-deny NetworkPolicy and
  Kubernetes RBAC, not by authentication. See
  [identity-callers.md](docs/architecture/identity/identity-callers.md#dagster-boundary).
- **No data-level authorization.** A user's role decides which services they
  reach, not which data they read. Superset connects to Trino as one shared
  identity per stage, so Trino and the catalog never see the end user. Superset
  limits `analyst` and `viewer` to the Gold schemas, but nothing below it
  enforces that. Do not load data of differing sensitivity into a deployment
  whose users should not all see it. Stage separation (DEV cannot read PROD)
  holds against a forged caller name only while Trino workload authentication
  is on, which is the default with `spec.access`. Per-user data access is
  assessed in
  [ADR 0019](docs/adr/0019-data-plane-authorization-deferral.md) and is not
  part of this release.
- Workstation-local only for sign-in and NetworkPolicy. AWS and Azure keep
  port-forward access, publish no routes and have no perimeter or policies;
  the AWS secure reference is v0.6-beta.
- Plain HTTP mode is for `*.localhost`. Trino's Web UI uses a fixed user
  there, and the perimeter alone gates the route.
- The Trino workload password reaches the Dagster webserver and daemon pods,
  not only run pods, and a missing principal Secret fails with a 401 rather
  than naming the Secret (#521).
- The issuer-outage drill's recovery timer starts after the second ingress
  query and snapshots only ingress names and rules, and the
  recovery-timings status in the sessions document predates the recorded drill
  (#521).
- On WSL2 with `networkingMode=Mirrored`, Docker's userland proxy can hang
  connections to ports published on `127.0.0.1`. Setting
  `"userland-proxy": false` in Docker's `daemon.json` fixes it.

## [0.4.0-alpha.1] - 2026-10-07

The secure service access release (Milestone 4), on the local workstation.
Enabled user-facing services are reached at stable HTTPS URLs through one
ingress with a local certificate authority, without port-forwarding. The
ingress listens on `127.0.0.1` only; `spec.access.base_domain` changes the
host names, but serving a private network or another machine needs a
non-loopback adapter, which does not exist yet. Authentication arrives in
v0.5-alpha: v0.4 is private evaluation infrastructure, not a shared
production release. The AWS secure reference moved to v0.6-beta.

### Added

- The `access.ingress` provider contract: `shared.access` carries the base
  domain, the certificate issuer, the TLS mode and one route per enabled
  user-facing service. Internal endpoints and disabled capabilities cannot be
  routed, and each route is bound to its own stage label (#264, #308,
  ADR 0013). The Deployment Profile gains `spec.access.base_domain` (default
  `olf.localhost`) and `spec.access.issuer` (default `local-ca`).
- The local ingress adapter: Traefik and cert-manager in `olf-system`, a
  stable `local-ca` ClusterIssuer that survives re-deploys, and kind host
  ports 80/443 on `127.0.0.1`. `olf deploy` waits for a probe certificate, so
  a broken CA fails the deploy (#265, #310).
- Stage routes: `https://dagster.<stage>.<base_domain>` and
  `https://superset.<stage>.<base_domain>` per stage,
  `https://trino.<base_domain>`, and `https://openmetadata.<base_domain>`
  when governance is enabled, with one wildcard certificate per stage
  (#266, #314).
- `olf access trust` exports the local CA and prints the trust steps for
  Linux, macOS and the Windows store under WSL2. `olf status` lists the
  resolved URLs and any certificate that is not Ready. olf's own clients
  reach services through the ingress with the local CA and pinned loopback
  resolution: no `/etc/hosts` edits, no disabled verification (#267, #318,
  #268, #322).
- Ingress preflight: a local deploy stops before Terraform runs if the
  issuer is unsupported or `127.0.0.1:80/443` is taken. The full local e2e
  adds a Traefik restart drill and a certificate renewal drill, and the
  nightly uploads their evidence (#268, #322).
- `olf report export` / `olf report import`, next to `olf report validate`:
  dashboards are exported by uuid or slug, so renaming one no longer breaks
  re-export, and import/export go through the Superset REST API instead of
  `kubectl exec` (#281, #282, #303, #315).

### Changed

- Terraform toolchain 1.8.5 → 1.16.4; roots require `>= 1.10.0` (#269, #296).
- mypy now checks every module of `tools/olf`; the exemption baseline is gone
  (#189, #286–#291, #301–#311, #321).
- `provider_contracts`, `commands/checks`, `auth` and `contracts_check` are
  split into packages along their existing boundaries, with no behaviour
  change (#191, #293, #294, #302, #305).
- The roadmap document is removed: GitHub milestones are the plan, and the
  lifecycle stages moved to `docs/release/releasing.md` (#292).
- Dependencies: pyjwt 2.15.0 (#261) and urllib3 2.8.0 (#260), which close the
  16 open Dependabot security alerts on `tools/olf/uv.lock` (1 critical,
  7 high).

### Fixed

- `olf project deploy` can pull revision images from private registries:
  digest-pinned images are now resolvable inside kind nodes (#280, #300).
- OpenMetadata's first catalog crawl waits for Trino on a fresh apply
  (#277, #297).
- `olf e2e run` works from the exported contract file without platform
  Terraform state, and reads Dagster code locations for the stage under test
  (#278, #295).
- `olf platform contract` and the project commands exit with a clean message
  instead of a traceback on contract and toolchain errors (#279, #299).
- The doctor commands no longer provision a managed toolchain behind the
  host-mode setting, which made `test_cloud_provider` flaky (#233, #298).
- The nightly uploads the rendered provider contract even when it differs
  from the conformance fixture, and the fixture now matches the ingress
  contract (#341).

### Migration notes

- Recreate the local cluster: the new port mappings apply only to a new kind
  cluster. Run `olf destroy --provider local`, then `olf deploy`. Host ports
  80 and 443 on `127.0.0.1` must be free.
- After the first apply with Terraform 1.16.4, local state can no longer be
  read by Terraform 1.8.5.
- `olf superset deploy-reports` and `olf superset export-reports` are
  deprecated aliases of `olf report import` and `olf report export`.
  `SUPERSET_DASHBOARD_TITLE` now fails with a pointer to
  `SUPERSET_DASHBOARD=<uuid or slug>`, which a draft bundle's first export
  requires. `SUPERSET_REPORTS_MOUNT_PATH` is gone, and report import/export
  read `SUPERSET_ADMIN_PASSWORD` (default `admin`, matching the Terraform
  default).
- Removed: the Terraform outputs `dagster_webserver_service_names`,
  `dagster_code_location_name` and `dagster_code_location_names` (#313,
  #316), the Superset `superset-reports` volume, and `reports_mount_path`
  from the analytics contract (#319, #320).
- Port-forwarding is a development fallback: set `OLF_PORT_FORWARD=1`.
- After `olf access trust`, trust the exported CA once in your browser's
  store. Under WSL2 that is the Windows store.

### Known limitations

- No authentication or authorization: anyone who can reach the ingress can
  use Dagster, Superset and Trino. Keep v0.4 on loopback or a private
  network. Login arrives in v0.5-alpha (#176).
- Workstation-local only. AWS and Azure keep port-forward access; the
  AWS secure reference is v0.6-beta (#274). Only the `local-ca` issuer is
  supported, so there are no public or ACME certificates yet.
- Plain HTTP on port 80 returns 404 rather than redirecting to HTTPS.
- On WSL2 with `networkingMode=Mirrored`, Docker's userland proxy can hang
  connections to ports published on `127.0.0.1`. Setting
  `"userland-proxy": false` in Docker's `daemon.json` fixes it.

## [0.3.0-alpha.1] - 2026-10-01

The deployment profiles, stages and promotion release (Milestone 3): one
Deployment Profile describes shared DEV, optional UAT and PROD stages on one
cluster, each stage gets its own storage, catalog, query access and Dagster
(and Superset when it enables analytics), and one immutable project revision
is built once and promoted
unchanged from DEV to PROD without copying data or runtime state.

### Added

- Deployment Profile v1: the project-root `openlakeforge.yaml` declares the
  provider, preset, and the enabled stages with their analytics/governance
  capabilities; `olf profile validate` and `olf profile resolve --json`
  expose the resolved topology, and unknown fields or versions fail closed
  (#113, ADR 0011).
- Provider contract v3 and stage data-plane isolation: every stage has its
  own Bronze/Silver/Gold buckets, `lakehouse_<stage>` catalog, Trino catalog
  and runtime identity, and DEV-generated configuration cannot reach PROD
  objects (or the reverse); multi-stage isolation is verified at runtime on
  local (#153, #114, ADR 0003).
- The profile-driven lifecycle: `olf platform plan|apply -f` deploys the
  static platform for every enabled stage; `olf project image -f` builds and
  pushes the project-code image, `olf project build --project --image`
  publishes one revision, `olf project deploy -f --stage --revision`
  activates that exact revision in a stage, idempotently, and `olf project
  status -f [--stage]` reports it (#115).
- Isolated Dagster per stage, with recurring product schedules only in PROD
  and created stopped (#134); deterministic DEV Bronze seeded from project
  CSV fixtures (#116); stage-aware Superset report export and import, with
  report bundles carried in the immutable revision (#130).
- One shared OpenMetadata with stage-qualified roots
  (`<service>.lakehouse_<stage>`, `dagster_<stage>`, `superset_<stage>`) and
  stage-scoped reconciliation (#131, #211, #237). On the local provider every
  governed stage emits its own OpenLineage under its own namespace, and its
  lineage resolves only to its own tables (#252, #257).
- `olf init` renders the project's Deployment Profile from `--stages`
  (DEV by default), `--preset` and `--name`, validated before it is written,
  and `olf init --profile-only` adds one to an existing project (#259).
- `olf platform contract -f` exports the applied provider contract, and
  `OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE` points `olf project build`,
  `deploy` and `status` at that copy instead of the platform's Terraform
  state (#253).
- Reference CI/CD: the `build-revision` and `deploy-stage` composite actions
  and a documented promotion workflow through DEV, optional UAT and PROD
  (`docs/reference/ci-cd.md`) (#254, #119).
- A multi-stage nightly conformance gate: from an `olf init` project on the
  freshly built wheel, it applies a full DEV+PROD profile, promotes one
  revision, and asserts cross-stage isolation, disjoint Dagster run state,
  no data copied by promotion, stage-qualified OpenMetadata roots, per-stage
  lineage, and that removing a stage needs `--allow-stage-removal` (#155,
  #208, #232, #242, #244, #245, #247, #255).
- The local platform Terraform root is stage-aware: it takes the resolved
  `DeploymentTopology` as typed inputs and provisions one shared `olf-system`
  namespace plus one `olf-<stage>` namespace, runtime service account, and
  isolated metadata database per enabled stage. Dagster and Superset are
  `for_each` instances over the enabled stages instead of single module
  blocks; PostgreSQL, SeaweedFS, Polaris, Trino, and OpenMetadata keep exactly
  one Terraform owner (#133, ADR 0002).
- `olf deploy`/`plan`/`status`/`forward`/`e2e run` take `--stage` (default
  `dev`), and `olf deploy`/`plan` take `--allow-stage-removal`: an apply that
  would drop an already-deployed stage — deleting its namespace, services, and
  credentials — now fails closed without it. The guard reads both the applied
  `stage_names` output and the namespaces still labelled as this deployment's,
  so it holds when Terraform state is missing and the drift reset would
  otherwise tear the stage down by label. A removed stage's databases stay
  on the shared PostgreSQL server, so re-enabling it reuses its existing run
  history (#133).

- `olf project build --project P --image REF` computes and publishes an
  immutable, content-addressed `ProjectRevision` covering descriptors, Floe
  contracts, dbt, Dagster orchestration code, report assets when present,
  the project-code image digest, and the distribution version; `olf project
  revision inspect|verify` read a published revision without rebuilding
  source (#154, ADR 0012).

### Changed

- OpenMetadata moves from 1.12.10 to 1.13.6. 1.13 removed its Iceberg
  connector, so the lakehouse database service (still named `polaris`, or
  `aws_glue` on AWS) is now a Trino service, crawled as a read-only
  `openmetadata` Trino user across every governed stage's catalog; the
  Polaris OAuth token workaround is gone (#252).
- `olf e2e run` takes `-f/--file`, the Deployment Profile path every other
  profile-driven command already accepts. It names the profile the deployment
  was applied from, so validation resolves the topology the v3 contract
  recorded instead of re-resolving the project root. The nightly local e2e,
  and the documented local workflow now derive
  their topology from one profile file on both the deploy and the validate
  side; the documented `olf deploy --profile slim|full` steps drop the
  deprecated shorthand, whose `legacy` topology no profile file can name. The
  three `deployment.*` contract-mismatch errors name both values.

- The local stack no longer runs in one `lakehouse` namespace. Shared services
  move to `olf-system` and stage services to `olf-<stage>`, and every service
  endpoint in the provider contract is namespace-qualified. Upgrading a v0.2
  local deployment means `olf destroy --provider local` followed by a fresh
  deploy -- destroying first is what releases the cluster-scoped objects a
  chart owns (SeaweedFS' ClusterRole among them), which a new release in
  another namespace cannot adopt. Namespaces are derived from the profile
  on every provider (`--namespace` is rejected), and the `aws-poc` and
  `azure-poc` roots use the same `olf-system` and `olf-<stage>` namespaces
  (#133, #114).
- The `azure-poc` root's PostgreSQL databases moved to the same typed
  `databases` list the local root uses. Their names, users, and Secret names
  are unchanged, but the Terraform addresses are keyed now, so an
  already-applied POC stack needs the same destroy-then-redeploy as local
  rather than an in-place upgrade: a `moved` block cannot name an address
  whose key comes from a variable (#133).
- Turning a capability off is now reconciled, not just skipped. A stage that
  drops `governance` has its replicated `openmetadata-ingestion-bot` Secret
  deleted rather than merely no longer refreshed -- the copy already there
  stays a valid credential otherwise -- and turning off the last `analytics`
  stage removes the Superset dashboard service and its ingestion pipeline from
  OpenMetadata instead of leaving governance pointed at a service the same
  apply destroyed (#133).
- `olf destroy --provider local --phase foundation` discovers namespaces by
  the `openlakeforge.io/profile` label as well as from the topology, so a
  stage disabled in the profile but still deployed blocks the cluster
  deletion. `--force` remains the way past it (#133).
- A Deployment Profile's `metadata.name` must now be a valid Kubernetes label
  value: at most 63 characters and ending in an alphanumeric character. It
  becomes the `openlakeforge.io/profile` label on every namespace the
  deployment owns, so a name like `acme-` used to validate and then fail the
  apply that creates them (#133).
- `--profile slim|full` is now an explicit, deprecated single-DEV shorthand.
  With no `--profile`, the project-root `openlakeforge.yaml` Deployment
  Profile decides which stages and capabilities are deployed; a project with
  no profile file falls back to the same single-DEV shorthand, and an invalid
  profile fails closed (#133, ADR 0011).
- `olf.contracts.load_provider_contracts` returns a provider-contract v3
  payload instead of refusing it; `build_contract_env` resolves it against a
  `DeploymentTopology` and an explicit stage (#133, ADR 0003).
- `olf revision compute|publish|activate|verify` (the v0.2 Floe
  runtime-artifact revision) moved to `olf floe revision ...`, freeing the
  top-level `revision` name for the new project revision.
- `libs/product_dagster.py` prefers the stage-activated runtime
  `OPENLAKEFORGE_FLOE_MANIFEST_REVISION` over the value baked into the
  project-code image at build time, so one image digest no longer requires
  a rebuild per Floe revision (#154).

### Migration notes

- There is no in-place upgrade from 0.2. Destroy the 0.2 deployment
  (`olf destroy --provider local`, or the POC equivalent), then give the
  existing project its Deployment Profile with `olf init --profile-only`.
  Keep the preset you deployed with (`--preset full` if you ran 0.2 with
  `--profile full`, or Superset and OpenMetadata are left out), and choose
  the stages:

  ```bash
  olf init --profile-only --stages dev,prod --preset full   # or --stages dev
  ```

  The profile targets the local provider. On the AWS POC, set
  `provider.type: aws` and `provider.region`; on the Azure POC, set
  `provider.type: azure` and keep your foundation tfvars available
  (`--var-file` on `olf platform apply`, or `AZURE_TFVARS_FILE`), which is
  where Azure takes its region from. Then deploy with the profile-driven
  lifecycle from the project directory:

  ```bash
  olf platform apply -f openlakeforge.yaml
  image="$(olf project image -f openlakeforge.yaml | tail -n 1)"   # digest-pinned reference
  revision="$(olf project build --project . --image "$image" | tail -n 1)"
  olf project deploy -f openlakeforge.yaml --stage dev --revision "$revision"
  olf project deploy -f openlakeforge.yaml --stage prod --revision "$revision"   # promotion, if prod is enabled
  ```

  Locally, set `PROJECT_CODE_IMAGE_REPOSITORY` to a registry you can push to
  first; the AWS and Azure POCs push to their foundation's ECR/ACR
  repository by default. The namespaces, Terraform addresses and
  OpenMetadata service type all changed, and OpenMetadata metadata from 0.2
  is not carried over.
- A project needs an `openlakeforge.yaml` Deployment Profile: `olf init`
  writes one for a new project and `olf init --profile-only` for an existing
  one. `--profile slim|full` still works as a deprecated single-DEV
  shorthand.
- The `Makefile` is gone (#212, ADR 0008). Every former target has an `olf`
  command: `olf deploy`/`destroy`, `olf platform apply`, `olf e2e run`,
  `olf check all`, `olf forward`.
- `olf revision ...` is now `olf floe revision ...`, and `olf e2e run` takes
  `-f` with the profile the platform was applied from.
- Promotion needs a container registry: the project-code image is
  identified by a pullable digest (see `docs/setup/local.md`, "Promote a
  project revision between stages").

### Known limitations

- On AWS and Azure, CI jobs still need the foundation's Terraform state;
  the contract file covers only the platform contract until remote state
  (#132). `olf e2e run` still reads Dagster names from the platform state,
  and `olf project deploy` cannot yet pull a revision image from a private
  registry (#256).
- OpenMetadata 1.13.6 fails to auto-create OpenLineage pipeline entities
  (an upstream bug); lineage edges are still recorded.
- Optional UAT is supported by the profile and resolves to its own
  identities, but the nightly exercises DEV and PROD only (#251).
- The Azure root is verified by `terraform validate`/plan only. The AWS root
  has a live deploy and full e2e run behind it, but multi-stage isolation on
  live AKS and EKS is still to be proven.
- Multi-stage governance is local-only: the AWS and Azure roots accept at
  most one governed stage. AWS OpenMetadata entity resolution is still to be
  proven, as part of the AWS reference-profile beta gate.
- Personal workspaces and local DuckDB execution are post-beta work.

## [0.2.0-alpha.1] - 2026-08-26

The small-team adoption release (Milestone 2): OpenLakeForge installs from
PyPI without a checkout, scaffolds a data product without touching shared
platform code, and runs a slim profile with no product allowlist baked into
the tooling.

### Added

- PyPI distribution: `pip install openlakeforge` installs the `olf` console
  command with a verified, immutable Terraform/Helm/runtime payload embedded
  in the wheel and sdist (#128, ADR 0009).
- `olf init` bootstraps a writable `lakehouse_code/` project from the
  packaged demo in the current directory; `olf init --empty` creates a
  transitional project with no source, domain, or product yet (#146,
  ADR 0009).
- A managed Terraform/Helm/kubectl/kind toolchain: `olf` downloads, verifies,
  and privately invokes its own versioned copies under `OLF_HOME`, so none of
  those tools need to be installed on the host. `OLF_TOOLCHAIN_MODE=host`
  opts back into host-installed copies (#127, ADR 0008).
- SDK-managed AWS and Azure authentication: `olf auth login --provider
  aws|azure` goes through boto3 / the Azure SDK directly; the `aws` and `az`
  CLIs are no longer required (#142, ADR 0008).
- Golden-path scaffolding: `olf source new`, `olf domain new`, and
  `olf product new` generate a runnable Bronze source, Silver domain, or Gold
  product from documented inputs, with no shared-code edit (#40).
- A typed domain inventory built from validated descriptors; every seed-
  product allowlist is gone from shared platform code, so an added product
  is discovered automatically (#39).
- Persistent Polaris catalog state: a Polaris pod restart no longer loses
  table identity or requires a full platform re-apply (#79).
- A slim local profile that omits OpenMetadata and Superset, with e2e
  assertions skipped rather than failed when a layer is absent (#78).
- A kind smoke gate (`olf smoke run`) on every pull request: one product
  pipeline through to a queryable Gold table, within a 45-minute budget
  (#81).

### Changed

- `olf` is now the only repository orchestration implementation; the
  shell-scripted deploy path is gone. `Makefile` targets are deprecated
  one-line delegates to the equivalent `olf` command (#122-#126, ADR 0008).
- Dagster collapses to one merged code location by default; a per-domain
  split is now an explicit configuration choice rather than the default
  (#76, ADR 0006).
- `lakehouse_code/` replaces `domains/` as the user-code root: Bronze is
  source-owned, Silver is domain-owned, and Gold stays product-owned (#109,
  ADR 0004). The `openlakeforge.io/v1alpha3` `Lakehouse`/`Source` descriptor
  pair replaces `v1alpha1`/`v1alpha2` `Domain` descriptors; their loader and
  validator are removed along with `docs/schema/domain*.json` and the
  `v1alpha1`->`v1alpha2` migration guide.
- `scripts/release/verify-install.sh` is replaced by `olf release
  verify-install`.
- The decision log is consolidated from 32 ADRs to 10, renumbered `0001`-`0010`
  and rewritten to describe what binds today rather than stacking supersessions.
  Each new ADR carries a History footer naming the records it absorbs. ADR
  numbers referenced in earlier releases, commits, and closed pull requests
  refer to the old numbering.

### Migration notes

Consumers upgrading from `v0.1.0-alpha.1` should:

1. Stop cloning the repository to install: `pip install openlakeforge` (or
   `uv tool install openlakeforge --python 3.12`), then `olf init` in an
   empty project directory. See the [README](README.md#quick-start) and
   [local installation guide](docs/setup/local.md).
2. Migrate any `domains/<domain>/domain.yaml` descriptor to
   `lakehouse_code/lakehouse.yaml` plus one `lakehouse_code/bronze/<source>/
   source.yaml` per Bronze source (`openlakeforge.io/v1alpha3`). See
   [docs/reference/domain-descriptor.md](docs/reference/domain-descriptor.md).
3. Replace direct `scripts/*.sh` or checkout `make <env>-*` invocations with
   the equivalent `olf` command; every `Makefile` target still works as a
   delegate, but is no longer the primary interface.
4. Expect further breaking changes in the next alpha; this stage carries no
   forward compatibility guarantee.

### Known limitations

- No stable support window is published before `v1.0`; only the latest
  alpha tag is maintained.
- The Azure POC and AWS POC deployment targets remain proof-of-concept
  scope; see `docs/architecture/aws-eks-poc.md` for the current AWS
  compatibility gate.

## [0.1.0-alpha.1] - 2026-08-10

The first publishable OpenLakeForge alpha: a signed, SBOM'd, provenance-
attested release bundle built from the seed multi-product POC (Sales
`order_revenue` and `customer_health`, Supply Chain
`inventory_reliability`) across the local (kind), Azure POC (AKS), and AWS
POC (EKS) deployment targets.

### Added

- `.github/workflows/release.yml`: tag-triggered (`v*`) and
  `workflow_dispatch` (dry-run capable) release pipeline. Builds and pushes
  `project-code` and `superset` images to `ghcr.io/malon64/openlakeforge/*`
  by digest, signs them keylessly with cosign (Sigstore OIDC, no long-lived
  keys), generates an SPDX SBOM per image attached as both a cosign
  attestation and a release asset, attaches SLSA build provenance via
  `actions/attest-build-provenance`, and publishes the GitHub Release with
  the changelog, the component manifest, the compatibility matrix, and
  `checksums.txt`.
- `olf release` CLI group (`tools/olf/olf/release.py`): `manifest`,
  `checksums`, `compatibility-matrix`, and `check` (the release-readiness /
  clean-install consistency gate).
- `make release-check` and `make release-bundle` targets, and a
  `release-check` job in `.github/workflows/checks.yml` so release drift is
  caught on every pull request, not only at tag time.
- `docs/release/releasing.md` and `docs/release/compatibility-matrix.md`.
- `scripts/release/verify-install.sh`: the scripted clean-checkout install
  verification a consumer (or the maintainer, post-merge) runs against a
  published tag.

### Migration notes

This is the first tagged release; there is no prior version to migrate
from. Consumers adopting this alpha should:

1. Pin to the immutable tag `v0.1.0-alpha.1` (or the resolved image
   digests recorded in the release's `component-manifest.json`) rather than
   `:local` or `main`.
2. Follow [docs/release/releasing.md](docs/release/releasing.md) to verify
   signatures and checksums before deploying.
3. Expect breaking changes in the next alpha; this stage carries no forward
   compatibility guarantee (see "Lifecycle stages" in
   `docs/release/releasing.md`, formerly "Lifecycle Definitions" in the
   since-removed `docs/industrialization-roadmap.md`).

### Known limitations

- No stable support window is published before `v1.0`; only the latest
  alpha tag is maintained.
- The Azure POC and AWS POC deployment targets remain proof-of-concept
  scope; see `docs/architecture/aws-eks-poc.md` for the current AWS
  compatibility gate.
