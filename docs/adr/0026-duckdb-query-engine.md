# ADR 0026: DuckDB query engine — one on-demand pod per person and stage, behind a query gateway

| | |
| --- | --- |
| Status | Proposed |
| Built | local ✔ (kind, one stage; #2042) · onprem ✘ (not run) · AWS and Azure not planned |

## Context

Trino answers every SQL query today (ADR 0001 D6). It is heavy and slow to
start, and a small team pays for it while no one is querying. DuckDB is a
lighter second engine for people's own SQL. DuckDB has no users or
permissions of its own: one instance shared by a stage would let one person's
session, settings and credentials reach another's. The engine therefore runs
one process per person, only while that person queries. Polaris must still
decide what each person can read (ADR 0003, ADR 0019), so DuckDB reaches
tables with the person's own token and credentials that Polaris vends. A
store that cannot vend (no STS) cannot serve it. The person's SQL runs inside
the pod, so the pod must hold nothing worth stealing and reach nothing it does
not need. The Platform API (#889) already sits between the Portal, `olf query`
and the engine, and must not gain Kubernetes rights.

## Decision

**D1. `spec.query.engine: duckdb` is experimental.** It is for Slim only, on
stages whose storage vends credentials (STS), and only for the Portal SQL
editor and `olf query`. Superset and OpenMetadata stay on Trino (#890).
Enforced by: `QueryEngine` and the profile checks in
`tools/olf/olf/common/profile.py`, extended by #1990.

**D2. One DuckDB pod per person and stage, made by agent-sandbox from a
`SandboxClaim` that the stage's query gateway creates.** The claim names a
`SandboxWarmPool` with `replicas: 0`, because a claim must name a pool, so no
pod runs while no one queries. Claim names are unique per session, and the
gateway finds a person's claim by label. The agent-sandbox controller and CRDs
are pinned and deployed only for stages that select DuckDB. Enforced by:
`release/component-catalog.yaml` (#1991) and the gateway's claim manager
(#1989).

**D3. A pod starts when a person begins to write SQL on the Portal query page or
on the first query, never at Dex sign-in or when the page only opens.** It is
deleted 15 minutes after the last query, and 8 hours after creation whatever its
activity. The claim sets
`lifecycle.shutdownTime` with `shutdownPolicy: Delete`; the gateway patches it
forward on each query and caps it at creation plus 8 hours. Enforced by: the
gateway's claim manager (#1989) and the Portal's call on the first SQL written
(OpenLakeForge/openlakeforge-portal#58).

**D4. The pods run in their own namespace, `olf-<stage>-query`, not in the
stage namespace.** The namespace has default deny, ingress only from the
stage's gateway, and egress only to Polaris, the object store and DNS. The
stage namespace is not used because its policies would add the stage's egress
and ingress to the pod. Enforced by: `release/network-flows.yaml` and the
namespace templates (#1992).

**D5. The gateway talks to the pod with DuckDB's Quack protocol.** Quack is
bound to `127.0.0.1` behind a TLS sidecar, and the gateway sends each
statement with `quack_query()`, never a Quack `ATTACH`. Each pod gets a random
Quack token, passed in the claim's `spec.env`, because agent-sandbox v1.0.15
accepts only literal values there. The token is readable wherever claims,
sandboxes or pods in `olf-<stage>-query` are readable. The namespace grants
reading claims to the gateway alone, and the agent-sandbox controller has its
rights on them in the query namespaces only (ADR 0017 E7). Three components with
a cluster-wide right to read pods are accepted: cert-manager and Traefik, which
already read every Secret (ADR 0017 E4, E5), and kind's storage provisioner.
cert-manager's chart can also create and delete pods, so it could start a pod
with the gateway's label, which the NetworkPolicy would let through; this is by
reading the rules, not tested.
Any other reader fails the e2e. Each stage's pods share one wildcard
certificate for `*.olf-<stage>-query.svc.cluster.local`, issued by the
cluster's one ClusterIssuer `local-ca`; the gateway verifies the sidecar against
that CA, whose root is the ConfigMap `olf-local-ca`, and checks the hostname. A
per-stage CA was dropped because the root is already published and a second one
would need its own publishing step. Enforced by: the gateway's execution layer
(#1993), the Role and RoleBindings of the namespace (#1992, #1995), the
certificate (#1992) and the e2e check of who can read the token
(`tools/olf/olf/infra/e2e/_duckdb_security.py`, #1998).

**D6. The containment is DuckDB's own lock.** The pod's entrypoint starts
`quack_serve`, then sets `allowed_directories` (the stage's buckets and the
Polaris catalog URL), `enable_external_access = false`, extension autoinstall,
autoload and community extensions off, and `lock_configuration = true`.
Quack's authorization callback is not containment. Enforced by: the pod
image's entrypoint (#1988), and the probe test of #1998.

**D7. The person's identity reaches Polaris on every query.** The gateway runs
`DETACH`, `CREATE OR REPLACE SECRET` with the person's current Dex token, then
`ATTACH` with `ACCESS_DELEGATION_MODE 'vended_credentials'`. Polaris authorizes
the person. The pod never holds the stage key or a workload token. Enforced
by: the gateway's execution layer (#1993).

**D8. The gateway is the only holder of Kubernetes rights.** Each stage has its own
gateway, one replica in `olf-<stage>-query`, and its ServiceAccount there is bound to a Role
that covers `sandboxclaims` only: no Secrets, no rights on
pods, no exec. The Platform API gets no new Kubernetes rights. The gateway
accepts calls only from the Platform API and runs one statement at a time per
person, which it stops 15 minutes after it started. It has no listing routes: the Platform API lists a stage's schemas and
tables from Polaris's REST API with the person's own token (F60). Enforced by:
the gateway's Role and NetworkPolicy (#1995), and `release/network-flows.yaml`.

## Consequences

- The engine is experimental: its profile value, pods and gateway may change
  without notice until this ADR is `Binding`.
- A stage without STS cannot select DuckDB (#1630 tracks lifting it).
- A person's first query after the pod expired waits for it to start. The
  Portal starting the pod as they begin to write SQL hides part of it.
- The Quack token is a literal in the claim, so a cluster administrator can
  read every person's token. Their rights already include the pods.
- One statement at a time per person: a second statement waits in the
  gateway's queue.
- The memory settings and TLS on the sidecar rest on open tests (#888).

## Boundaries

| Not decided here | Where |
| --- | --- |
| Which engines exist and how Trino stays the default | ADR 0001 D6 |
| The Platform API's query routes | #889 |
| How Polaris grants and vends credentials | ADR 0003, ADR 0019 |
| Gold compute engines, which are a different DuckDB use | ADR 0025 |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| A shared DuckDB per stage | One process would hold one person's settings, secret and cursors for all (decided 2026-12-12, #888) |
| DuckDB without STS | It would need the stage's key in the pod, which every person's SQL could reach (decided 2026-12-06, #888) |
| A pre-warmed pool of pods | Pods would run while no one queries, which is what Trino already costs (#1977) |
| Start at Dex sign-in | Most sign-ins are not for querying, the stage is not known yet, and `olf query` skips it |
| Quack `ATTACH` | It binds every remote table on the client and fails on the lazily listed Iceberg tables (#1977) |
| Quack's authorization callback as containment | The default allows every query, and a regex is not a sandbox |
| Trino scaled to zero | It still starts too slowly for a person waiting on a query (#1977) |
| DataFusion, Presto, Dremio | Compared in #1977; DuckDB fits one pod per person best |

## History

- 2026-12-21 (#1986): D1 to D8 added.
- 2026-12-22 (#1992): D5: the cluster CA and a wildcard certificate per
  namespace replace a query CA per stage.
- 2026-12-22 (#1995): D8: one gateway in each stage's query namespace, reached
  with a key minted in the cluster.
- 2026-12-22 (#1996): D8: schemas and tables are listed from Polaris's REST API.
- 2026-12-23 (#1998): D5: names who besides the gateway and the controller can
  read a pod's Quack token, and why that is accepted.
- 2026-12-24 (#888): D5: the agent-sandbox controller's rights are limited to the
  query namespaces.
- 2026-12-26 (#888): D3: the Portal starts the pod when the person begins to
  write SQL, not when the query page opens.
- 2026-12-27 (#888): D8: a statement is stopped 15 minutes after it started.
