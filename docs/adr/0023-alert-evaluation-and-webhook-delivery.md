# ADR 0023: Alert evaluation, alert policy, incident state and webhook delivery

| | |
| --- | --- |
| Status | Binding |
| Built | local ✔ (evaluator #1168 to #1173, alert policy #1203 and slices AP-a to AP-d; `alerts.supported = true`) · on-prem, Scaleway, OVHcloud: wired (`alerts.supported = true`) · AWS ✘ · Azure ✘ (`alerts.supported = false`) |

## Context

[#23](https://github.com/OpenLakeForge/openlakeforge/issues/23) asks for a
notification when a run fails, a scheduled run never starts, output goes stale
or a quality check warns, without Prometheus, Loki, Grafana or a SaaS, and on
Slim. A missed run produces no event, so something outside Dagster has to look
for it, with the [health signals](../reference/health-signals.md) the platform
already has. One revision serves every stage
([ADR 0012](0012-project-revisions-and-promotion.md)): the product team
declares in it what alerts, and the ops team declares in the profile who is
told, with which credential.

## Decision

**D1. One evaluator, a CronJob in `olf-system`, runs every 5 minutes on the
platform API image; it exists only when the profile declares a receiver.**
It runs `python -m openlakeforge_platform_api.alerting` with schedule
`*/5 * * * *` and `concurrencyPolicy: Forbid`, and imports the same health
rules and Dagster client as the API. One evaluator reads every enabled stage
and writes one state. It is not a Dagster sensor, and nothing in alerting
depends on Prometheus. With no receiver no CronJob, key or flow is rendered;
the Portal and CLI warnings come from the live health routes. Enforced by:
`infra/terraform/modules/observability/alerts/main.tf`.

**D2. A product condition alerts only where the project's alert policy (D8)
declares it for that product and stage; everything else is silent.** A project
without `alerts.yml` gets no product alerts. The product conditions and their
default severity are `run_failed` and `missed_run` (`critical`), `stale_output`
(declared as `freshness`, `critical` without thresholds), `quality` (`warning`,
`critical` for a blocking `error`), `schedule_mismatch` (`warning`) and
`sla_breach` (declared as `sla`, `critical`: the product breaches the `sla` of
its descriptor). Each is one incident per scope that notifies on open and on
resolve (D3). `quality` reads the run's quality manifest through the same reader
as the health routes; a run with no manifest opens nothing. `stale_output` is
suppressed while `missed_run` or `run_failed` is open for the same job. Never an alert: a canceled run, a single `unknown` signal (it neither
opens nor resolves; the SLA exception is below), a `disabled` or absent
schedule for `missed_run` and
cadence-derived `stale_output`, resource or rejection-rate thresholds, and
product `service` signals. What
opens and resolves each condition, the platform ones of D10 and D11 included:
[incidents and state](../guides/operations/alerts.md#when-each-condition-opens-and-resolves).
Enforced by: `packages/core/openlakeforge_core/alerts.py`,
`packages/core/openlakeforge_core/health.py`.

An SLA that reads `unknown` with cause `evidence_unavailable` or
`no_quality_evidence` for 12 consecutive evaluations opens the product's
`sla_breach` at `warning`. It shares the breach's incident, so a later breach
escalates it and a compliant reading resolves it.

**D3. An incident notifies once when it opens, once when it resolves and once
when its severity rises; its state lives in the ops bucket under `alerts/`,
written by the evaluator alone.** An incident's identity never includes the run
id or the policy. A rise is compared with the highest severity already
notified; a fall, or a rise back after a fall, sends nothing and is recorded as
`severity_changed`. There are no reminders and no acknowledgement; if one is ever
built it is separate objects under `alerts/ack/` that the evaluator only reads.
Events go to an outbox in the state, which is written before delivery, so
delivery is at-least-once. If the bucket cannot be read or written, nothing is
delivered; an unparsable state is kept aside under `corrupt/`. Conditional writes are
not relied on; `Forbid` is what keeps one writer. The platform API reads the
state with a read-only key and never writes it; its answer never holds a
webhook URL or header. `--now`, `--state-prefix` and `--policy-file` are for
tests only; the CronJob never passes them. History is kept 30 days, by the rule of
[ADR 0022](0022-pod-log-collection-and-archive-format.md) D6 on that prefix,
independent of the log archive's retention; `alerts/state/` never expires; the
evaluator deletes nothing itself. Fingerprint, ids, severity changes, state
loss, layout and write order:
[incidents and state](../guides/operations/alerts.md#incidents-and-state).
Enforced by: `packages/core/openlakeforge_core/alerts.py`,
`packages/core/openlakeforge_core/alerts_state.py`,
`packages/platform-api/openlakeforge_platform_api/alerting/store.py`.

**D4. Receivers are declared in the profile, and there are two adapters: an
HTTPS webhook whose Secret-held URL is the credential, and GitHub
Discussions, which posts as the GitHub App.** `openlakeforge.yaml` names
each receiver and its `type`; a webhook's `secret_ref` names a Secret in
`olf-system` that the ops team binds. `olf` writes it only on `olf infra alerts
bind`. Credentials never enter the repository, and only the reference may reach
Terraform state. The deploy fails, naming the receiver, when the Secret or its
key is missing, through an `olf` precondition that does not read the value, not
a Terraform data source. The policy names receivers only through its `routes`;
activating a revision fails when a route names an undeclared receiver, checked
only when the profile declares at least one. A receiver's `stages` is a ceiling
on what is routed to it
([receiver fields](../guides/operations/alerts.md#configure-a-receiver)).

The webhook is HTTPS only, follows no redirect, and has no separate token or
HMAC signing. Every attempt of a notification carries the same
`Idempotency-Key: <incident id>:<event>`. Connection errors, 408, 429 and 5xx
are retried; any other 4xx is a rejection, never resent. The URL is never
logged, stored in state or history, or sent in a payload. The body is built from a closed field list, and never carries log
lines, run tags, error text, row contents, storage URLs or credentials
([delivery](../guides/operations/alerts.md#delivery),
[a notification](../guides/operations/alerts.md#a-notification)). A later
adapter implements the same notifier interface as a new receiver `type`;
settings without a `type` read as `webhook`.

A `github-discussions` receiver holds no credential of its own: it uses the
`app-id` and `private-key` of the Secret
`spec.identity.github.oauth_app_secret_ref` names, with an installation token
for its one repository with `discussions: write`. It finds a discussion by a
hidden marker trusted only in posts the App authored, so the evaluator keeps no
discussion state. The evaluator pod therefore holds the App's private key,
passed as `secretKeyRef` environment variables, never a value in the settings.

Enforced by: `packages/lakehouse-services/openlakeforge_services/notify.py`,
`packages/platform-api/openlakeforge_platform_api/alerting/github_discussions.py`,
`packages/platform-api/openlakeforge_platform_api/alerting/settings.py`,
`require_alert_receiver_secrets` in
`tools/olf/olf/infra/deployment/local/platform.py`, the route check in
`tools/olf/olf/infra/deployment/activation.py`.

**D5. A notification links the incident in the Portal, the run in the stage's
Dagster and the runbook section of its condition.** `links.portal` is
`<scheme>://<base_domain>/monitoring?stage=<stage>&incident=<id>` and
`links.run` is `<scheme>://dagster-<stage>.<base_domain>/runs/<run_id>`, with
the scheme from the access contract (`http` only for `spec.access.tls: none`);
both are omitted without `spec.access`. They go through the perimeter
([ADR 0013](0013-service-access-and-ingress.md),
[ADR 0014](0014-identity-and-authorization.md)); the evaluator never mints a
token for them. `links.runbook` is `<runbook page>#<condition>`: the alerts
guide's per-condition sections, headed by each `AlertKind` value, are the
runbook. The local root defaults the page to that guide on GitHub at `main`,
overridable with `runbook_base_url` (https, no fragment), and the platform API's
incident answer carries the same link.
Enforced by: `test_every_condition_has_a_runbook_section_its_link_anchors_at`
and `test_the_default_runbook_link_names_a_ref_at_which_the_runbook_exists` in
`tools/olf/tests/common/test_alerts.py`.

**D6. An evaluator inside the cluster cannot report that the cluster is gone,
and this record does not work around it.** A full-cluster outage, a node pool
that cannot schedule `olf-system`, a stopped CronJob controller or an
unreachable object store produce no alert; the last leaves failed Jobs.
`state.json` carries `evaluated_at` so an outside monitor can tell a stopped
evaluator from a quiet one. An external heartbeat is not built.
Enforced by: nothing; it is a stated limit.

**D7. The evaluator reaches only Dagster, the object store, its receivers and
the platform API, each through a row of the flow file.** Its flows are F38
(each stage's Dagster, read-only GraphQL), F39 (SeaweedFS S3 with its own key),
F40 (receivers on 443, any address, since NetworkPolicy has no FQDN selector),
F41 (the e2e's stub receiver) and F44 (the platform API's services route). Its
ServiceAccount has no Kubernetes API access and its default token is not
mounted; its one identity is a projected ServiceAccount token for the platform
API (D11). Enforced by: `release/network-flows.yaml`
([ADR 0017](0017-local-network-policy-and-rbac.md)).

**D8. The alert policy is `lakehouse_code/alerts.yml`, an `AlertPolicy`
descriptor frozen in the project revision.** It is YAML with a closed JSON
Schema and a typed model in `openlakeforge_core`, run by `olf check contracts`
([ADR 0005](0005-descriptor-model.md)), so the evaluator never imports project
code. It is optional and ships in the revision's `descriptors` component.
Platform conditions are not `when` keys. Shape and matching:
[alert policy reference](../reference/alert-policy.md).
Enforced by: `docs/schema/alert-policy.schema.json`,
`packages/core/openlakeforge_core/alert_policy.py`.

**D9. For each scope, stage and condition the most specific matching rule wins,
and only its `notify` applies.** A rule that names a product beats one that
names a domain with `product: "*"`, which beats the global `"*"`/`"*"`. The
choice is per condition, and `false` wins like any value, which is how a product
opts out. `notify` is the winner's, not the union. Two rules at the same
specificity that set the same condition for an overlapping stage are a
validation error, never resolved by file order.
Enforced by: `resolve_policy` in `packages/core/openlakeforge_core/alert_policy.py`.

**D10. The evaluator reads each stage's policy from that stage's active
revision and keeps the last good one.** It checks `alerts.yml` and
`governance.yml` against the revision sidecar's digests. A stage with no
activation, or a revision without `alerts.yml`, raises nothing. A policy that
cannot be used raises `policy_unreadable`; with no last good policy the stage's
open product incidents are held, not resolved. One stage's error never silences
another. The read grant has no `Write` or `List` and reaches every frozen project
revision, which is accepted. Read path, grant and failure cases:
[alert policy reference](../reference/alert-policy.md#how-the-evaluator-reads-the-policy).
Enforced by: `packages/platform-api/openlakeforge_platform_api/alerting/policy.py`,
`infra/terraform/modules/storage/seaweedfs/credentials.tf`.

**D11. Platform conditions go to the profile's platform receivers, and
platform service signals are read from the platform API.** The receivers are
[`spec.observability.alerts.platform_receivers`](../guides/operations/alerts.md#platform-receivers)
(omitted means every receiver; a present list is non-empty), each receiver's
`stages` still applies, and platform conditions follow D3's rules.
`service_degraded` is one incident
per stage and component: `dagster.workloads` and `trino.workloads` at the
signal's state, and `object-store.list`, `log-archive.spool-age`,
`log-archive.spool-size` and `log-archive.newest-object` at `critical` only; any
other component is ignored. An `unknown` or `disabled` signal neither opens
nor resolves; the incident resolves when the component reads `healthy`. The
evaluator runs no probe: it reads
`GET /api/v1/stages/{stage}/health/services`, which makes no Dagster read, as a
service principal the API checks with a TokenReview
([ADR 0021](0021-platform-api.md), decision 3). A route that cannot be read
holds open `service_degraded` incidents, and after 3 consecutive such
evaluations `health_unreadable` opens at `critical`. A notification carries fixed text per
component, never the probe's reason.
Enforced by: `packages/core/openlakeforge_core/alerts.py`,
`packages/platform-api/openlakeforge_platform_api/alerting/service_health.py`,
`tools/olf/olf/common/profile.py`.

## Consequences

- One CronJob and one object-store key, only on a profile with receivers.
- The API and the evaluator share an image, so they are released together.
- Detection latency is at least 5 minutes, and a missed run is reported no
  earlier than its due time plus grace.
- A receiver deduplicates on `Idempotency-Key` or tolerates a repeat. A
  rejected notification is not recovered.
- Whoever reads the webhook Secret in `olf-system` can post as the platform.
- A project must ship `alerts.yml` to have product alerts.
- A team's freshness thresholds show only as alerts, not in the Portal or the
  health routes.
- Only a store that answers the evaluator but fails the API's probe can be
  reported as unreachable.
- AWS and Azure keep `alerts.supported = false`.

## Boundaries

| Not decided here | Where |
| --- | --- |
| The health states, signal kinds and how each signal is computed | [Health signals](../reference/health-signals.md), `openlakeforge_core.health` |
| The platform API's routes, roles and service principals | [ADR 0021](0021-platform-api.md) |
| Flow enforcement and the flow file | [ADR 0017](0017-local-network-policy-and-rbac.md), `release/network-flows.yaml` |
| Receiver fields of the profile | [ADR 0011](0011-deployment-profile-and-stages.md), [deployment profile](../reference/deployment-profile.md#specobservability) |
| Revisions, activation and the descriptors component | [ADR 0012](0012-project-revisions-and-promotion.md) |
| Prometheus-sourced alerts | [ADR 0024](0024-metrics-prometheus-reference-and-read-path.md) |

## Alternatives rejected

| Option | Why not |
| --- | --- |
| A Dagster sensor | Shares fate with the scheduler it watches, lives in user code, sees one stage |
| Dagster freshness policies or asset checks as the policy | Open-source Dagster records state but routes it to nobody without Dagster+ or a sensor, and `olf check project-code` refuses sensors |
| Prometheus Alertmanager | Needs Prometheus, which Slim does not run |
| State in PostgreSQL | The API is stateless until a feature needs storage; one writer needs only an object |
| The evaluator probing services itself | A Role per stage, more flows and an archive read, and a second judge of the same service |
| Alert rules in Python inside the code location | The evaluator would import project code |
| Receivers declared in `alerts.yml` | Credentials are the ops team's; the revision would carry deployment intent |
| One policy file per stage | One revision serves every stage |
| The policy in `openlakeforge.yaml` | Product teams would edit the ops team's profile, unreviewed with the code |
| Alert by default, opt out per product | Silent unless declared |

## History

- 2026-11-16 (#1167): New record: D1 to D7.
- 2026-11-17 (#1203): D2: conditions come from the alert policy; D4: rule
  routing with the receiver's `stages` as a ceiling; D8 to D11 added.
- 2026-11-17: D8: the quality option `on` is renamed `level`.
- 2026-11-17: D3: a fall in severity is `severity_changed`. D10: a stage's
  incidents are held while no policy was read cleanly. D11:
  `platform_receivers`, when present, is not empty.
- 2026-11-17: D11 adds platform service conditions. D10: the pointer grant is
  `ACTIVE.json*`.
- 2026-11-18 (#1280): D8: `olf alert explain` takes `--job`.
- 2026-11-18 (#1258): D3: incidents are readable through the platform API.
- 2026-11-20 (#794): D5: a runbook link per condition.
- 2026-11-21 (#1344): D5: the default runbook is the guide at `main`.
- 2026-11-23: D3: the 30-day history retention is applied.
- 2026-11-25 (#1430): D4: the GitHub Discussions adapter.
- 2026-11-26: D3 names each receiver's latest result; D4 shares a discussion
  between incidents of one run; D5 adds `links.portal`.
- 2026-12-27 (#921): D2 lists `sla_breach`, which the evaluator already raised.
- 2026-12-27 (#2157): D3: on Scaleway a bucket lifecycle rule expires the alert
  history.
- 2026-12-28 (#2158): D3: OVHcloud's bucket Job sets the same rule.
- 2026-12-30 (#1503): D2: an SLA that stays unjudgeable opens `sla_breach` at
  `warning`.
