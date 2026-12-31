# Log archive

How pod logs reach the ops bucket, how long they stay, how to read them, and what to do when delivery stops. It applies
to the local provider, where a node collector writes the archive.

## What is collected

A Fluent Bit DaemonSet (`log-collector`, namespace `olf-log-collector`) reads every container's log file on its node and
writes gzipped NDJSON to the ops bucket. It collects the stage namespaces and `olf-system`, nothing else, and routes
by the namespace in the log file's name, never by a pod label ([ADR 0022](../../adr/0022-pod-log-collection-and-archive-format.md)).
A node-level collector can read every namespace on its node, so it is a platform component and makes no claim of
per-stage confidentiality of collection. Stage isolation holds at the write prefix and at the reader.

| What | Where in the ops bucket |
| --- | --- |
| A stage's pod logs | `activations/<stage>/logs/v2/namespace=<namespace>/date=<YYYY-MM-DD>/hour=<HH>/<stage>-<uuid>.ndjson.gz` |
| `olf-system` pod logs | `platform/logs/v2/namespace=olf-system/date=<YYYY-MM-DD>/hour=<HH>/platform-<uuid>.ndjson.gz` |
| `olf-log-collector` pod logs (the collector's own) | `platform/logs/v2/namespace=olf-log-collector/date=<YYYY-MM-DD>/hour=<HH>/platform-collector-<uuid>.ndjson.gz` |
| Collector logs archived before hour partitions | `.../date=<YYYY-MM-DD>/<stage>-<uuid>.ndjson.gz`, read as before |
| Logs archived before the collector | `activations/<stage>/logs/k8s/...`, read exactly as before |

The date and hour are UTC and are those of every line in the object, taken from each line's own time, not from when
the object was uploaded. A read of a run's window or of one `--hour` lists only the hours it touches, and fetches
up to eight of the listed objects at once.

On AWS and Azure there is no collector yet: a `*/15` CronJob writes the older layout, and a Job pod deleted by its TTL
between two runs is not captured there.

`olf logs` reads one stage's archive, so it does not show the platform prefix. The platform API serves it to a
`platform-admin` at `GET /api/v1/platform/logs` ([platform API](../../reference/platform-api.md#logs)).

## Archive format

Format v2 ([ADR 0022](../../adr/0022-pod-log-collection-and-archive-format.md) D4) is gzipped NDJSON, one object per
upload, readable with `zcat`. The collector tags each record `<namespace>.<date>.<hour>` of the record's own UTC time,
and the S3 output keys the object from that tag, so an object uploaded late after an outage still sits under the hour
of its lines. The key holds no strftime time: Fluent Bit 5.2.0 takes that from the restart for a file left in the
spool. A collector upgraded with date-only tags still on disk writes `hour=<namespace>.<date>[2]/`, because the plugin
substitutes the whole tag for a missing part; the reader reads any such sub-prefix of a day whole.

```text
s3://openlakeforge-ops/activations/dev/logs/v2/namespace=olf-dev/date=2026-11-16/hour=09/dev-4f1b6c2e.ndjson.gz
s3://openlakeforge-ops/platform/logs/v2/namespace=olf-system/date=2026-11-16/hour=09/platform-0b7e5d11.ndjson.gz
```

| Field | Source | Notes |
| --- | --- | --- |
| `schema` | constant | `openlakeforge.k8s_log.v2`; the reader skips other values |
| `time` | the CRI timestamp, UTC, nanoseconds | The container runtime's clock, not the collector's |
| `stage` | the input | `dev`, `uat`, `prod` or `platform` |
| `namespace`, `pod`, `container` | the log file name | Always present |
| `container_id` | the log file name | Distinguishes a restarted container |
| `stream` | CRI | `stdout` or `stderr` |
| `component` | label `app.kubernetes.io/name` | Best effort |
| `domain`, `product` | labels `openlakeforge.io/domain`, `openlakeforge.io/product` | Best effort; set on a product job's run and step pods ([below](#read-logs)) |
| `run_id` | label `dagster/run-id`, else the `dagster-run-<id>` pod name | Best effort |
| `message` | the log line | A string, never merged into the record |
| `missing` | the record builder | The best-effort fields it could not fill, so absence is visible; an absent field is left out, not written as `null` |
| `dedup_key` | `<container_id>:<time>:<offset>` | `offset` from the tail input's `offset_key`; a replay of one line produces the same key |

```json
{"schema":"openlakeforge.k8s_log.v2","time":"2026-11-16T09:41:07.123456789Z","stage":"dev","namespace":"olf-dev","component":"floe","pod":"floe-sales-x7k2p","container":"runner","container_id":"3f9c0a41d5e2","stream":"stderr","run_id":"8f1c2d4e-0b7a-4c55-9a10-2f6e7a3b9c01","message":"2026-11-16 09:41:07 ERROR contract violated: orders.amount","missing":["domain","product"],"dedup_key":"3f9c0a41d5e2:2026-11-16T09:41:07.123456789Z:48213"}
```

The record is built by a Lua filter from the file name (`path_key`), the CRI timestamp and the labels the `kubernetes`
filter adds. It writes a fresh table, so nothing a workload prints can add or replace a field. The v1 layout, written
by the CronJob, is `<base>/k8s/namespace=<ns>/date=<D>/hour=<HH>/k8s-logs-<stamp>.ndjson.gz` with
`schema: openlakeforge.k8s_log.v1`, partitioned by when it was archived.

## Collector configuration

The configuration is rendered by `infra/terraform/modules/observability/log-collector` (`fluent-bit.yaml.tftpl`).

| Setting | Value | Why |
| --- | --- | --- |
| Input | one `tail` per collected namespace, `path: /var/log/containers/*_<namespace>_*.log`, `multiline.parser: cri`, its own `db` file, `read_from_head: on`, `refresh_interval: 5`, `skip_long_lines: on`, `buffer_max_size: 1M` | The file name picks the route; a pod started while the collector was down is read from its first line |
| Buffering | `storage.type: filesystem` on every input; engine chunks bounded by `storage.total_limit_size` (256M) | A collector restart or an object-store outage keeps the chunks |
| Metadata | `kubernetes` with `merge_log: off`, `annotations: off`, `use_kubelet: off` | A workload's JSON stays a string in `message`; annotations can carry customer text; `nodes/proxy` is not requested |
| Re-tag | `rewrite_tag` to `<namespace>.<date>.<hour>`, a processor of the input, as the metadata and record steps are | It writes the record to the input's chunk on disk before the read offset is saved. As a filter it held the record in memory after that, and a killed collector lost the line |
| Output | `out_s3` per stage, `use_put_object: on`, `compression: gzip`, `total_file_size: 8M`, `upload_timeout: 5m` | `PutObject` leaves no unfinished multipart uploads |
| Spool | `store_dir` per stage, `store_dir_limit_size` 512M (never `0`, which is unlimited) | The loss point of a long outage, sized and alerted on |
| Retries | `retry_limit` 1000000, `retry_exhausted_action: quarantine`, `quarantine_dir_limit_size` 128M | The default of 5 retries moved a file out of the spool within about a minute, where nothing resends it; retrying until the spool limit makes that limit the loss point. A quarantined file leaves the spool budget, so it has its own |
| Connect timeout | `net.connect_timeout: 2` | A store that drops packets holds the output for two connect timeouts per attempt; at the 10 s default the output takes in almost nothing |
| State | `hostPath` `/var/lib/openlakeforge/log-collector` | A replaced pod on the same node keeps its offsets, chunks and spool |
| Telemetry | `http_server: on`, `health_check: on` | The engine's S3 output metrics are not used for delivery health ([below](#when-delivery-stops)) |

## Read logs

`olf logs` reads both layouts and returns each line once. Run it by run id, with no pod name:

```bash
olf logs --stage dev --run-id <dagster-run-id> --severity error
olf logs --stage dev --product <product> --since 2026-11-17T09:00:00
olf logs --stage dev --date 2026-11-17 --severity warning --grep "contract violated"
```

Terminal colour codes are removed from the lines it returns; the archived objects keep them.

`--severity` keeps lines at that level or above, read from the line's own text, so a line that states no level, such as
the continuation lines of a stack trace, is left out. `--grep` keeps lines whose message contains the text, ignoring case; it is plain text, not a pattern, and does not
match the kubelet timestamp of an older-layout line. Both are applied by the platform API before `--limit`, so the
limit counts matching lines. In the API they are the `severity` and `q` parameters of
`GET /api/v1/stages/<stage>/logs` and `GET /api/v1/stages/<stage>/runs/<run-id>/logs`. On the run route a page stops at
the three UTC days one read covers, so a search with few matches can answer fewer lines than `limit`, or none, with
`next` set; follow `next` until it is null.

The platform API holds each log read to 20 seconds, counted from when one of its two log read workers takes it. A
whole day of a busy stage can take longer and is answered with an error that says so: read fewer hours with `--hour`,
or `--since` and `--until`. Those are the flags that narrow what is fetched; `--pod`, `--run-id`, `--severity` and the
other filters still read every object of the hours asked for. When both workers stay busy for 5 seconds the API
answers 503 with `Retry-After`, and `olf logs` asks once more after that wait.

The flags are in the [CLI reference](../../reference/cli.md). `data-engineer` reads `dev`, `platform-admin` reads every
stage, and a request for another stage is refused by the API. The newest lines may not be archived yet: the S3 output
buffers for five minutes (`upload_timeout`) before it writes an object. Records carry `component`, `product` and
`run_id` when the pod's labels name them, and a `missing` list naming the fields that were not available.

`--product` finds the run pod and step pods of a product's job. Floe Job pods carry no domain or product label, so read a
run's Floe output with `--run-id`. Other pods, maintenance runs, and lines archived before the pods were labelled do not
match `--product` either.

On AWS and Azure, whose archive uses the v1 layout, `--product`, `--component` and `--run-id` match no line. An empty
result there does not mean that the pod wrote no logs.

## Retention

`spec.observability.logs.archive.retention_days` (default 30) is how long the archive keeps a log object. Where it is
applied, and how:

| Where | Applied as | Expired prefixes of the ops bucket |
| --- | --- | --- |
| `local`, and `onprem` with SeaweedFS | SeaweedFS filer path TTL | `activations/<stage>/logs/v2/`, `platform/logs/v2/` |
| `scaleway` | Bucket lifecycle rule | `activations/<stage>/logs/v2/`, `platform/logs/v2/` |
| `aws` | Bucket lifecycle rule | `activations/<stage>/logs/k8s/` |
| `ovhcloud` | Bucket lifecycle rule, [not yet proven](#retention-on-ovhcloud) | `activations/<stage>/logs/v2/`, `platform/logs/v2/` |
| `onprem` with your own S3 store, `azure` | Not applied | None |

On `scaleway`, `ovhcloud` and `aws` a lifecycle rule also reaches the objects already stored, so lowering
`retention_days` shortens their life. On `aws` the bucket is versioned: an expired object can no longer be listed, and
its bytes are deleted 30 days later. The rules cover enabled stages only: the archived logs of a stage you disable stay.
olf owns each bucket's lifecycle configuration there, so a rule added by hand is removed by the next deploy, or on
`ovhcloud` the next time the Job below runs.

On SeaweedFS a Job in the shared namespace sets the TTL each time the platform is applied. An object written under a v2
prefix expires that many days after it was written. Four limits:

- The rule reaches only objects written after it is set. Changing `retention_days` does not shorten the life of
  objects already stored.
- Objects under `k8s/` (the layout written before the collector) have no rule and are never expired.
- SeaweedFS stores an S3 lifecycle rule but by default creates no TTL from it. Its admin and worker, which are not
  deployed, are what apply it (checked on 4.59, 2026-12-30), so the archive does not use one.
- A path TTL counts at most 255 of a unit. Above 255 days the rule is in whole weeks, months (30 days) or years (365
  days): exact where the days divide (365 is `1y`, 3650 is `10y`), otherwise rounded up to the nearest one. An object
  is then kept up to 6 days longer than asked up to 1785 days, and up to 29 days longer above that (256 is `37w`, 259
  days).

The provider contract reports `logs.archive.retention_supported: true` where the retention is applied. Where it is
`false` the value is a request only. On onprem with your own S3 store, set the expiry yourself as a lifecycle rule on
each prefix (listed in the
[Deployment Profile reference](../../reference/deployment-profile.md#your-own-s3-store-onprem)).

### Retention on OVHcloud

The Job that creates the buckets also sets their lifecycle rules. A platform deploy runs it again only when something it
sets has changed, such as `retention_days`. OVHcloud accepted the rules in a test on an empty bucket, but no live stack
has shown them deleting a log yet, so the provider contract still reports `retention_supported: false`.

If OVHcloud refuses the rules, the deploy goes on without them, and the Job logs
`WARNING: no lifecycle rules on bucket <name>`. To try again, delete the Job and deploy the platform. To see what it did:

```bash
kubectl logs -n olf-operator -l openlakeforge.io/job=ovhcloud-object-storage-credentials --tail=-1 | grep lifecycle
```

## When delivery stops

The collector writes into a spool on the node and uploads from it. The engine's S3 `errors` and `dropped_records`
counters count failed upload attempts, not lost records: they rise during an object-store outage while the records are
still safely spooled, and no engine metric reports the data discarded at the spool limit. Archive health is read
from three delivery signals instead, which `olf health <stage>` reports from the collector pods and the bucket
([ADR 0022](../../adr/0022-pod-log-collection-and-archive-format.md) D2; thresholds and the spool probe in
[health signals](../../reference/health-signals.md#log-archive-delivery)):

| Signal | Reads as late when |
| --- | --- |
| `log-archive.spool-age` | the oldest spooled file is older than 10 minutes (`warning`) or 30 minutes (`critical`) |
| `log-archive.spool-size` | the spool holds 50% (`warning`) or 90% (`critical`) of its limit, 512M per stage |
| `log-archive.newest-object` | the newest archive object is older than 15 minutes (`warning`) or 60 minutes (`critical`), unless no upload is overdue |

No upload is overdue when every collector pod is running with a healthy Fluent Bit and holds no spooled file of the
stage old enough to warn on `log-archive.spool-age`
([the exact conditions](../../reference/health-signals.md#log-archive-delivery)). The component names are explained in
[service health](service-health.md#log-archivespool-age-log-archivespool-size-and-log-archivenewest-object).

1. Check that a collector pod runs on every node and has not restarted:

   ```bash
   kubectl -n olf-log-collector get pods -l app.kubernetes.io/name=log-collector -o wide
   kubectl -n olf-log-collector logs -l app.kubernetes.io/name=log-collector -c fluent-bit --tail=100
   ```

2. Check that the object store answers: `olf health <stage>` reports `object-store.list`. If it fails, fix that first.
   The collector uploads again by itself; nothing needs restarting.
3. If the collector's egress to the object store is blocked, compare its policy with the flow table in
   [ADR 0017](../../adr/0017-local-network-policy-and-rbac.md):

   ```bash
   kubectl -n olf-log-collector get networkpolicy olf-flows-log-collector -o yaml
   ```

4. Watch the signals fall back to `healthy` once the spool is empty. Lines spooled during the outage appear in the
   archive in their own date and hour partition, not the hour they were uploaded.

### What survives

| Event | Result |
| --- | --- |
| Collector pod restarted or killed | It resumes from the read offsets and chunks on the node's `/var/lib/openlakeforge/log-collector`. Lines are neither dropped nor repeated in `olf logs`: a replayed line has the same `dedup_key` and is returned once. |
| Pod deleted by its TTL after it finished | The collector had already read its log file; its output stays in the archive and `olf logs --run-id` finds it. |
| Outage longer than the spool allows | The S3 output discards data at `store_dir_limit_size`; the `spool-size` signal reaches `critical` first. Which lines are lost is recorded by the failure-injection e2e, not promised here. |
| Node replaced or its state directory lost | Offsets and spooled files are lost with it: lines not yet uploaded, and lines of pods that ended while no collector ran, cannot be recovered. |
| A line longer than 1 MB | Skipped. |
| A burst the collector cannot read before the kubelet rotates the file | Lost, with no indicator. The kubelet keeps 5 files of 10 MiB per container by default. |
| Store drops packets while ingest is fast | Each upload attempt holds the S3 output for two connect timeouts, so it takes in less than the stage ingests. The input then stops reading at `mem_buf_limit` and catches up from the log files once the store answers: with a store that stopped answering for 15 s, none of 75,000 lines of 1 KB written at 5000 lines/s was lost. What the kubelet rotates away before the collector catches up is lost, as in the row above. |
| Pod deleted while the collector was down | Its unread lines are gone with the kubelet's files. |
| Pod gone before the metadata lookup | Its labels are absent; `missing` names the fields. Routing does not depend on them. |

Files the S3 output gave up on after its retries are kept on the node under a quarantine limit of 128M per stage;
past that limit a further exhausted file is deleted.

## Check the archive end to end

```bash
uv run --project tools/olf --locked olf infra e2e run --env local --checks all
```

runs the drills that cover this page: a short-lived failing pod whose output is read after the pod is gone, a collector
killed mid-stream, retention in the object store, and the delivery signals through an outage. A further drill fails
a product run after its Floe step, deletes the run's Jobs, and reads the run's failure, quality checks, one report
and its whole log window back through the platform API; it logs one `RUN_DRILLDOWN_JSON` line of counts. The
operator journey drill then opens that run in the Portal and saves screenshots under
`.tmp/walkthrough-screenshots/<namespace>/`; it needs Playwright and Chromium installed beside `olf`. The outage
drills run after both, since they flush their spools into the hour the run's window reads.
