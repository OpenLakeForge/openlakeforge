# ADR 0006: Dagster runtime and code locations

| | |
| --- | --- |
| Status | Binding |
| Built | local ✔ · AWS and Azure: proof of concept (ADR 0010) |

## Context

How user code reaches the Dagster pods decides the runtime footprint and the
deploy loop. One built project is promoted unchanged from stage to stage (ADR
0012), so nothing Dagster loads can be bound to a stage at build time, and a
platform apply must not depend on, or reset, the user code a stage is running.

## Decision

**D1. One project-code image carries all user code, and stage activation, not
the platform, deploys it.** The image holds the Dagster definitions and
connectors, Floe's Python core, the dlt pipelines, the dbt and Floe projects,
`openlakeforge-core` and `openlakeforge_runtime/`. The Terraform-owned Dagster
control plane owns the webserver, daemon, database, RBAC and a stable external
gRPC workspace, and no project image or code location. `olf infra project
deploy` owns the `openlakeforge-project` user-deployment Helm release, which
points that workspace at the stage's verified image, so a platform apply never
resets active user code. Enforced by: `modules/orchestration/dagster` and
`tools/olf/olf/infra/deployment/activation.py`.

**D2. The control plane runs the upstream Dagster image, and the run launcher
names no image.** The webserver and daemon run a digest-pinned upstream image
from `release/component-catalog.yaml`, since neither imports `lakehouse_code`.
The `K8sRunLauncher` is given no `job_image` on any entry point, `olf infra
deploy`'s artifacts phase included, so each run starts on its code location's
own image: the digest stage activation set. Enforced by:
`infra/terraform/modules/orchestration/dagster`, which renders no `job_image`.

**D3. Activation ends only when every code location reports the activated
digest.** A launched run takes its image from the webserver's cached snapshot,
so after the rollout activation reloads every contracted location through the
stage webserver's GraphQL (`reloadRepositoryLocation`) and waits, for a bounded
time, until each reports the activated digest. A webserver that does not is an
activation failure, handled like a pointer that will not commit. Enforced by:
the reload in `packages/lakehouse-services/openlakeforge_services/dagster.py`,
called by activation. The daemon refreshes its own workspace every minute.

**D4. Anything else that needs project code rides the activation release.**
It then runs on the digest its stage actually runs. The pod-log archiver
(`openlakeforge_runtime.k8s_log_archive`), where ADR 0022 still renders it, is
in that release through the user-deployments subchart's `extraManifests`.
Enforced by: `_user_values` in `tools/olf/olf/infra/deployment/activation.py`.

**D5. Floe runs as one Kubernetes Job per domain, on the project-code image,
from a profile rendered on the pod.** The code location builds the Floe
manifest in memory from the Floe project and the profile it renders for its own
stage; no manifest is generated, published or versioned, and there is no Floe
runner image. The profile's runner is `kubernetes_job` with `job_scope:
domain`: a run launches one Job per domain in the stage namespace, under the
`dagster` service account, on the run pod's image digest, running `floe run` on
the selected entities in `sequential` order. Credentials reach it only as Secret
references ([execution](../architecture/floe-validation.md)). Enforced by:
`packages/runtime/openlakeforge_runtime/floe_profile.py`.

**D6. dbt reads its stage from the run pod's environment and re-parses every
run.** The image holds one dbt profile whose every connection value is an
`env_var()` with no stage default, and a Gold manifest parsed once at build
with placeholder values, which Dagster reads for the asset graph. Asset keys
come from domain, product and node names, never a catalog or schema, so the
graph is the same in every stage. Each `dbt build` gets its own target path and
re-parses with the pod's environment; the image ships no partial-parse state.
A stage that leaves a required variable unset fails the run rather than reach
another stage. The Gold project reaches `openlakeforge_dbt` through
`OPENLAKEFORGE_DBT_PACKAGES_DIR`, never a path relative to the project, so a
customer repository resolves it too. Enforced by: the templates in
`packages/runtime/openlakeforge_runtime/dbt/profiles/` and
`render_profiles.py`.

**D7. One merged code location by default.** The deployed configuration is
one location, `openlakeforge-dagster`, loading
`lakehouse_code.pipelines.definitions`, which builds the Bronze, Silver and
maintenance definitions and one `<product>_pipeline` job per product in
`governance.yml`. `code_locations` stays a list, so a deployment can configure a
split. Enforced by: `openlakeforge_runtime.code_location.build_code_location`
and the `code_locations` local of each environment root.

**D8. The provider contract owns the code-location set.** Terraform renders the
webserver's `workspace.yaml` from it and `olf infra project deploy` renders one
user deployment per entry; each Service is named after its deployment, so both
must produce the same names or the webserver points at Services that do not
exist, with no error at apply time.
`stages.<name>.orchestration.code_locations` carries
`{name, definitions_module}` per entry, emitted by every root and read back by
`olf`. Neither consumer holds its own copy. Enforced by:
`olf.common.provider_contracts`.

**D9. A full refresh is a property of one run, carried by a run tag.** The tag
`openlakeforge/full_refresh` (`bronze` or `gold`) is the contract between
whoever launches the run and the runtime, and reaches every asset of the job
without a config schema. A full refresh re-ingests Bronze and never
re-extracts: cursors and files stay. What each scope rebuilds, and the second
tag `bronze` needs, are in
[Full refresh](../reference/descriptors.md#full-refresh). Enforced by:
`packages/core/openlakeforge_core/runs.py`.

**D10. Runs execute in isolated pods on the project-code image, with default
resources.** By default a run pod requests 250m CPU and 512Mi memory, with a
2Gi memory limit and no CPU limit; it also runs the dlt extract and dbt on
Trino. A project sizes each Dagster job in `jobs.yml`, per stage where they
differ (ADR 0005 D1), from the named sizes in `release/job-sizes.yaml`. Time
limits stay with `spec.jobs.size`, because the platform sets them before any
project code is deployed. Sizing never changes how a job runs: its steps share
the run pod, unless the compute engine computes inside the dbt step (ADR 0025);
then each step gets a Kubernetes Job and the dbt step its own size. Floe sizes
its Jobs by the Dagster job that launches them. A pod that is OOMKilled fails
the run with the `jobs.yml` setting to raise, and on `scaleway` and `ovhcloud`
activation refuses a part whose request no node of the pool can hold
([`jobs.yml`](../reference/descriptors.md#jobsyml)). Enforced by:
`_require_job_sizes_fit_a_node` in
`tools/olf/olf/infra/deployment/activation.py`, `run_pod_resources` in
`infra/terraform/modules/orchestration/dagster/variables.tf`, `_executor` and
`_job_sizes` in `packages/runtime/openlakeforge_runtime/product_dagster.py`,
`packages/runtime/openlakeforge_runtime/oom_hint.py`, and
`packages/core/openlakeforge_core/job_profiles.py`.

## Consequences

- The promotion loop is `olf infra project build`, then `olf infra project
  deploy` per stage; `olf infra deploy --phase artifacts` builds the same
  revision and activates it on its one DEV stage.
- Adding a product adds a job with no platform edit (ADR 0005).
- Floe costs a pod per domain per run, in exchange for isolation from the run
  pod's memory and credentials.
- Every run re-parses the whole Gold project, which takes seconds.
- A locally built, never-pushed image is loaded into kind and runs with
  `imagePullPolicy: Never`:
  [project revisions](../architecture/project-revisions.md#stage-activation).

## Boundaries

| Not decided here | Where |
| --- | --- |
| What a revision freezes, and how stages bind on the pod | ADR 0012 |
| The `lakehouse_code/` layout and dbt product selection | ADR 0004 |
| The lifecycle phases a platform apply and an activation belong to | ADR 0002 |
| Pod log collection and the archiver's future | ADR 0022 |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| One code location per domain | Every location used the same image and redeployed together: a pod per domain with no independent release or dependency isolation |
| Control plane on the project-code image | A platform apply would depend on a project build having happened |
| A `job_image` rendered at platform apply | It names a build no stage activated; a restarted webserver kept launching the previous revision (#740) |
| User deployments owned by the Terraform Dagster release | A platform apply reset active user code |
| A separate Floe runner image and per-stage published manifests | Stage-bound output inside a promotable revision; Floe builds the manifest in memory |
| Per-provider dbt profiles chosen by `DBT_PROFILE_ENV` | One image digest could not serve every stage |
| Re-extracting incremental Bronze on a `bronze` refresh | Replaced a source's history with whatever its connector could still fetch |

## History

- Undated: New record. Merges the former 0003, 0004, 0014's code-location half
  and 0019, which had superseded 0014's per-domain split.
- 2026-09-03 (#115): D1, D2, D4 added: activation owns the user deployment.
- 2026-09-09 (#185): D8 added: the contract owns the code-location set.
- 2026-10-28 (#533): D5: Floe runs in the project-code image, one Job per
  domain.
- 2026-10-28 (#546): D6: one `env_var()` profile replaces the per-provider
  profiles.
- 2026-10-30 (#342): D9 added: a run tag asks one run for a full refresh.
- 2026-11-01 (#740): D3 added: activation reloads every code location.
- 2026-11-01 (#627): D6: the dbt package is found through
  `OPENLAKEFORGE_DBT_PACKAGES_DIR`.
- 2026-11-02 (#342): D9: a `bronze` refresh no longer re-extracts.
- 2026-11-02 (#325): D10: run pods get default requests and limits.
- 2026-11-04 (#558): D2: the artifacts phase activates a revision too, so
  nothing renders `job_image`.
- 2026-11-20 (#1339): D7: the entry point is
  `lakehouse_code.pipelines.definitions`.
- 2026-12-16: D10: `jobs.yml` sizes dlt, Floe and dbt jobs.
- 2026-12-18 (#1944): D10: `jobs.yml` sizes each Dagster job; only the compute
  engine gives a step its own Job.
- 2026-12-19 (#1944): D10: an OOMKilled pod names the setting to raise;
  activation refuses a size that fits no node on `scaleway` and `ovhcloud`.
