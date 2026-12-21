# Images

Custom runtime image definitions live here.

OpenLakeForge uses four custom images:

- `project-code`: Dagster domain code and pipeline runtime
- `superset`: Superset plus the Trino Python driver
- `platform-api`: the platform API (ADR 0021), from `packages/platform-api`
- `duckdb-query`: the DuckDB query pod (Quack, locked), with its TLS sidecar
