# Component catalog

`release/component-catalog.yaml` is the release input inventory. It records the
distribution version, tracked Terraform providers, the managed CLI toolchain
(Terraform, Helm, kubectl, kind), Python lockfiles, the Floe versions pinned in the project-code image, container digests, and
GitHub Action commits used by a release.

Release tags are create-only semantic-version tags. Development tags may move,
but a release tag must never be force-updated. A dependency update changes the
catalog and its lockfile in the same review, then runs `olf check components`,
all repository checks, and both runtime image builds. The catalog is included
unchanged in the release artifact and is the authoritative input manifest.

See [releasing.md](../release/releasing.md) for the full release pipeline — how
`.github/workflows/release.yml` turns this catalog into a signed, SBOM'd,
provenance-attested release bundle — and [compatibility-matrix.md](compatibility-matrix.md)
for the matrix rendered from it. `olf check all` is the release-readiness
gate. It runs `olf release check` (fails if the tag doesn't match
`distribution.version`, if any catalog image is missing its `@sha256` digest,
if any workflow action isn't SHA-pinned and recorded under
`components.actions`, if an action catalog entry is unused, if `components.floe` differs from the `floe-python` and `dagster-floe` pins
in `images/project-code/pyproject.toml`, if a Dockerfile
base image is unpinned, or if `components.toolchain` is missing a tool, uses
`latest` instead of a concrete version, or is missing a digest for any
supported platform) and `olf check lockfiles` (reads every lockfile declared
in `components.python` and fails if one is out of sync with its sibling
`pyproject.toml`, checked with `uv` directly rather than a duplicate
implementation here).

Some `components.images` entries are not committed, `project_code` and `platform_api` among them. The release
workflow stamps the digests of the images it built into the catalog it packages, so an installed `olf` deploys
exactly those images. `olf release check` accepts them without a deployment source to compare against. A source
checkout deploys the platform API image named after its own sources instead
([images/platform-api](../../images/platform-api/README.md)). The security workflow's catalog-image scan does not
see that image; the workflow that publishes it scans it.

`components.toolchain` is what `olf toolchain` (ADR 0008) provisions into
`OLF_HOME` instead of requiring a host installation of Terraform, Helm,
kubectl, or kind: a version plus a `sha256` digest per supported platform
(`darwin-amd64`, `darwin-arm64`, `linux-amd64`, `linux-arm64`), verified
before any downloaded artifact is extracted or activated.

`components.image_sources` records, for every image built from a tracked
directory, a sha256 fingerprint of that source (plus the catalog pins of its
build-input images) — today only `superset`, built from `images/superset`.
`olf release check` fails when the fingerprint no longer matches the
directory, unless `components.image_sources_pending` names the current
fingerprint: the change is not in any published image yet. A source checkout
then refuses to deploy the pinned image, and the release pins the image it
builds in the distribution it publishes (see
[`images/superset`](../../images/superset/README.md)).

The gate also rejects a catalog Terraform requirement that differs from any
Terraform root's own `terraform.required_version`, so the compatibility matrix
cannot advertise a broader or narrower Terraform version range than the code
actually accepts.

The compatibility matrix's per-root Terraform provider table and Helm charts
table are both read directly from their real source at render time — the
former from each `.terraform.lock.hcl` under `infra/terraform`, the latter
from each Terraform module's own `chart_version` variable default under
`infra/terraform/modules` — rather than from a cataloged copy, so neither can
drift from what actually gets deployed.
