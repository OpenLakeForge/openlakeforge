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
the platform, deploys it.** The image holds the Dagster definitions, Floe's
Python core, the dlt pipelines, the dbt and Floe projects and the OpenLakeForge
libraries. Terraform owns the Dagster control plane and a stable external gRPC
workspace, but no project image or code location. `olf infra project deploy`
owns the `openlakeforge-project` Helm release that points the workspace at the
stage's verified image, so a platform apply never resets active user code.
Enforced by: `modules/orchestration/dagster` and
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
manifest in memory from the Floe project and the profile it renders for its
stage; no manifest is generated, published or versioned, and there is no Floe
runner image. A run launches one `kubernetes_job` per domain (`job_scope:
domain`) in the stage namespace, under the `dagster` service account, on the
run pod's image digest. The Job runs `floe run` on the selected entities, up to
4 at once, never two that write the same table, with every merge
entity in one slot. Credentials reach it only as Secret references
([execution](../architecture/floe-validation.md)). Enforced by:
`packages/runtime/openlakeforge_runtime/floe_profile.py`.

**D6. dbt reads its stage from the run pod's environment and re-parses every
run.** The image holds one dbt profile whose every connection value is an
`env_var()` with no stage default, and a Gold manifest parsed once at build
with placeholders for the asset graph. Asset keys never carry a catalog or
schema, so the graph is the same in every stage. Each `dbt build` re-parses
into its own target path; the image ships no partial-parse state. A stage that
leaves a required variable unset fails the run rather than reach another stage.
The Gold project reaches `openlakeforge_dbt` through
`OPENLAKEFORGE_DBT_PACKAGES_DIR`, never a relative path. Enforced by:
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
2Gi memory limit and no CPU limit. A project sizes each Dagster job per stage
in `jobs.yml` (ADR 0005 D1). Time limits stay with `spec.jobs.size`, set before
any project code is deployed. Sizing never changes how a job runs: steps share
the run pod unless the compute engine computes inside the dbt step (ADR 0025),
where each step gets its own Kubernetes Job. On `scaleway` and `ovhcloud`,
activation refuses a request no node can hold
([`jobs.yml`](../reference/descriptors.md#jobsyml)). Enforced by:
`run_pod_resources` in
`infra/terraform/modules/orchestration/dagster/variables.tf`,
`_require_job_sizes_fit_a_node` in
`tools/olf/olf/infra/deployment/activation.py`, and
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
| One code location per domain | A pod per domain with no independent release or isolation |
| Control plane on the project-code image | A platform apply would need a project build first |
| A `job_image` rendered at platform apply | Names a build no stage activated (#740) |
| User deployments owned by the Terraform release | A platform apply reset active user code |
| A Floe runner image and published manifests | Stage-bound output inside a promotable revision |
| Per-provider dbt profiles | One image digest could not serve every stage |
| Re-extracting incremental Bronze on a refresh | Replaced history with whatever the source still had |

## History

- Undated: New record. Merges the former 0003, 0004, 0014's code-location half
  and 0019.
- 2026-09-03 (#115): D1, D2, D4 added: activation owns the user deployment.
- 2026-09-09 (#185): D8 added.
- 2026-10-28 (#533): D5: Floe runs in the project-code image, one Job per
  domain.
- 2026-10-28 (#546): D6: one `env_var()` profile.
- 2026-10-30 (#342): D9 added.
- 2026-11-01 (#740): D3 added.
- 2026-11-01 (#627): D6: the dbt package is found through
  `OPENLAKEFORGE_DBT_PACKAGES_DIR`.
- 2026-11-02 (#342): D9: a `bronze` refresh no longer re-extracts.
- 2026-11-02 (#325): D10: run pods get default requests and limits.
- 2026-11-04 (#558): D2: nothing renders `job_image`.
- 2026-11-20 (#1339): D7: the entry point is
  `lakehouse_code.pipelines.definitions`.
- 2026-12-16: D10: `jobs.yml` sizes dlt, Floe and dbt jobs.
- 2026-12-18 (#1944): D10: `jobs.yml` sizes each Dagster job; only the compute
  engine gives a step its own Job.
- 2026-12-19 (#1944): D10: an OOMKilled pod names the setting; activation
  refuses a size that fits no node.
- 2026-12-27: D5: entities run in parallel, not `sequential`.
