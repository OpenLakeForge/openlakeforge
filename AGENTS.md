# Agent and contributor guide

This is the working guide for anyone changing OpenLakeForge — human or coding
agent. It records what the repository actually enforces today. If a statement
here disagrees with the code, the code wins and this file is a bug.

`CLAUDE.md` points here. There is one copy of these rules on purpose.

## What this project is

OpenLakeForge is a cloud-agnostic, self-hostable lakehouse platform: open-source
components assembled on Kubernetes with Terraform and Helm. The data path is
CSV → Bronze → Floe validation → Silver Iceberg through Polaris → dbt-trino Gold
→ Trino → Superset, orchestrated by Dagster.

The audience is small data teams self-hosting a complete lakehouse. Runtime
footprint, onboarding friction, and recoverability are product features here,
not polish — a team without a platform engineer cannot absorb a stack that needs
one. The milestones are scoped around exactly that; see the roadmap.

## Non-goals

These are settled scope decisions, not gaps. A change that adds machinery for
one of them is out of scope, and a review finding that asks for it should be
closed with a pointer here rather than fixed.

| Not a goal | Why |
| --- | --- |
| Concurrent or re-entrant `olf` invocation | `olf` is a single-operator CLI: one invocation at a time, on a workstation or a CI runner. `olf infra deploy` runs its phases sequentially in one process and relies on that. Do not add locks, leases, atomic-rename dances, or TOCTOU guards to deployment logic. The one exception is the shared caches under `OLF_HOME` (default `~/.openlakeforge`): the managed toolchain (`common/toolchain/{manager,download,install}.py`), the distribution payload (`common/distribution.py`) and the Helm chart cache (`common/deployment/charts.py`) are shared across checkouts and concurrent CI jobs, so they keep their `fcntl.flock` locks and atomic `os.replace` renames. |
| Windows support | Deployment targets are Linux and macOS. |

The audience is a small data team without a platform engineer, and that is a
design constraint rather than a market description: machinery those teams will
never exercise is not free. It costs runtime footprint, onboarding friction,
and reviewer attention — the three things this project treats as product
features.

This list is about the CLI process model, not about the deployed platform's
security. Authentication, credential scope, and stage data isolation in the
running stack are real requirements — open items are tracked as debt in
`docs/technical-debt.md`, not waived here.

## Orientation — read in this order

1. `README.md` — stack, deployment targets, local workflow
2. [GitHub milestones](https://github.com/OpenLakeForge/openlakeforge/milestones) — release scope and exit gates; the
   roadmap plan issue (#183) sequences them
3. `docs/architecture/overview.md` and `docs/architecture/provider-contracts.md`
4. `docs/adr/README.md` — the decision log index; each ADR describes what
   binds today, all worth reading
5. `docs/technical-debt.md` — the live debt register with a fix path per item
6. `docs/architecture/diagrams.md` — pod census and runtime topology

Current work is tracked in GitHub milestones. Issues carry `priority: P0/P1/P2`
labels expressing intended sequence within a milestone.

## Repository map

| Path | Contains |
| --- | --- |
| `lakehouse_code/bronze/<source>/` | Source-owned: `source.yaml` descriptor plus dlt extract |
| `lakehouse_code/silver/floe.yml`, `sources.yml` | The Floe 0.8 project spanning every domain, and its named Bronze sources |
| `lakehouse_code/silver/<domain>/` | Domain-owned: Floe `domain.yml` defaults and one file per entity in `contracts/` |
| `lakehouse_code/gold/` | The Gold dbt project: shared config, packages and macros, `models/_sources/<domain>.yml`, and a product-owned `models/<product>/` folder per product |
| `lakehouse_code/dashboards/superset/<dashboard>/` | Consumption-owned: Superset reports |
| `lakehouse_code/pipelines/` | The Dagster code location (`definitions.py`) and per-product overrides such as cadences (`products.py`) |
| `lakehouse_code/governance.yml` | Canonical domain/product business metadata descriptor; tables belong to a domain or product by schema, not by a list |
| `openlakeforge.yaml` | Project-root Deployment Profile v1; parsed and resolved by `olf profile validate`/`resolve` (ADR 0011) |
| `openlakeforge.conformance.yaml` | Local DEV+PROD conformance profile (#155); the nightly applies it verbatim (#220) |
| `packages/runtime/` | Project-code runtime package (`openlakeforge_runtime`): Dagster, dlt, dbt and Floe glue imported by `lakehouse_code` and the project-code image |
| `packages/core/` | Canonical provider-neutral descriptor and inventory package |
| `packages/lakehouse-services/` | Service clients and operations shared by `olf` and the platform API (ADR 0021); callers pass endpoints and credentials in |
| `packages/platform-api/` | The platform API (ADR 0021): token validation, the permission matrix (`permissions.toml`), its own `uv.lock` and tests |
| `tools/olf/` | The `olf` CLI — uv-managed deploy tooling, contracts, artifacts, scaffolding, e2e |
| `skills/` | Agent skills for people operating a stack with `olf`; validated by `olf check skills` |
| `infra/terraform/environments/` | Per-environment wiring; `contracts.tf` is the contract surface |
| `infra/terraform/foundations/` | Cluster creation (kind, AKS, EKS, Scaleway Kapsule, OVHcloud MKS); AKS and EKS also create the registry |
| `infra/terraform/modules/` | Component modules grouped by capability |
| `infra/helm/values/local/` | Helm values for the local profile |
| `images/project-code/` | The Dagster runtime image |
| `images/platform-api/` | The platform API image, built from `packages/platform-api` |
| `release/component-catalog.yaml` | Immutable version, digest pins, and the distribution version contract every `pyproject.toml` must match |
| `docs/schema/source.schema.json`, `docs/schema/governance.schema.json`, `docs/schema/glossary.schema.json` | Schemas `source.yaml`, `governance.yml` and `glossaries/*.yml` validate against |
| `lakehouse_code/glossaries/<name>.yml` | Business glossary descriptors (`Glossary`), discovered automatically |
| `docs/schema/deployment-profile.schema.json` | Schema for Deployment Profiles |

## Architectural rules

These are load-bearing. Breaking one means the change is wrong even if it works.

1. **Contracts before providers.** Components communicate through the provider
   contracts in `contracts.tf`, never directly with a provider. Adding a
   capability means extending the contract, then writing an adapter.
2. **Descriptors stay provider-neutral.** `lakehouse_code/governance.yml` and
   `lakehouse_code/bronze/<source>/source.yaml` must not name Polaris, Glue, S3,
   or SeaweedFS. Physical catalog and object-store names are derived from these
   logical identities by provider/deployment contracts, never embedded in the
   descriptors themselves — see `docs/schema/governance.schema.json` and
   `docs/schema/source.schema.json`.
3. **Three deploy phases, two lifecycles** (ADR 0002). `olf infra deploy` runs
   `foundation` → `platform` → `artifacts` in order, and each is selectable
   with `--phase`. Foundation and platform are static infrastructure that
   Terraform owns; artifacts is everything derived from `lakehouse_code/`.
   That static/dynamic split is the CD boundary — a code commit runs artifacts
   and never invokes Terraform. **Never make a platform apply wait on an
   artifact:** anything needing user code belongs in artifacts.
4. **`olf` owns repository orchestration** (ADR 0008). Cross-environment
   logic lives in `tools/olf` with tests. There is no tracked shell; `olf
   check structure` rejects it. The only exceptions are the `*.sh.tftpl`
   templates Terraform renders into in-cluster Jobs, each listed with its
   reason in `SHELL_TEMPLATES`; a new one fails the check until it is listed. `olf` is the only orchestration surface —
   there is no `Makefile`.
5. **No hardcoded product knowledge in shared code.** Product lists, job names,
   table names, and dashboard names are moving to descriptor-driven discovery.
   Do not add new ones.
6. **Pins are immutable.** Images are pinned by digest and recorded in
   `release/component-catalog.yaml`. Changing a version means updating the
   catalog in the same change; `olf check components` enforces this.
7. **No credentials in generated artifacts or runtime defaults.** The Floe
   profile the code location renders names Secret-backed environment variables,
   never their values, and Floe and dagster-floe are not patched at run time.
   Secrets reach pods through
   Kubernetes Secret references.
8. **An ADR describes what binds today.** Anything that moves a component
   boundary, replaces a technology, or changes the deploy model must be
   reflected in `docs/adr/`. When a decision changes, **rewrite the ADR that
   owns it** and note what changed in its History footer — do not stack a new
   ADR that supersedes an old one and leave both to be read. Add a new
   numbered ADR only for a genuinely new decision area, with an entry in
   `docs/adr/README.md`. If an ADR contradicts the code, one of the two is a
   bug; say which in the pull request.

## Writing code here

Three failure modes show up repeatedly in generated changes. Each costs more to
review than it saved to write.

**Comments carry the why, never the what.** A comment earns its place by
recording something the reader cannot recover from the code: a provider
constraint, an upstream bug, a trade-off, a reason the obvious approach fails.
Two examples of the house pattern —
`tools/olf/olf/infra/deployment/cloud/config.py` explaining why `var_file` and
`foundation_var_file` are separate channels (because a shared one would fail
Azure's `-var-file` validation), and `tools/olf/tests/conftest.py`'s toolchain
fixture explaining that without it, tests download real binaries into the
developer's home directory.

Do not narrate. No `# Step 1: ...` sequences, no docstring on a three-line
helper whose name already says it, no comment restating the line beneath it.
Deleting a comment should lose information; if it does not, it should not have
been written.

**Tests assert behaviour, not implementation.** A correct rewrite of the
implementation must keep the test passing. Do not assert on private attributes
or internal call order, and do not write a mock that restates the function body
— that tests the mock. Drive behaviour from fixtures, as
`tools/olf/tests/common/test_contracts_check.py` does with its invalid-descriptor
files. One module per `olf` module, broadly; new `olf` behaviour ships with
tests in the same change.

**Every claim in the docs is verified before it ships.** Run the command, or
grep the path, or do not write the sentence. This is not hypothetical: four
places in this repository documented `olf infra e2e run --suite smoke` as *the*
end-to-end validation while `e2e/_runner.py` only launches
`inventory.default_product`, so the advertised check could pass with another
product's pipeline broken. When a doc names a module, flag, path, or default,
check it against the tree in the same change.

No marketing adjectives, and no restating a heading as its own first sentence.

## One change per pull request

A pull request should be reviewable in one sitting. **Over roughly 15 files or
600 changed lines, split it** — and say in the body why the remainder is a
separate change.

This is a hard-won rule, not style. The v0.2/v0.3 milestones landed as pull
requests of 104, 120, and 89 files; review findings per change rose with them,
because a diff that size gets skimmed rather than read, by humans and review
bots alike. The gates below all pass on a 4,000-line change, so nothing except
this rule stops one.

Split along the seams the architecture already has:

1. The contract change (`contracts.tf`, `olf/common/provider_contracts/`, a schema) with
   its tests, and no adapter using it yet.
2. One pull request per provider adapter — local, then AWS, then Azure.
3. Docs and ADR updates land with the change that makes them true, not after.

A vertical slice through one provider is a better first pull request than a
horizontal one across all three: it proves the contract against a real caller
before two more adapters are written to the same assumptions.

## Standards

**Python.** 3.12 — `project-code` requires `>=3.12,<3.13`, `tools/olf` requires
`>=3.12`. Ruff with line length 120 and rules `E,F,W,I,UP,B`; configuration in
`tools/olf/pyproject.toml`. Follow the surrounding style: `from __future__ import
annotations` at module top, type annotations on public functions, frozen
dataclasses for value objects.

**Tests.** pytest under `tools/olf/tests/`. See "Writing code here" above.

**Terraform.** Modules follow `main.tf` / `variables.tf` / `outputs.tf`;
`olf check structure` requires all three for registered Terraform modules.
Variables carry a `description` and an explicit `type`.

**Docs.** Hard-wrap around 80 columns, as the existing files do. Prefer tables
over prose for anything enumerable. No plain box-and-arrow Mermaid flowcharts —
the architecture charts use the Kubernetes-icon SVG toolkit in
`docs/architecture/diagrams/src/`; sequence diagrams are fine.

**Published docs.** openlakeforge.dev renders the pages listed in
`docs/navigation.yaml`, synced from a release tag. `olf check docs` fails
when a Markdown file under `docs/` is neither listed nor excluded there, or
when a relative link or `#anchor` does not resolve. So a page that moves
updates the manifest and every link to it in the same change. Pages follow
these rules so they read the same on GitHub and on the site:

- One `# ` title per page. The first paragraph says what the page is for in
  one or two sentences; the site uses it as the search snippet.
- Relative links between docs, never GitHub URLs to files in this repository.
- Charts as `-light.svg` / `-dark.svg` pairs in `docs/assets/`, embedded with
  `<picture>`.
- Callouts as GitHub alerts (`> [!NOTE]`, `> [!TIP]`, `> [!WARNING]`).
- No emoji in headings; numbered lists for procedures.
- Every command block is copy-pasteable and runs as written.
- A tutorial lesson opens with *You will* (with a time) and *Start from* (the
  project state it expects), and ends with *Check it worked* (one command and
  its output, or a browser procedure when the outcome is a person's access),
  *What you learned* and *Next*. Lesson 1 starts from the Quickstart's
  deployment; every other lesson continues the previous one. Lessons 1–7 are
  the core tutorial on a local Slim-then-Full deployment; lessons 8 to 10
  (sign-in, stages and the cloud) are listed as a separate group in the navigation.

**Commits.** `type: subject`, imperative, lowercase after the colon. Types in
use: `feat`, `fix`, `docs`, `refactor`, `chore`. The body explains why.

**Structure.** `olf check structure` holds the repository skeleton contract and
rejects tracked shell scripts. A new file that should always exist must be
registered there.

## Gates — all must pass before opening a pull request

```bash
uv run --project tools/olf olf check all
uv run --project tools/olf ruff check tools/olf packages/core packages/runtime packages/lakehouse-services
uv run --project tools/olf ruff format --check .
uv run --project tools/olf mypy --config-file tools/olf/pyproject.toml tools/olf/olf packages/core/openlakeforge_core packages/runtime/openlakeforge_runtime packages/lakehouse-services/openlakeforge_services
uv run --project tools/olf pytest tools/olf/tests --cov --cov-config=tools/olf/pyproject.toml
```

Run all four from the repository root, which is what the relative paths above
are written against. Coverage also needs `--cov-config` because it will not
otherwise find its settings — without the flag it silently measures line
coverage only and enforces no threshold at all.

**Type checking** covers every module in `tools/olf/olf` and in the three shared
packages (`packages/core`, `packages/runtime`, `packages/lakehouse-services`); none is exempt, and
the gate stays strict -- a new type error anywhere fails it (mypy's own
`strict` flag is deliberately off; the config comment says why). Fix the
error rather than silencing it: no blanket `# type: ignore`, and a narrow one
carries a comment saying why. Adding an `ignore_errors` override in
`tools/olf/pyproject.toml` needs a reason in the pull request body — and is
almost always the wrong answer to a new type error.

**Coverage** is a ratchet: a floor at 81% branch coverage that a change may
not lower. Raise the floor when it rises; never lower it to go green.

`olf check all` runs the check targets above plus the release-readiness
gate. `.github/workflows/checks.yml` runs each of its targets on every pull
request, split over its jobs.

`main` is protected by the `main_protection` repository ruleset, so some of
those checks are merge-blocking. Seven contexts are required, and pull requests
merge through a **merge queue**: "Merge when ready" adds a pull request to it,
and the queue re-runs the required checks on the pull request merged with
`main` and everything queued ahead of it, then squash-merges. A pull request
therefore no longer needs updating from `main` by hand; `checks.yml` runs on
`merge_group` for that reason. `Deploy slim kind smoke` is required on the pull
request but skipped in the queue, where it would hold up every merge; it runs
again on `main`. A red smoke there means two merged changes break together.

| Required to merge | Not required |
| --- | --- |
| Validate repository structure | Validate release readiness |
| Validate infrastructure contracts | Test runtime with Dagster |
| Validate provider contracts | Lint and type-check Python |
| Validate project-code runtime | Validate platform API |
| Validate deployment tooling | Test the walkthrough sign-in in Chromium |
| Validate product dbt projects | The scenarios of `e2e-scenarios.yml` |
| Deploy slim kind smoke | |

The ruleset also **requires every review thread to be resolved**, which is what
usually blocks an otherwise-green pull request: `mergeStateStatus` reads
`BLOCKED` with each check passing. Approvals are not required, but a change
GitHub cannot attribute to its author needs one. Merges are squash or rebase
only, and `main` rejects deletion and force-pushes.

Read the live rules with
`gh api repos/OpenLakeForge/openlakeforge/rules/branches/main`.
The branch-protection endpoint (`.../branches/main/protection`) returns 404
"Branch not protected" because this is a ruleset rather than classic branch
protection — that 404 is not evidence that `main` is unprotected.

When a change touches the deployed stack, verify at runtime as well:

```bash
uv run --project tools/olf olf infra deploy
uv run --project tools/olf olf infra e2e run --env local
```

`olf infra e2e run --env local` launches every product pipeline, verifies Silver and Gold
tables through Trino (the Polaris catalog on a stage without Trino), checks
Superset dashboards and OpenMetadata assets, and
confirms ops-bucket artifacts exist.

To run it on GitHub instead (a cloud agent has no cluster), dispatch
`local-full-e2e.yml`. A manual run is DEV only with the core checks; the
nightly alone runs everything. Opt in to more with inputs, and give it your own
Deployment Profile as text, since a dispatch cannot read files outside the
repository:

```bash
gh workflow run local-full-e2e.yml --ref "$(git branch --show-current)" \
  -f "profile=$(cat openlakeforge.yaml)" -f checks=core -f stage_scope=dev-only
```

Other inputs: `checks` (`none`, `core`, `all`), `groups` (the parts of the DEV suite
to run, such as `access governance`; empty runs all), `stage_scope`,
`restore_drill`, `stage_drill`, `registry_pull_check`, `profile_path` (a profile
committed to the branch). With `profile` or `profile_path`, the profile decides the stages.
Without them, `stage_scope` is `dev-only`, `dev+prod` or `dev+uat+prod`, whose
UAT suite runs the product pipelines and the `isolation` group.

To check one kind of deployment, dispatch `e2e-scenarios.yml` instead. Each
scenario of `.github/e2e-scenarios.yaml` deploys its own profile on its own
runner and runs only its check groups there. Those marked `weekly` hold the slow
drills (logs, restore, stage removal, image pull, measurements) and run on
Saturdays; the others run nightly. A pull request runs at most two of the nightly
ones, picked from its changed files by their `paths`; they do not block the
merge. Name some to run only those:

```bash
gh workflow run e2e-scenarios.yml --ref "$(git branch --show-current)" \
  -f "scenarios=compute-polars compute-spark"
```

## Guardrails

- Never commit to `main`. Branch, then open a pull request.
- Never put a stage binding -- a bucket, endpoint, namespace or Secret name --
  in the Floe project under `lakehouse_code/silver/`. Storages and the catalog
  come from the profile `packages/runtime/openlakeforge_runtime/floe_profile.py` renders on the pod.
- Never unpin an image or chart to make something work.
- Never widen scope beyond the issue. Note adjacent problems in the pull request
  body instead of fixing them silently.
- If a gate fails for a reason unrelated to the change, say so in the pull
  request rather than working around it.
- Ask before inventing facts that belong to the maintainer: security contacts,
  ownership, support commitments, or anything that implies a promise to users.

## Known gaps

Governance artifacts — `SECURITY`, `SUPPORT`, `GOVERNANCE`, and `CODEOWNERS` —
do not exist yet, and there is no dependency-update automation.
`main` itself is protected; see "Gates" for what that ruleset enforces.
Tracked in
[#37](https://github.com/OpenLakeForge/openlakeforge/issues/37). Until they land, this
file and `CONTRIBUTING.md` are the contribution guide.
