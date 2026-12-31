# ADR 0022: Pod log collection and the log archive format

| | |
| --- | --- |
| Status | Binding |
| Built | local ✔ (#22) · on-prem ✔ (K3s; no retention on your own S3 store) · Scaleway ✔ · OVHcloud: wired (retention rules set, not yet proven on a live stack) · AWS ✘ (polling CronJob, v1 only; retention applied) · Azure ✘ (polling CronJob, v1 only) |

## Context

The first path was a `*/15` CronJob per stage namespace, which missed pods
deleted between two runs and wrote lines more than once.
[#22](https://github.com/OpenLakeForge/openlakeforge/issues/22) asks for a
lightweight collector writing durable archives to the ops object store, with no
Loki required. `spec.observability.logs.archive` is always on and carries
`retention_days`; `logs.search` stays optional and separate. A node collector
reads every namespace, so stage isolation has to hold somewhere else, and
CronJob archives must stay readable.

## Decision

**D1. A Fluent Bit DaemonSet is the pod log path where it runs; elsewhere the
polling CronJob stays.** On local, on-prem, Scaleway and OVHcloud, in Slim and
Full alike, a Fluent Bit 5.2.0 DaemonSet in its own namespace,
`olf-log-collector`, writes the archive to the ops bucket, and the polling
CronJob is not rendered there, because a second capture would write every line
twice. AWS and Azure have no collector and keep
the CronJob, which writes the v1 layout, as their only capture. There is no
Loki; an indexed backend is the optional #795. The image is pinned by digest as
`fluent_bit` in `release/component-catalog.yaml`. Enforced by:
`infra/terraform/modules/observability/log-collector`, the `node_collector`
switch in `tools/olf/olf/infra/deployment/activation.py`
(`tools/olf/tests/infra/test_deployment_activation.py`), `olf check
components`.

**D2. The spool limit is the loss point, and delivery is judged from the spool
and the bucket, never from the engine's output metrics.** Each stage's S3
output retries an upload until its spool (`store_dir`) reaches an explicit
`store_dir_limit_size`, never `0`, which is unlimited. A longer outage loses
data there, at a size an operator sets for an outage budget and is warned of
before it is reached. No step before the spool may hold a record in memory
alone once its read offset is saved: every step up to `rewrite_tag` is a
processor of the tail input. Delivery health is the oldest spooled file's age,
the spool's size and the newest archive object, with the thresholds the
maintainer accepted on 2026-11-18 ([health
signals](../reference/health-signals.md#log-archive-delivery)); a signal that
cannot be read is `unknown`, never `healthy`. Enforced by:
`infra/terraform/modules/observability/log-collector` (`fluent-bit.yaml.tftpl`,
`tests/collector.tftest.hcl`, the `spool_limit_size` validation),
`check_collector_restart` in `tools/olf/olf/infra/e2e/_log_collector.py`,
`ArchiveThresholds` in `packages/core/openlakeforge_core/archive_health.py`,
`tools/olf/olf/infra/e2e/_log_delivery.py`.

**D3. Routing is by the namespace in the log file name, never by pod metadata,
and collection makes no per-stage confidentiality claim.** Each collected
namespace has its own `tail` input and its own S3 output to its stage's prefix.
Nothing in a record, label or annotation changes the route, and a namespace in
no input is not collected. A node collector can read every stage's logs on its
node, so isolation between stages holds at the write prefix and at the reader
only: the collector's one key may `Write` each v2 prefix and nothing else (no
`Read`, no `List`), and the platform API's role matrix decides who reads a
stage's prefix, with the stage as the path segment it checks. `olf-system` is
collected into `<ops>/platform/logs/v2/`, under no stage. Its logs can hold any
stage's activity, PROD included: the platform API's log reader key may read the
prefix, and its matrix lets only `platform-admin` do so. Nothing writes v1
there, so the grant covers `v2/` alone. Enforced by: `fluent-bit.yaml.tftpl`,
the one-route-per-namespace validation in `log-collector/variables.tf`,
`log-collector/tests/collector.tftest.hcl`, the `openlakeforge-log-collector`
identity in `infra/terraform/modules/storage/seaweedfs/credentials.tf`, the
`list_logs` and `list_platform_logs` rows of
`openlakeforge_platform_api/permissions.toml` and `log_reader_prefixes` in
`infra/terraform/environments/local/main.tf`.

**D4. Archive format v2 is gzipped NDJSON, partitioned by the records' own UTC
date and hour.** An object is
`<base>/v2/namespace=<ns>/date=<YYYY-MM-DD>/hour=<HH>/<stage>-<uuid>.ndjson.gz`,
where `<base>` is the stage's `s3://<ops>/activations/<stage>/logs` (or
`s3://<ops>/platform/logs`), so the stage is the leading path segment. Every
record in an object has the date and hour its key names, however late it is
uploaded: the key is built from the record's own time, never from a strftime
time. The record schema is `openlakeforge.k8s_log.v2`; its fields, among them
the never-merged `message` and the replay-stable `dedup_key`, are in the [log
archive guide](../guides/operations/log-archive.md#archive-format). Enforced
by: the record builder and `s3_key_format` in
`infra/terraform/modules/observability/log-collector`,
`tools/olf/olf/infra/e2e/_log_collector.py`.

**D5. One reader, `LogArchive`, reads v2 and v1; v1 stays readable.** v1
objects (`<base>/k8s/...`) are never rewritten, and the reader reads them for
as long as any can exist. Both layouts are listed in one call and answer in one
response shape, `ArchivedLogLine`, whose v2-only fields are additive and
optional. Within v2 a record whose `dedup_key` was already returned is dropped.
Across layouts a v1 line is dropped only when v2 holds a line with the same
namespace, pod, container, timestamp and text; every other v1 line is kept,
with `source` set on each line so a duplicate is visible, never a loss.
Authorization is unchanged by the layout: the stage is the path segment the
permission matrix checks. Enforced by:
`packages/lakehouse-services/openlakeforge_services/logs.py`,
`tools/olf/tests/common/test_log_archive_v2.py`.

**D6. Retention is applied by the object store: a SeaweedFS filer path TTL on
local, a bucket lifecycle rule on Scaleway, OVHcloud and AWS.**
`retention_days` is applied to the prefixes the logs are written under and reported as
`logs.archive.retention_supported`: the collector's v2 prefixes, and on AWS,
which has no collector, each stage's `activations/<stage>/logs/k8s/`. A
lifecycle rule also reaches objects already stored; on AWS, whose buckets are
versioned, an expired object's bytes are deleted 30 days later. On local a Job
sets `fs.configure -ttl` on each prefix, not an S3 lifecycle rule. Up to 255
days the TTL is in days; above that it is the shortest whole number of weeks,
months (30 days) or years (365 days) that is at least `retention_days`, the
larger unit on a tie: rounded up, never down. The TTL reaches only objects
written after it is set. On OVHcloud the Job that makes the buckets sets the
rules and only warns when they are refused, so `retention_supported` stays
`false` until a live deployment has shown them. Azure applies none
(`retention_supported: false`). Enforced by: the `object_retention` Job of
`infra/terraform/modules/storage/seaweedfs`,
`seaweedfs/tests/object_retention.tftest.hcl`,
`tools/olf/olf/infra/e2e/_log_retention.py`, and the lifecycle tests of
`modules/storage/scaleway-object-storage`,
`modules/storage/ovhcloud-object-storage` and `modules/storage/aws-s3`.

On SeaweedFS 4.59 (checked 2026-12-30), a lifecycle rule put through the S3 API
is stored and, by default, creates no TTL. `weed admin` with a `weed worker`
(job `s3_lifecycle`) applies it, as does the shell's `s3.lifecycle.run-shard`
by hand; the local adapter runs none of them. The check moved objects' recorded
times two days back instead of waiting: the hand run removed those under the
prefix, one written before the rule included. A per-bucket switch
(`s3.bucket.lifecycle.fastpath`, off by default) makes later writes carry the
rule's days as a TTL, which the path TTL already does. The path TTL stays,
because it works today and switching brings nothing by itself. Switching would
be worth it if the admin and worker were deployed anyway, or if the TTL's
limits began to matter: objects already stored, a changed `retention_days`, the
v1 objects and the rounding above 255 days.

**D7. A read of the archive is bounded by what it lists, fetches and holds, and
returns exactly what a sequential read would.** A v2 read lists only the hour
partitions its window touches, with no slack hour, and reads a day's objects
that sit outside an hour partition whole. With a window start, an object whose
`LastModified` is more than `UPLOAD_CLOCK_SLACK` (15 minutes) before it is
skipped unread; no upper bound is taken, because a spool uploads old lines
late. v1 is listed `V1_LOOKBACK_SECONDS` past the window's end, because it is
partitioned by archive time. Up to `FETCH_AHEAD` (8) objects are fetched at
once on one process-wide pool, while decoding, filtering, ordering, dedup,
`limit` and the cursor stay on the reading thread in key order. Each object is
decompressed a line at a time, and only `\n` ends a record. The read checks its
deadline and an optional `cancelled` callable between listing pages, objects
and records and before each queued GET; a cancelled read raises
`ArchiveCancelled` and answers nothing. How the HTTP routes bound a read is
[ADR 0021](0021-platform-api.md) D9's. Enforced by:
`packages/lakehouse-services/openlakeforge_services/logs.py`,
`tools/olf/tests/common/test_log_archive_fetch.py`,
`tools/olf/tests/common/test_log_archive_v2.py`.

The collector's configuration, the failure modes and the record fields are in
the [log archive guide](../guides/operations/log-archive.md); the delivery
signals, their thresholds and the spool probe are in
[health signals](../reference/health-signals.md#log-archive-delivery).

## Consequences

- A compromised collector pod reads every stage's logs on its node (D3).
- The collector's one key covers all stages, and SeaweedFS gates overwrite and
  delete on `Write`: a misconfigured output can write to another stage's
  prefix, and the archive is not append-only.
- Some lines can be lost without an indicator, and which data is discarded at
  the spool limit is not promised ([what
  survives](../guides/operations/log-archive.md#what-survives)).
- A late newest object reads healthy only where every collector pod the
  DaemonSet wants is shown alive with no upload of the stage overdue; the
  signal is not computed for the platform prefix.
- The API's one log reader key covers every stage's archive and the platform's,
  so its permission matrix is all that separates their readers.
- Only a product job's run pod and step pods set `openlakeforge.io/domain` and
  `openlakeforge.io/product`. Every other pod's records, a Floe Job's included,
  name both fields in `missing`, as do records archived before the labels:
  dagster-floe takes pod labels from the runner profile, which is one for all
  domains and products.
- Per-node CPU and memory are not claimed: `_log_footprint.py` measures them
  per cluster.
- On AWS and Azure a Job pod deleted between two CronJob runs is lost and
  overlapping windows repeat lines; Azure applies no retention ([technical
  debt](../technical-debt.md)).
- A path TTL can keep an object up to 29 days longer than asked, never shortens
  the life of objects already stored, and v1 objects on local have no rule and
  never expire.

## Boundaries

| Not decided here | Where |
| --- | --- |
| The log routes, their role floor and how they bound a read | [ADR 0021](0021-platform-api.md) D3, D9 |
| The collector's and the probe's network flows (F37, F42) | [ADR 0017](0017-local-network-policy-and-rbac.md), `release/network-flows.yaml` |
| Indexed log search (`logs.search`) | #795 |
| Alerting on the delivery signals | [ADR 0023](0023-alert-evaluation-and-webhook-delivery.md) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| Alloy with `otelcol.exporter.awss3` | Its S3 exporter is experimental and writes no line-per-record format; its image is about four times larger |
| One DaemonSet per stage | A write key per stage, but a collector per stage per node, and each could still read every log on the node |
| Routing by pod label | A label is set by whoever creates the pod |
| Keep polling, shorten the interval | Short-lived pods still vanish between runs and the overlap stays |
| A retry count as the loss point | It discards data on the first long outage |
| A strftime time in the object key | After an outage it names the wrong hour |
| An S3 lifecycle rule for retention on local | SeaweedFS applies it only through its admin and worker, which are not deployed (D6) |
| Loki | Not required by #22; an indexed backend is the optional #795 |

## History

- 2026-11-16 (#1120): New record: D1 to D6.
- 2026-11-16 (#1189): D2, D3: the delivery signals and the spool probe.
- 2026-11-17 (#22): D1: the polling CronJob is not rendered where the collector
  runs.
- 2026-11-18 (#1123): D2: the engine's S3 counters rise without loss; the re-tag
  emitter is a second loss point.
- 2026-11-18 (#1248): D6: a SeaweedFS path TTL replaces the S3 lifecycle rule.
- 2026-11-20 (#1326): D4: objects are partitioned by the records' own UTC hour.
- 2026-11-23: D7 added: the reader's rules.
- 2026-11-25: D3: `platform-admin` alone reads the platform prefix, through the
  platform API.
- 2026-12-26: D2: re-tagging moves into the input, which removes the emitter as
  a loss point.
- 2026-12-27 (#2157): D6: lifecycle rules apply the retention on Scaleway and
  AWS.
- 2026-12-27: D1 names every provider where the collector runs.
- 2026-12-28 (#2158): D6: OVHcloud's bucket Job sets the lifecycle rules.
- 2026-12-30 (#1411): Consequences: product run and step pods carry the domain
  and product labels.
- 2026-12-30 (#1410): D6: lifecycle rules checked again on SeaweedFS 4.59; the
  path TTL stays.
