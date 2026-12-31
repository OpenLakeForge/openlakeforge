# Releasing OpenLakeForge

A tagged OpenLakeForge release must be independently verifiable and
installable from a clean checkout. This document covers both sides of that
contract: how a maintainer cuts a release, and how a consumer verifies one.

See also [component-catalog.md](../reference/component-catalog.md) for how the input
inventory is maintained, and [compatibility-matrix.md](../reference/compatibility-matrix.md)
for the published compatibility matrix.

## Pipeline shape

`.github/workflows/release.yml` runs on two triggers:

| Trigger | Behavior |
| --- | --- |
| `push: tags: ['v*']` | Full publish: builds, pushes, signs, attests, and creates the GitHub Release. |
| `workflow_dispatch` with `dry_run: true` (default) | Rehearses the entire pipeline without pushing images, creating the tag, or publishing the Release. Every would-be asset (manifest, compatibility matrix, SBOMs, checksums) is uploaded as a workflow artifact instead. |
| `workflow_dispatch` with `dry_run: false` | Allowed **only when the selected ref is a tag**; the workflow fails fast otherwise. Keyless cosign derives its certificate identity from the running ref, so publishing from a branch would stamp `release.yml@refs/heads/<branch>` while consumers verify `release.yml@refs/tags/<tag>` — producing a release that fails its own documented signature verification. Prefer pushing the tag. |

Jobs:

1. **`prepare`** — resolves the release version and tag from
   `release/component-catalog.yaml`'s `distribution.version`, runs
   `olf release check` (the release-readiness gate — see below), and (for
   real, non-dry-run publishes) verifies no GitHub Release already exists
   for that tag. Release tags are **create-only** (`release_tag_policy:
   immutable-semver`): a tag is never republished once its Release exists.
2. **`build`** (matrix: `project-code`, `superset`) — builds each image with
   Buildx, pushes it **by digest** (`push-by-digest=true`) and then tags the
   pushed digest with the release version via `docker buildx imagetools
   create`, so the published reference is always traceable back to an
   immutable digest rather than a movable tag. Generates an SPDX SBOM with
   `anchore/sbom-action` (syft), signs the digest keylessly with
   `cosign sign` (Sigstore OIDC — no long-lived keys), attaches the SBOM as
   a cosign attestation (`cosign attest --type spdxjson`), and attaches SLSA
   build provenance with `actions/attest-build-provenance`.
3. **`bundle`** — assembles the release bundle: the component manifest
   (`olf release manifest`, catalog + resolved image digests + git SHA), the
   compatibility matrix (`olf release compatibility-matrix`), a verbatim
   copy of `release/component-catalog.yaml`, `CHANGELOG.md`, both SBOMs, and
   a deterministic `checksums.txt` (`olf release checksums`) covering every
   asset. On a real publish, keyless cosign signs that checksum manifest and
   publishes its `checksums.txt.bundle` verification bundle alongside it; in
   dry-run mode the unsigned inspection bundle is uploaded as a single
   workflow artifact.

Release orchestration (bundle construction, checksums, compatibility-matrix
rendering, and verification) lives behind `olf release`. Terraform and Helm
remain their respective deployment engines; no release shell wrappers remain.
See [ADR 0008](../adr/0008-olf-owns-orchestration-and-toolchain.md).

## Cutting a release

0. **Before the first tagged release only**: register a PyPI [pending
   trusted publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
   for each of `openlakeforge-core`, `openlakeforge-lakehouse-services`,
   `openlakeforge-runtime` and `openlakeforge`, pointed at this repo's
   `release.yml`. Each must use a
   **distinct GitHub Environment name** (`pypi-core`,
   `pypi-lakehouse-services`, `pypi-runtime` and `pypi-openlakeforge`, matching the
   `environment:` key on each `publish-pypi-*` job) — PyPI keys a pending
   publisher by `(owner, repo, workflow, environment)`, and the jobs
   sharing this repo and workflow file means an identical, un-scoped
   environment would collide across the project names.
   `openlakeforge-lakehouse-services` joined after `0.3.0-alpha.1`: register
   its publisher before the first release that contains it.
   `openlakeforge-runtime` also needs its own publisher before the first
   release containing the installed runtime package (#557).
1. On a branch from `main`, run
   `uv run --project tools/olf --locked olf release prepare <version>`, for
   example `0.10.0-beta.1` or `0.10.0`. It writes the version into the catalog,
   the packages and the pins between them, their `uv.lock` files and the install
   commands of the docs, moves the `## [Unreleased]` entries of `CHANGELOG.md`
   under `## [<version>] - <today>`, and re-renders the compatibility matrix. It
   refuses a version that is not greater than the catalog's or an empty
   "Unreleased" section, and it never commits, tags or pushes. Changed component
   versions, digests and lockfiles stay in the PR of the code they describe.
   A change to `images/superset` needs no repin here: it merges with a
   `components.image_sources_pending.superset` entry (see
   [`images/superset`](../../images/superset/README.md)). The release pins the
   Superset image it builds in the published distribution, pending or not.
2. Write the summary and the migration notes of the new `CHANGELOG.md` entry,
   run `uv run --project tools/olf --locked olf check all`, and open the PR.
3. Merge to `main`. Confirm the latest run of
   `.github/workflows/checks.yml` is green on `main`. Its smoke is cancelled for
   a commit when newer ones land first: re-run that job, or release the newest.
4. **Rehearse first**: trigger `.github/workflows/release.yml` via
   `workflow_dispatch` with `dry_run: true` (the default). Inspect the
   uploaded `release-dry-run-bundle-<version>` artifact — it should contain
   `component-manifest.json`, `compatibility-matrix.md`,
   `component-catalog.yaml`, `CHANGELOG.md`, both SBOMs, and
   `checksums.txt`.
5. **Run the upgrade drill** from `main` (see [Upgrade drill](#upgrade-drill))
   and review the `### Migration notes` of the release's entry in
   `CHANGELOG.md` (step 2) against it. Every manual step the drill needed (a recreate, a
   renamed bucket or host, a changed profile field) must be in those notes, and
   no note may describe a step the drill shows is no longer needed. A drill
   that fails verification blocks the tag until it is fixed or the loss is
   written into the notes.
6. Once the dry run and the drill look right, cut the real tag:
   `git tag v<version> && git push origin v<version>`. The tag push triggers
   the same workflow with `dry_run: false`, which builds, pushes, signs,
   attests, and publishes the GitHub Release.
7. Run `uv run --project tools/olf --locked olf release verify-install --tag
   v<version>` (see below) to confirm the published release is independently
   verifiable and installs from a clean checkout.

`olf check all` fails a release if:

- `distribution.version` isn't `<x.y.z>-alpha.<n>` or `<x.y.z>-beta.<n>`
  (published to PyPI as `<x.y.z>a<n>` / `<x.y.z>b<n>`), or (when `--tag` is
  passed) the tag doesn't match it.
- A package version, a pin between our packages, a `uv.lock` entry of one, an
  install command of the docs or the `CHANGELOG.md` heading doesn't name
  `distribution.version`; the failure names the file.
- Any catalog image under `components.images` is missing an `@sha256:...`
  digest, or (for images with a Helm deployment source) doesn't match the
  digest actually referenced under `infra/helm/values`.
- Any image built from a tracked directory differs from the source fingerprint
  in `components.image_sources` and has no matching
  `components.image_sources_pending` entry, or has a pending entry that is
  stale or not needed (#1018).
- Any `.github/workflows/*.yml` `uses:` line isn't pinned to a 40-character
  commit SHA, differs from `components.actions`, or leaves an unused catalog
  action entry behind.
- Any `images/*/Dockerfile` has an unpinned `FROM`/`ARG *_IMAGE=` outside of
  `FROM ${...}` build-arg indirection.
- Any Terraform root's `terraform.required_version` differs from
  `components.terraform.required_version` in the catalog.
- `docs/reference/compatibility-matrix.md` doesn't match a fresh render of the
  catalog.
- Any Python lockfile declared in `components.python` is missing, or is out
  of sync with its sibling `pyproject.toml` -- checked with `uv lock --check`
  and a seeded `uv pip compile` re-run (`olf check lockfiles`), not a
  hand-rolled parser.

## Upgrade drill

The drill proves that a stack deployed by the previous release keeps its data
when the current source tree upgrades it in place (#912, part of #531). It
needs a kind cluster, so it runs in CI: `.github/workflows/upgrade-drill.yml`,
weekly (Sundays 03:17 UTC) and on demand. Its steps:

1. Deploy the base release with its own `olf`: a project from `olf init
   --preset full` (DEV only, plain HTTP) and `olf infra deploy`.
2. Run the pipelines: `olf infra e2e run --env local --suite smoke`.
3. `olf infra e2e durability capture --output baseline.json`, with the current
   `olf`.
4. Upgrade in place: `olf infra deploy` with the current `olf`, in the same
   project. `BUILD_SUPERSET_IMAGE=true` builds Superset from the source under
   test, as the release does, instead of deploying the older pinned image.
5. `olf infra e2e durability verify --baseline baseline.json`. It exits
   non-zero for any lost table, run, dashboard, entity or object, fewer rows, a
   changed snapshot id or activation pointer, or an empty search (see
   [the CLI reference](../reference/cli.md)).
6. Run the smoke suite again, which reads the Gold tables through Trino.

**Run it from GitHub:** Actions, "Upgrade drill", Run workflow. `base_tag` is the
release to upgrade from; leave it empty for the latest tag. Each run uploads
`upgrade-drill-<run id>` with `baseline.json`, one log per step (the verify
report is `5-verify.log`) and, on failure, kind diagnostics.

**Run it by hand** on a machine with Docker and the managed toolchain
(`olf toolchain install`). Install the two versions side by side the way
`.github/actions/install-olf/action.yml` does (wheels built from a worktree of
the tag and from the source tree under test, each into its own `uv tool`
directory), then run the six commands above from one empty project directory,
with the base release's `olf` first on `PATH` for steps 1 and 2 and the current
one for steps 3 to 6. Whatever you have to do by hand between step 4 and a
passing step 5 is a migration note.

The drill uses the demo products `olf init` writes, not a large customer
project (#110 has not landed), and one pipeline per smoke run. It covers one
stage on the Full preset; the PROD stage and the cloud providers are not part
of it.

## External project check

The check proves that a project living in its own repository runs on the
platform under test (#557):
[OpenLakeForge/acme-lakehouse](https://github.com/OpenLakeForge/acme-lakehouse),
which imports `openlakeforge_runtime`, has no `libs/` copy and adds
`psycopg2-binary` in `lakehouse_code/requirements.txt`. It needs a kind
cluster, so it runs in CI: `.github/workflows/external-project-e2e.yml`,
weekly (Wednesdays 04:43 UTC) and on demand. Its steps, from a copy of acme's
profile with the PROD stage and `spec.project` removed (so the image stays in
kind and nothing is pushed):

1. `olf infra deploy --phase foundation`, `prefetch` and `platform`, with the
   current `olf`.
2. `olf infra source bind` for each source, the
   [per-stage bindings](../guides/incremental-sources.md#bind-each-stage) that
   activation requires. Open Food Facts is public and takes no secret;
   rnacentral gets placeholders, because the run never reads it.
3. `olf infra deploy --phase artifacts`: build the project-code image, which
   installs `requirements.txt` against the platform lock, and activate the
   revision.
4. Assert the build log names `psycopg2-binary`, the code-location pod imports
   `lakehouse_code.pipelines.definitions` and `openlakeforge_runtime` and has no `libs`
   package, and `grep -rn "sys.path.insert"` finds nothing in `tools/olf/olf` or
   acme.
5. `olf infra product run` for `food_core`, then for `food_quality`, which reads
   its Gold models; then `olf infra query` on
   `food_quality_gold.mart_product_scores` must return rows.

**Run it from GitHub:** Actions, "External project e2e (weekly and manual)",
Run workflow. `acme_ref` is the acme branch, tag or commit; the default is
`main`. Each run uploads `external-project-e2e-<run id>` with one log per step
and, on failure, kind diagnostics. The product reads the live Open Food Facts
staging API, so a failure in the run step can be an upstream outage, not a
regression; the build, activation and code-location steps do not depend on it.

## Consumer verification

Every release publishes:

- Two signed container images: `ghcr.io/openlakeforge/openlakeforge/project-code`
  and `ghcr.io/openlakeforge/openlakeforge/superset`, tagged with the release
  version and referenced by digest.
- `component-manifest.json` — the component catalog plus the resolved image
  digests and the git commit the release was built from.
- `compatibility-matrix.md` — OpenLakeForge ↔ Kubernetes ↔ Terraform ↔ Helm
  chart ↔ cloud service compatibility, sourced from the catalog.
- `component-catalog.yaml` — the exact input manifest, copied verbatim.
- `project-code.spdx.json` / `superset.spdx.json` — SPDX SBOMs, both
  attached to the Release and available as cosign attestations on the image
  digests.
- `checksums.txt` — sha256 over every asset above.
- `checksums.txt.bundle` — the keyless Sigstore verification bundle that
  authenticates `checksums.txt` before it is trusted.
- `CHANGELOG.md`.

Releases up to and including `v0.2.0-alpha.1` were published before the
repository moved to the `OpenLakeForge` organization. They are signed by the
`malon64/openlakeforge` workflow identity and their images live under
`ghcr.io/malon64/openlakeforge/`. Verify those with that identity and image
path in the commands below, and pass `--repo malon64/openlakeforge` to
`olf release verify-install`.

### Verify signatures

Releases are signed with cosign v2, which stores signatures in its older
format. cosign v3 finds them only with `--new-bundle-format=false`, which v2.6
also accepts, so the commands below pass it.

```sh
cosign verify \
  --new-bundle-format=false \
  --certificate-identity-regexp '^https://github\.com/OpenLakeForge/openlakeforge/\.github/workflows/release\.yml@refs/tags/v0\.1\.0-alpha\.1$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/openlakeforge/openlakeforge/project-code@sha256:<digest>
```

Repeat for the `superset` image. The digest comes from
`component-manifest.json`'s `resolved_images`, so verification never trusts
a mutable tag.

### Verify the SBOM attestation

```sh
cosign verify-attestation \
  --new-bundle-format=false \
  --type spdxjson \
  --certificate-identity-regexp '^https://github\.com/OpenLakeForge/openlakeforge/\.github/workflows/release\.yml@refs/tags/v0\.1\.0-alpha\.1$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/openlakeforge/openlakeforge/project-code@sha256:<digest>
```

### Verify checksums

```sh
cosign verify-blob checksums.txt \
  --bundle checksums.txt.bundle \
  --certificate-identity-regexp '^https://github\.com/OpenLakeForge/openlakeforge/\.github/workflows/release\.yml@refs/tags/v0\.1\.0-alpha\.1$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
sha256sum -c checksums.txt
```

### Verify a clean-checkout install

```sh
uv run --project tools/olf --locked olf release verify-install \
  --tag v0.1.0-alpha.1
```

The command downloads the release assets with `gh release download`, uses the
keyless Sigstore bundle to authenticate `checksums.txt` before checking the
assets, verifies the cosign signature on both published image digests, then
does a fresh `git clone --branch v0.1.0-alpha.1` into a scratch directory and
runs `olf check structure` and `olf check components` from that clean checkout
— proving the tagged tree is self-consistent with no local state carried over.
Pass `--pull-images` to additionally `docker pull` both published images by
digest.

This script requires `git`, `gh`, `cosign` (v2.6 or later), `uv`, `docker` (only for
`--pull-images`), and either `sha256sum` or `shasum`. It is safe to run by
anyone: it only reads public release assets and verifies public Sigstore
signatures.

## Security scans

`.github/workflows/security.yml` runs on pull requests and pushes to `main`, and
`release.yml` calls it as its `security` job. `build`, the PyPI publishes and the
bundle all depend on it, so a release cannot publish while a scan fails.

| Scan | Covers | Pull requests | Releases |
| --- | --- | --- | --- |
| CodeQL | Python source | Uploads results | Fails on open critical or high alerts |
| Trivy `fs` | `uv.lock` and `requirements.lock` dependencies, Terraform, Helm charts, Dockerfiles, and secrets in the working tree | Yes | Yes |
| Trivy `image` | Every image pinned in `release/component-catalog.yaml` | Only when the catalog changes | Yes |
| Trivy `image` | The `project-code` and `superset` images, scanned before they are tagged, signed or attested | No | Yes |

The platform API image is not pinned in the catalog. A release scans the one it
builds before tagging it, and `platform-api-image.yml` does the same for the
image of each merge to `main`
([images/platform-api](../../images/platform-api/README.md)).

Secret scanning reads the checked-out tree, not git history; GitHub secret
scanning covers pushed history.

**Threshold.** `trivy.yaml` fails a scan on any HIGH or CRITICAL finding. A
vulnerability counts only when a fixed version exists. Misconfigurations and
secrets count whether or not a fix exists.

**Suppressions.** `.trivyignore.yaml` is the only suppression file for Trivy.
Every entry needs an `owner` and an `expired_at` date no more than 90 days out,
and a `statement` saying why. Trivy stops honouring an entry on its expiry date,
and `olf check security` fails on an expired or unowned entry, so a suppression
is renewed or the finding is fixed. An `images` entry waives a whole image by
its catalog name (`k8s_bootstrap`) or built name (`superset`): the image is
still scanned and its findings are recorded, but they no longer fail the run.
A `codeql` entry waives an open alert by `<rule id>:<path>`, because CodeQL has
no suppression file of its own. These checks are not required on `main`, because a new advisory
against an unchanged image would block unrelated pull requests.

**Evidence.** Each run uploads Trivy's JSON reports as the `security-evidence-*`
workflow artifacts; the repository report is named for the commit it scanned.
A release attaches `project-code.trivy.json` and `superset.trivy.json` to the
bundle, covered by `checksums.txt`; each names the image reference it scanned.

## Release evidence

This section records what actually ran for the releases listed below, so the
pipeline described above is documented as exercised rather than intended.
Evidence for `v0.2.0-alpha.1` was not recorded when it was published.

Because the tag-triggered run is the one that builds, pushes, signs, and attests
the images, a failure in that stage would have failed the run; a successful
conclusion is the evidence for image publication and signing. To confirm
independently, run the consumer verification commands in the section above, or
`uv run --project tools/olf --locked olf release verify-install --tag "$TAG"
--pull-images` with `TAG` set to the release tag.

Verification that is still outstanding, and should be recorded here when it
runs:

- An end-to-end execution of `olf release verify-install` against a published
  tag by someone other than the release author.

### Per-release evidence

#### `v0.3.0-alpha.1` (2026-10-01)

| Item | Evidence |
| --- | --- |
| Dry run | Run `36884732828`, `workflow_dispatch` on `main` with `dry_run: true`, concluded `success` before the tag was pushed |
| Release workflow | Run `36885204867`, `event=push`, `ref=v0.3.0-alpha.1` (commit `c475bcc`). Attempt 1 built, signed and attested both images but failed the two PyPI jobs with `invalid-publisher`: the trusted publishers were still registered for `malon64/openlakeforge` after the move to the `OpenLakeForge` organization. After re-registering them for `OpenLakeForge/openlakeforge` (environments `pypi-domain-model` and `pypi-openlakeforge`), attempt 2 concluded `success` |
| Published release | `v0.3.0-alpha.1`, not a draft, marked pre-release |
| PyPI | `openlakeforge` and `openlakeforge-domain-model` `0.3.0a1`, wheel and sdist each |
| Release assets | `CHANGELOG.md`, `checksums.txt`, `checksums.txt.bundle`, `compatibility-matrix.md`, `component-catalog.yaml`, `component-manifest.json`, `project-code.spdx.json`, `superset.spdx.json`, and both packages' wheels and sdists |
| Static gates | Required checks on every pull request and in the merge queue (`merge_group`) |
| Runtime gates | The multi-stage nightly, from an `olf init` project on the built wheel, and a manual DEV+PROD review on `main` (#111) |

A second `workflow_dispatch` with `dry_run: false` on the tag (run
`36889916517`) correctly stopped at the create-only check, because the release
already existed.

#### `v0.1.0-alpha.1` (2026-08-10)

| Item | Evidence |
| --- | --- |
| Release workflow | Run `31401253176`, `event=push`, `ref=v0.1.0-alpha.1`, concluded `success` on 2026-08-10 |
| Published release | `v0.1.0-alpha.1`, not a draft, marked pre-release, published 2026-08-10 |
| Release assets | `CHANGELOG.md`, `checksums.txt`, `checksums.txt.bundle`, `compatibility-matrix.md`, `component-catalog.yaml`, `component-manifest.json`, `project-code.spdx.json`, `superset.spdx.json` |
| Static gates | `olf check all` ran as a job on every pull request; `main` was not yet protected (#37) |

## Lifecycle stages

| Stage | Intended use | Compatibility commitment |
| --- | --- | --- |
| Alpha | Development and product-contract validation; `v0.1.0-alpha.1` is validated on local kind only | Breaking changes allowed with migration notes |
| Beta | Local Kubernetes (kind), Slim and Full presets | Best-effort forward migration within the beta line; the upgrade drill gates each tag (release step 5) and the restore drill runs nightly in `local-full-e2e.yml` |
| Release candidate | Operational and upgrade qualification | No planned breaking changes before the associated stable release |
| Stable | Supported production use within the published reference envelope | Compatible changes in minor releases; breaking changes only in major releases |
| Deprecated | Still functional but scheduled for removal | Removal release and migration path published |
| Unsupported | Outside the maintained version window | No fixes or compatibility guarantees |

The beta promise covers the `local`, `onprem`, `scaleway` and `ovhcloud`
providers. OVHcloud is validated on its DEV stage with the Full preset (the
published `v0.8.0-beta.1`: deploy, full e2e and destroy in `GRA11`,
2026-12-14).
Scaleway is validated on its DEV stage with the Slim preset (full e2e,
2026-12-11). On-prem is validated on K3s with Longhorn and the Slim preset
([what was tested](../guides/deploy-to-your-cluster.md#limitations)). The
upgrade drill that gates each tag runs on `local` only. `aws` and `azure` are
accepted by the Deployment Profile schema as preview: they may
change or break between beta releases, and `olf profile validate` prints a
notice for them. The
beta also does not promise production use or high availability.

The exact stable support window should be declared before `v1.0`; until then,
only the latest release is maintained.
