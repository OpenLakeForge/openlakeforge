# ADR 0025: Gold compute engines — one in-pod runner for single-node engines, a service for distributed ones

| | |
| --- | --- |
| Status | Binding: D1 to D5 describe how Polars, DuckDB and Spark in local mode run today (#1941, #1945); D6 is proposed, not built |
| Built | local and onprem with SeaweedFS ✔ (Polars, DuckDB, Spark; vended) · Scaleway, OVHcloud and onprem with the customer's S3 store ✔ (Polars, DuckDB, Spark; keyed) · AWS ✘ (Glue, D5) · Azure ✘ (not run) · Gold maintenance on tables they built ✔ (onprem, keyed, through Trino) · Gold maintenance through PyIceberg on tables Trino, Polars, DuckDB and Spark built ✔ (local, vended; DuckDB also keyed, #1975) |

## Context

Gold can build on Trino, Polars, DuckDB or Spark in local mode (ADR 0001 D6,
ADR 0011 D1), and more engines will follow: Spark on a cluster, others. Each
must reach the stage's Iceberg tables on every provider. The credentials
differ by provider, not by engine: Polaris vends them where the store has STS,
and elsewhere the engine uses the stage's key (ADR 0019 D4). If every engine
solved storage for every provider, the work would grow as engines × providers.
The single-node engines also have the same needs: a pod sized for the build,
the catalog token, the stage's storage, and nothing kept between builds.
Distributed Spark is different. A cluster takes too long to start for each
build, so it has to exist before the build, like Trino.

## Decision

**D1. A Gold compute engine is either in-pod or a service.** An in-pod engine
computes inside the dbt step's own pod and keeps nothing between builds:
Polars, DuckDB and Spark in local mode today, and any later single-node
engine. A service engine is a long-lived cluster per stage that dbt connects
to: Trino today, and distributed Spark (D6). Enforced by: `_IN_POD_ADAPTERS`
in `packages/runtime/openlakeforge_runtime/dbt/render_profiles.py`.

**D2. Every in-pod engine runs in the same runner.** That runner is the
product's dbt step as a Kubernetes Job from `k8s_job_executor`, sized per stage
by `jobs.yml` and inheriting the code server's environment and Secret
references (ADR 0006 D10). No engine has its own launcher, pod spec or sizing.
Enforced by: `_executor` in
`packages/runtime/openlakeforge_runtime/product_dagster.py`.

**D3. The runner, not the engine, owns storage credentials.** Activation
derives one mode per stage from the provider contract, `vended` or `keyed`
(ADR 0019 D4), and sets it as `OPENLAKEFORGE_STORAGE_CREDENTIALS_MODE`. The
pod carries the per-build Polaris token and the stage's storage Secret. A
provider is wired once, for every in-pod engine. Enforced by:
`storage_credentials_mode` in `tools/olf/olf/infra/deployment/activation.py`.

**D4. An in-pod engine is a dbt adapter and one profile template with two
outputs.** `runtime` asks Polaris to vend. `runtime_keyed` asks for no
delegation and names the stage's key. The mode chooses between them. Every keyed
output uses the Polars profile's keyed endpoint, region, path style and key:
DuckDB's PyIceberg commits take its catalog settings key for key, and Spark's
S3FileIO the same values. An engine carries no credential code and
no provider rule of its own. Enforced by:
`tools/olf/tests/runtime/test_render_profiles.py`.

**D5. One provider rule and one image gate cover every in-pod engine.** In-pod
engines are accepted where Polaris catalogs Gold: `local`, `onprem`,
`scaleway` and `ovhcloud`. They are refused on AWS, where Gold is in Glue, and
on Azure, where none has run. An engine becomes selectable only once it ships
both outputs (D4). Activation refuses a revision built at runtime contract 1
on a keyed stage: contract 2 marks the images that carry the keyed profiles. Enforced by:
`_compute_engine` in `tools/olf/olf/common/profile.py` and
`require_keyed_profile` in `tools/olf/olf/infra/deployment/activation.py`.

**D6. A distributed engine is a service: one cluster per stage, created
before any build, which dbt connects to.** For Spark, that is a Spark Connect
or Thrift server per stage, deployed in the platform phase and sized with the
stage like the query engine, which dbt-spark connects to. The cluster holds
the stage's storage credentials itself, as Trino does, so it is outside the
D2 runner. Not built: `spec.compute.engine: spark` is local mode (D1). A
distributed Spark gets its own value only once its chart and a conformance
gate exist, and this decision is rewritten to say how it binds.

## Consequences

- A new single-node engine costs an adapter in the image, a profile template
  and an enum value: no Terraform, launcher or provider work.
- A new provider costs its contract and mode once (ADR 0019 D4), and every
  in-pod engine runs there.
- An in-pod build is bounded by the largest Job size in `jobs.yml`. A model
  larger than one pod can spill (DuckDB) or needs a service engine.
- In keyed mode every in-pod build holds the stage-wide key, a risk ADR 0019
  D4 accepts. Remote signing would remove it for every engine at once.
- AWS has no in-pod engine until Gold is catalogued where the in-pod engines
  can commit with the pod's identity.
- An in-pod engine maintains nothing. Maintenance does not depend on the engine
  that wrote the table: one job, `iceberg_maintenance`, covers Silver and Gold
  with `spec.maintenance.engine` (#173). `bergman`, the default where Polaris is
  the catalog, runs the Bergman binary of the project-code image in the run pod,
  with the stage's token and storage key and no query engine, pod or image of
  its own. `trino` uses the Trino the stack already runs, and is refused where
  it runs none; it is the only choice on AWS (Glue) and Azure. Floe, which
  maintained Silver and, through PyIceberg, Gold, no longer does: on the same
  tables Bergman was four times faster with a quarter of the memory. Enforced
  by: `_maintenance_engine` and `resolve_topology` in
  `tools/olf/olf/common/profile.py`, and `maintain_iceberg` in
  `packages/runtime/openlakeforge_runtime/product_dagster.py`.

## Boundaries

| Not decided here | Where |
| --- | --- |
| Which engines exist and how each writes Gold | ADR 0001 D6 |
| How a stage selects its engine | ADR 0011 D1 |
| The credential modes, their rule and their risk | ADR 0019 D4 |
| Run pods, step Jobs and `jobs.yml` sizing | ADR 0006 D10, ADR 0005 D1 |
| Floe's Silver Jobs, which read the same stage Secret through their own runner | ADR 0006 |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| A runner or Job template per engine | Each would repeat the pod, sizing and Secret wiring that D2 holds once |
| Credential handling per engine and provider | Work grows as engines × providers, and the engines would drift apart |
| In-pod engines on vended stores only | Refuses every store without STS: Scaleway, OVHcloud and customers' stores |
| A Spark cluster created for each build | Too slow to start for a dbt build. A service per stage starts once |

## History

- 2026-12-18 (#1945): D1 to D6 added; D6 proposed, not built.
- 2026-12-21 (#1975): Consequences: Floe maintains Gold wherever Polaris
  catalogs it.
- 2026-12-26 (#173): Consequences: compaction with Bergman as an option of
  `gold_maintenance`.
- 2026-12-27 (#173): Consequences: one job maintains Silver and Gold, with
  Bergman or Trino (`spec.maintenance.engine`) and no longer with Floe.
