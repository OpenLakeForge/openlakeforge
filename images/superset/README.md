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

A change here merges before its image is published. `olf check components`
fails until the catalog says so, and prints the line to add:

```yaml
components:
  image_sources_pending:
    superset: sha256:<fingerprint the check prints>
```

While that entry is there, a deploy from a source checkout refuses to run the
older pinned image: build it with `BUILD_SUPERSET_IMAGE=true` on kind (a
non-amd64 engine builds it anyway). Cloud and on-prem deploys cannot build it,
so they refuse until `main` is repinned. A later change to this directory
updates the fingerprint in the same entry.

The release pins the image it builds, and its fingerprint, in the distribution
it publishes. `main` still has to be repinned by hand afterwards. From that
release's `component-catalog.yaml`, copy `components.images.superset` into the
catalog and the values file, and `components.image_sources.superset` into the
catalog. Then remove the pending entry, unless `olf check components` fails
without it: this directory has changed again since that release.

It extends the official Superset image with the Trino Python driver so Superset
can query product Gold Iceberg marts through Trino, and nothing else: it holds no
OpenLakeForge code. The base image is configurable with `SUPERSET_BASE_IMAGE`;
build scripts pull it with retries before running `docker build`.

The sign-in and per-user Trino settings (ADR 0014, ADR 0019 section 9) are
`infra/terraform/modules/analytics/superset/olf_superset.py`, which the module
mounts as a ConfigMap in every Superset pod. The `trino` client is pinned exactly
because the connection mutator there relies on how it handles `http_session` and
`extra_credential`.
