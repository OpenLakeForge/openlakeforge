# Superset Image

`images/superset/` is the source of OpenLakeForge's Superset image. The release
workflow builds, signs and publishes it by digest, and `olf infra deploy --provider
local` pulls the digest pinned as `superset` in `release/component-catalog.yaml`
(the same reference sits in `infra/helm/values/local/superset.yaml`; `olf release
check` keeps them equal).

The published image is amd64 only. On any other Docker engine (an Apple Silicon
workstation, say) `olf infra deploy` builds it from this directory instead. Maintainers
changing this directory do the same on any engine:

```bash
BUILD_SUPERSET_IMAGE=true uv run --project tools/olf --locked olf infra deploy --provider local
```

That tags the build `ghcr.io/openlakeforge/superset:local-<image id>` and loads
it into kind, so a changed image rolls the pods. `olf images build superset`
and `olf infra images load superset` do the same two steps without a deploy.

The local full e2e workflow sets `BUILD_SUPERSET_IMAGE`, so the nightly and manual runs test the image built from the checkout rather than the pin.

After a release publishes the change, copy the `superset` digest from that
release's `component-manifest.json` (`resolved_images`) into the catalog and
the values file, and record the source fingerprint the check prints in
`components.image_sources.superset`. `olf check components` fails while the
recorded fingerprint differs from this directory, so an edit that ships
without a republish and repin cannot reach a release unnoticed (#1018).

It extends the official Superset image with the Trino Python driver so Superset
can query product Gold Iceberg marts through Trino, and nothing else: it holds no
OpenLakeForge code. The base image is configurable with `SUPERSET_BASE_IMAGE`;
build scripts pull it with retries before running `docker build`.

The sign-in and per-user Trino settings (ADR 0014, ADR 0019 section 9) are
`infra/terraform/modules/analytics/superset/olf_superset.py`, which the module
mounts as a ConfigMap in every Superset pod. The `trino` client is pinned exactly
because the connection mutator there relies on how it handles `http_session` and
`extra_credential`.
