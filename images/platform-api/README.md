# Platform API Image

`images/platform-api/` is the image of the platform API
([ADR 0021](../../docs/adr/0021-platform-api.md)), whose source is
`packages/platform-api/`. It runs the package, and the service clients it
imports from `packages/lakehouse-services/` and `packages/core/`, from source on `PYTHONPATH`
under uvicorn on port 8080, as `nobody`, and writes nothing, so the pod can
mount its root filesystem read-only.

Every provider that deploys the API (kind, onprem, Scaleway, OVHcloud) takes
the first of:

| Image | When |
| --- | --- |
| `PLATFORM_API_IMAGE` | Set to an image the cluster can pull |
| `components.images.platform_api`, by digest | An installed `olf`: the release workflow builds, signs and publishes the image, and stamps its digest into the catalog it ships |
| `ghcr.io/openlakeforge/openlakeforge/platform-api:src-<hash>` | A source checkout: the hash covers the Dockerfile, `requirements.lock`, the package sources and the catalog's `project_code_base` |

`.github/workflows/platform-api-image.yml` publishes the `src-` image of every
merge to `main`, after the release's Trivy gate. It takes a few minutes, never
overwrites a tag and signs nothing. Before an apply, `olf` asks the registry for
the image and stops if it is not there: wait and deploy again, or, for sources
that are not on `main`, use one of the two overrides. If the registry cannot be
asked, `olf` warns and goes on. On kind, olf loads the image into the nodes.

To develop the API, build it from the checkout and load it into kind instead,
as `BUILD_SUPERSET_IMAGE` does for Superset (also the default on a non-amd64
host, which the published image does not serve). Onprem refuses the flag,
having no kind. The CI workflows that deploy kind set it, so a pull request's
API code is what they test:

```bash
BUILD_PLATFORM_API_IMAGE=true uv run --project tools/olf --locked olf infra deploy --provider local
```

The same two steps by hand:

```bash
uv run --project tools/olf --locked olf images build platform-api
uv run --project tools/olf --locked olf infra images load platform-api
```

`requirements.lock` is exported from `packages/platform-api/uv.lock`; regenerate
it whenever that lock changes. The first-party path dependencies are left out,
since their source is copied into the image and has no hash to pin:

```bash
uv export --project packages/platform-api --frozen --no-dev --no-emit-project \
  --no-emit-package openlakeforge-lakehouse-services --no-emit-package openlakeforge-core \
  --format requirements-txt -o images/platform-api/requirements.lock
```

## Alert evaluator entrypoint

The same image runs the alert evaluator (ADR 0023): the CronJob overrides the command with
`python -m openlakeforge_platform_api.alerting`. It reads its settings from `/config/alerts.json`
(or `OPENLAKEFORGE_ALERTS_SETTINGS`), each receiver URL from the environment variable the settings name, and the
ops-bucket key from `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. It exits 1 when the bucket cannot be read or
written, 2 when its settings or environment are wrong, and 0 otherwise, including when only a delivery failed.
`--now` and `--state-prefix` exist for the e2e; the CronJob never passes them.
