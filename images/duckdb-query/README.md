# DuckDB Query Image

`images/duckdb-query/` is the image of a person's DuckDB query pod
([#888](https://github.com/OpenLakeForge/openlakeforge/issues/888)): DuckDB 2.0.1
serving Quack on `127.0.0.1:9494`, locked, with a TLS sidecar in front. It runs
as `nobody` and writes only `/tmp`, so the root filesystem is mounted read-only.
`olf images build duckdb-query` builds it locally and `release.yml` publishes it; the pod's SandboxTemplate is
in `infra/terraform/modules/query/duckdb-stage`. The repository catalog pins no digest: a release stamps its own
image into the payload catalog (`components.images.duckdb_query`).

Two containers of the same image make the pod:

- `server.py` (the default command): the entrypoint below.
- `tls_proxy.py` (`command: [python, /app/tls_proxy.py]`): listens on
  `0.0.0.0:9495` with TLS from `TLS_CERT_FILE` and `TLS_KEY_FILE`, once
  `127.0.0.1:9494` answers, and forwards to it. Quack bound to anything but
  loopback switches to HTTPS on its own, hence the sidecar. It waits for Quack
  only at start: 9495 stays open if the server container later restarts, so it
  is not a readiness signal. Exits on SIGTERM.

Readiness belongs on the server container, as an exec probe that connects to
Quack: `python -c "import socket; socket.create_connection(('127.0.0.1', 9494), 1).close()"`.

## Environment

| Variable | Meaning |
| --- | --- |
| `QUACK_TOKEN` | Required, at least 16 characters (Quack itself refuses fewer than 4). |
| `ALLOWED_DIRECTORIES` | Required, comma-separated; the only paths DuckDB may read or write. |
| `TMP_SIZE` | Required: the size limit of the volume at `/tmp`, in `Mi` or `Gi`. The chart passes the `emptyDir`'s own `sizeLimit`. |
| `DUCKDB_THREADS` | Optional, default 2. |
| `TLS_CERT_FILE`, `TLS_KEY_FILE` | Sidecar only. |

No variable turns the lock off.

## What `server.py` does, in order

1. Connects with downloads off (`autoinstall_known_extensions`,
   `autoload_known_extensions`, `allow_community_extensions` all false), the
   baked extension directory, `temp_directory=/tmp/duckdb`, and `memory_limit` at
   60% of the cgroup's `memory.max` (1 GiB when unlimited): with 75% and Quack's
   defaults a large aggregation after an open cursor was OOMKilled in the spike.
   `max_temp_directory_size` is 80% of `TMP_SIZE`: Kubernetes evicts a pod whose
   `/tmp` outgrows its limit, so a query that spills more fails first, with
   DuckDB's `Out of Memory Error` naming that setting, and the pod keeps
   answering. Nothing else is known to write to `/tmp`; the other 20% is margin.
2. `LOAD`s `httpfs`, `avro`, `iceberg` and `quack`, installed at build.
3. `quack_serve` on `127.0.0.1:9494`. It fails once the configuration is locked,
   so it comes before the lock.
4. Sets `quack_server_stream_buffer_bytes`, `quack_result_ttl` and
   `quack_cache_max_rows`, which bound what Quack holds per result (the same
   memory finding).
5. The lock: `allowed_directories`, `enable_external_access = false`,
   `lock_configuration = true`. It applies to every Quack session.
6. Prints `ready`, then waits. SIGTERM and SIGINT exit with status 0 at once; the
   spike's server ignored SIGTERM and kept answering for the 30 s grace period.

## Tests

The `duckdb-query` job in `checks.yml` builds the image, starts it read-only with a
test token, runs `probe.py` (mounted, not baked in) inside it through Quack, then
times `docker stop`. `probe.py` expects `select 42` to answer, and every escape it
tries (file reads, `INSTALL`/`LOAD`, `SET lock_configuration = false`, `ATTACH`,
`COPY`) and a wrong token to be refused. It also expects a query that spills past
the limit to fail with DuckDB's error and the next query to answer. To run it
locally, follow the job's steps with docker.

## Lock file

`requirements.lock` pins DuckDB (not the version project-code pins: Quack needs
2.0.x) with hashes. Regenerate it after editing `requirements.in`:

```bash
uv pip compile --generate-hashes --python-version 3.12 images/duckdb-query/requirements.in -o images/duckdb-query/requirements.lock
```

The base image defaults to `components.images.project_code_base` in
`release/component-catalog.yaml`; keep the two in step.
