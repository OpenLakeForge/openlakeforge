# Query Gateway Image

`images/query-gateway/` is the image of the query gateway, whose source is
`packages/query-gateway/`. It runs the package, and `openlakeforge_core` from
`packages/core/`, from source on `PYTHONPATH` under
uvicorn on port 8080, as `nobody`, and writes nothing, so the pod can mount its
root filesystem read-only. DuckDB's `quack` and `httpfs` extensions are installed at
build time, and the build runs one query through them with downloads off, so a missing
one fails the build.

Settings are `OPENLAKEFORGE_QUERY_GATEWAY_*` environment variables (see
`Settings.from_env` in `packages/query-gateway/openlakeforge_query_gateway/app.py`);
`..._KEY_FILE` names the mounted file holding the per-stage shared key.

`release.yml` publishes it, and a release stamps its digest into the payload catalog
(`components.images.query_gateway`); the repository catalog pins none. Build it from the
repository root:

```bash
uv run --project tools/olf --locked olf images build query-gateway
```

`requirements.lock` is exported from the package's `uv.lock`; the first two
lines of the file give the command.
