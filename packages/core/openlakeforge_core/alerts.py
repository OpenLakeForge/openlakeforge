"""Provider-neutral alert incidents: turn health signals into at most one notification per transition.

Consumers pass in the signals they classified and the state they persisted last time; nothing here performs
I/O, so the same previous state, signals and `now` always give the same new state, notifications and events.

Product rules (maintainer decisions for v0.7): incidents notify once when they open and once when they
resolve; there is no acknowledgement and there are no reminders; a warning that escalates to critical
notifies once more; a resolve caused by a stopped schedule is silent. The state holds open incidents only:
a resolved one lives on in the history events and the outbox.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, NamedTuple

from .alert_policy import ConditionOptions, Freshness, ResolvedPolicy
from .health import NOT_YET_DUE, HealthState, Scope, Signal, SignalKind
from .sla_compliance import SlaCause

PAYLOAD_SCHEMA = "openlakeforge.alert.v1"
FINGERPRINT_VERSION = "1"
# Unknown evaluations in a row before an unreadable Dagster becomes an incident of its own.
UNREADABLE_THRESHOLD = 3
# Unjudgeable SLA evaluations in a row before the product's `sla_breach` opens at `warning`: one hour of 5 minute
# evaluations, because a run in progress can leave the quality score missing until it ends.
SLA_UNJUDGED_THRESHOLD = 12
# The components that mean "Dagster could not be read" (`dagster.workloads` is pod readiness, not readability).
# `dagster.pipelines` is reported only when its read fails, so it can raise `stage_unreadable` but never clear
# it: clearing takes a non-UNKNOWN `dagster.read-api` and no UNKNOWN `dagster.pipelines`.
DAGSTER_READ_API = "dagster.read-api"
DAGSTER_PIPELINES = "dagster.pipelines"
UNREADABLE_COMPONENTS = frozenset({DAGSTER_READ_API, DAGSTER_PIPELINES})
# The SERVICE component the evaluator reports for a stage's alert policy: WARNING while it cannot be used, HEALTHY once
# it reads cleanly.
ALERT_POLICY = "alert-policy"
# The platform API's stage health route, read by the evaluator (ADR 0023, decision 11). One SERVICE signal per stage:
# HEALTHY when the route answered, UNKNOWN when it could not be read.
PLATFORM_HEALTH = "platform-api.health"
# The service components that open a `service_degraded` incident, with whether a `warning` state counts. The three
# log archive signals and the object store alert at `critical` only; a component absent here never alerts, whatever
# its state, so a new probe is silent until this record names it.
SERVICE_COMPONENTS = {
    "dagster.workloads": True,
    "trino.workloads": True,
    "object-store.list": False,
    "log-archive.spool-age": False,
    "log-archive.spool-size": False,
    "log-archive.newest-object": False,
}
# The text a `service_degraded` notification carries, since the component is not a payload field (ADR 0023,
# decision 4). The probe's own reason can embed counts and is never sent.
_SERVICE_REASONS = {
    "dagster.workloads": "Dagster workloads are degraded",
    "trino.workloads": "Trino workloads are degraded",
    "object-store.list": "the object store cannot be listed",
    "log-archive.spool-age": "the log archive's spool is not draining",
    "log-archive.spool-size": "the log archive's spool is too large",
    "log-archive.newest-object": "the log archive receives no new objects",
}
# Bounds the state document: a pipeline failing every five minutes must not grow its incident forever.
MAX_RUN_IDS = 20


class AlertKind(StrEnum):
    RUN_FAILED = "run_failed"
    MISSED_RUN = "missed_run"
    SCHEDULE_MISMATCH = "schedule_mismatch"
    SLA_BREACH = "sla_breach"
    STALE_OUTPUT = "stale_output"
    QUALITY = "quality"
    STAGE_UNREADABLE = "stage_unreadable"
    POLICY_UNREADABLE = "policy_unreadable"
    SERVICE_DEGRADED = "service_degraded"
    HEALTH_UNREADABLE = "health_unreadable"


def runbook_link(base_url: str, kind: AlertKind) -> str:
    """The runbook section for `kind`: docs/guides/operations/alerts.md titles each condition's section with its value,
    so the value is the anchor, and a test holds every kind to having one."""
    return f"{base_url}#{kind.value}"


# Conditions about the platform, not a product: no rule in alerts.yml governs them and they go to the profile's platform
# receivers (ADR 0023, decision 11).
PLATFORM_KINDS = frozenset(
    {AlertKind.STAGE_UNREADABLE, AlertKind.POLICY_UNREADABLE, AlertKind.SERVICE_DEGRADED, AlertKind.HEALTH_UNREADABLE}
)
# Unreadable conditions that open only after UNREADABLE_THRESHOLD unknown evaluations in a row, then at `critical`: a
# restarting API or Dagster is not an incident.
_COUNTED = frozenset({AlertKind.STAGE_UNREADABLE, AlertKind.HEALTH_UNREADABLE})


class AlertSeverity(StrEnum):
    WARNING = "warning"
    CRITICAL = "critical"


class IncidentState(StrEnum):
    FIRING = "firing"
    RESOLVED = "resolved"


class AlertEvent(StrEnum):
    OPENED = "opened"
    ESCALATED = "escalated"
    RESOLVED = "resolved"
    # History only: no receiver is told, so a `Notification` never carries either.
    RESOLVED_SILENTLY = "resolved_silently"
    # An open incident's severity moved without a notification: a fall (critical to warning), or a rise back to a
    # severity already notified. ADR 0023, decision 3.
    SEVERITY_CHANGED = "severity_changed"


HISTORY_ONLY_EVENTS = frozenset({AlertEvent.RESOLVED_SILENTLY, AlertEvent.SEVERITY_CHANGED})


class DeliveryOutcome(StrEnum):
    """How a notification left the outbox. A queued one has no outcome yet: it is pending."""

    DELIVERED = "delivered"
    # It expired, or a receiver refused it for good (a 4xx that a retry will not change).
    UNDELIVERABLE = "undeliverable"
    # No receiver was routed to it, or none still is (it was being retried to receivers since removed from the routes),
    # so nobody was told.
    UNROUTED = "unrouted"


# The `when` key of `alerts.yml` that turns each product condition on. The platform conditions
# (`stage_unreadable`) are absent: no rule governs them (ADR 0023, decision 11).
POLICY_CONDITION = {
    AlertKind.RUN_FAILED: "run_failed",
    AlertKind.MISSED_RUN: "missed_run",
    AlertKind.STALE_OUTPUT: "freshness",
    AlertKind.QUALITY: "quality",
    AlertKind.SCHEDULE_MISMATCH: "schedule_mismatch",
    AlertKind.SLA_BREACH: "sla",
}

_SEVERITY_RANK = {AlertSeverity.WARNING: 0, AlertSeverity.CRITICAL: 1}

# The only free text a notification may carry. Signal reasons from `health.py` for workloads embed counts
# and a run's own text could carry anything, so a reason outside this set is replaced by the kind's default.
_REASONS = frozenset(
    {
        "latest run failed",
        "an expected run did not start",
        "quality checks warned",
        "a blocking quality check failed",
        "a non-blocking quality check failed",
        "data is stale",
        "the sla was breached",
        "schedule does not match its descriptor",
        "stage could not be read",
        "alert policy could not be used",
        "stage health could not be read",
        "recovered",
    }
)
_DEFAULT_REASON = {
    AlertKind.RUN_FAILED: "latest run failed",
    AlertKind.MISSED_RUN: "an expected run did not start",
    AlertKind.SCHEDULE_MISMATCH: "schedule does not match its descriptor",
    AlertKind.STALE_OUTPUT: "data is stale",
    AlertKind.SLA_BREACH: "the sla was breached",
    AlertKind.QUALITY: "a blocking quality check failed",
    AlertKind.STAGE_UNREADABLE: "stage could not be read",
    AlertKind.POLICY_UNREADABLE: "alert policy could not be used",
    AlertKind.SERVICE_DEGRADED: "a platform service is degraded",
    AlertKind.HEALTH_UNREADABLE: "stage health could not be read",
}
_RECOVERED = "recovered"
_WITHIN_GRACE = "the expected run is within its grace period"
# `health.py` calls a retry in progress, and a due run still inside its grace period, healthy. Neither is
# evidence that the cause is gone, so these kinds resolve on their own reason only; anything else holds.
_RECOVERY_REASONS = {
    AlertKind.RUN_FAILED: frozenset({"latest run succeeded"}),
    AlertKind.MISSED_RUN: frozenset({"the expected run started"}),
}
# A stopped schedule is the only "disabled" that closes an incident without telling anyone.
# A stopped schedule suspends an SLA deadline (`not_applicable`), so it closes an `sla_breach` the same way.
_SILENT_ON_DISABLED = frozenset({AlertKind.MISSED_RUN, AlertKind.SCHEDULE_MISMATCH, AlertKind.SLA_BREACH})
# The causes of a breach (`SlaCause`), the only text an `sla_breach` carries beyond its default reason; `upstream:`
# names a product of the descriptor.
_SLA_BREACH_CAUSES = frozenset(
    {
        SlaCause.MAX_AGE_EXCEEDED,
        SlaCause.RUN_MISSED,
        SlaCause.READY_BY_MISSED,
        SlaCause.QUALITY_BELOW_MINIMUM,
    }
)
_UPSTREAM_CAUSE = re.compile(r"upstream:[A-Za-z0-9_.-]{1,128}")
# The unknown causes that point to a fault. The others are normal on a new stage, or the upstream product's to report.
_SLA_FAULT_CAUSES = frozenset({SlaCause.EVIDENCE_UNAVAILABLE, SlaCause.NO_QUALITY_EVIDENCE})
_SLA_UNJUDGED = "the sla cannot be judged"
# These already say why the output is stale, so a second notification would be the duplicate the alert design forbids.
_STALE_CAUSES = frozenset({AlertKind.RUN_FAILED, AlertKind.MISSED_RUN})


class TargetStatus(StrEnum):
    """Where one receiver stands with one notification."""

    DELIVERED = "delivered"
    REJECTED = "rejected"
    # Tried, not settled yet: the next evaluation tries again.
    RETRYING = "retrying"
    # The notification expired before this receiver accepted it.
    EXPIRED = "expired"


@dataclass(frozen=True)
class DeliveryTarget:
    """One receiver's part in a notification's delivery: its profile name, never its webhook URL or headers.

    `url` is where the notification landed when the receiver says so (a GitHub discussion); a webhook has none.
    """

    receiver: str
    status: TargetStatus
    attempts: int
    url: str | None = None


@dataclass(frozen=True)
class Delivery:
    """The outcome of an incident's latest notification to leave the outbox (ADR 0023, decision 3).

    Kept on the open incident because the outbox forgets a notification once it settles: without this, a delivered one
    and an expired one would read the same. Receivers by profile name only, never a webhook URL or header.
    """

    event: AlertEvent
    outcome: DeliveryOutcome
    # Receivers it was sent to, those that accepted it, and the attempts made over all of them.
    receivers: int
    delivered: int
    attempts: int
    # Per receiver; empty in a state written before they were kept.
    targets: tuple[DeliveryTarget, ...] = ()


@dataclass(frozen=True)
class Incident:
    id: str
    fingerprint: str
    kind: AlertKind
    severity: AlertSeverity
    # The highest severity a receiver was told about; escalation compares against it, not against `severity`,
    # so a warning/critical flap cannot notify twice.
    notified_severity: AlertSeverity
    scope: Scope
    opened_at: datetime
    last_seen_at: datetime
    reason: str
    state: IncidentState = IncidentState.FIRING
    component: str | None = None
    run_ids: tuple[str, ...] = ()
    resolved_at: datetime | None = None
    delivery: Delivery | None = None


@dataclass(frozen=True)
class Notification:
    """A change worth telling someone about. Every payload field is on the ADR 0023 allowlist."""

    id: str
    event: AlertEvent
    incident_id: str
    severity: AlertSeverity
    kind: AlertKind
    scope: Scope
    reason: str
    event_at: datetime
    opened_at: datetime
    run_id: str | None = None
    links: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.event in HISTORY_ONLY_EVENTS:
            raise ValueError(f"{self.event.value} is recorded in history, never notified")

    def payload(self) -> dict[str, Any]:
        """The webhook body. Built field by field, absent fields omitted: nothing unlisted can reach a receiver."""
        body: dict[str, Any] = {
            "schema": PAYLOAD_SCHEMA,
            "event": self.event.value,
            "incident_id": self.incident_id,
            "condition": self.kind.value,
            "severity": self.severity.value,
            "stage": self.scope.stage,
            "domain": self.scope.domain,
            "product": self.scope.product,
            "table": self.scope.table,
            "run_id": self.run_id,
            "opened_at": self.opened_at.isoformat(),
            "event_at": self.event_at.isoformat(),
            "summary": self.reason,
            "links": dict(self.links),
        }
        return {key: value for key, value in body.items() if value is not None and value != {}}


@dataclass(frozen=True)
class HistoryEvent:
    """One transition for the caller to record, whether or not it produced a notification."""

    event: AlertEvent
    incident: Incident
    event_at: datetime
    run_id: str | None = None


@dataclass(frozen=True)
class OutboxEntry:
    notification: Notification
    # Delivery attempts made per receiver name; the sender owns the retry policy.
    attempts: Mapping[str, int] = field(default_factory=dict)
    # Receivers that have settled it; the entry is dropped once every routed receiver is here.
    delivered: frozenset[str] = frozenset()
    # Those of `delivered` that refused it for good rather than accepting it.
    rejected: frozenset[str] = frozenset()
    # Where it landed, per receiver that said so (a GitHub discussion's URL).
    urls: Mapping[str, str] = field(default_factory=dict)
    # Evaluations this entry has waited through, so an undeliverable one can expire.
    runs: int = 0


@dataclass(frozen=True)
class AlertState:
    """Open incidents plus what is still owed to receivers."""

    incidents: tuple[Incident, ...] = ()
    outbox: tuple[OutboxEntry, ...] = ()
    # Consecutive unknown evaluations per counter (`_unknown_key`), capped at its threshold.
    unknown_counts: Mapping[str, int] = field(default_factory=dict)
    # Incidents opened so far per fingerprint. Never pruned: an id must not repeat, and it is one int each.
    sequences: Mapping[str, int] = field(default_factory=dict)

    def firing(self) -> tuple[Incident, ...]:
        return tuple(incident for incident in self.incidents if incident.state is IncidentState.FIRING)


class Evaluation(NamedTuple):
    state: AlertState
    # To deliver: opened, escalated and resolved.
    notifications: list[Notification]
    # To record: every transition, including `resolved_silently` and `severity_changed`.
    events: list[HistoryEvent]


def fingerprint(scope: Scope, kind: AlertKind, component: str | None = None) -> str:
    """Identity of an incident. The run id is deliberately absent: repeated failures are one incident."""
    parts = (FINGERPRINT_VERSION, scope.stage, kind.value, scope.domain, scope.product, scope.table, component)
    material = "\x1f".join("\x00" if part is None else part for part in parts)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def evaluate(
    previous: AlertState,
    signals: Iterable[Signal],
    now: datetime,
    *,
    policy: Mapping[str, ResolvedPolicy],
    links: Callable[[Incident], Mapping[str, str]] | None = None,
    unreadable_threshold: int = UNREADABLE_THRESHOLD,
    active_stages: Collection[str] | None = None,
    active_scopes: Collection[Scope] | None = None,
) -> Evaluation:
    """Advance the incidents by one evaluation. A fingerprint with no signal this time is left as it was.

    `active_stages` and `active_scopes` (stage, domain and product; `table` is ignored) name what still exists.
    An open incident outside them resolves silently and their signals are ignored, so a deleted product or a
    disabled stage cannot stay firing forever. Stage-wide incidents are checked against the stages only.

    `policy` is each stage's resolved alert policy (ADR 0023, decisions 2, 8 and 9). A product condition alerts only
    where a rule enables it for the signal's job, and takes its severity and thresholds from that rule's options. An
    open incident whose condition is no longer enabled resolves silently. A stage absent from `policy` has no policy
    that could be read: nothing new opens there and its open product incidents are held, as for an unreadable stage.

    An SLA that stays unjudgeable for SLA_UNJUDGED_THRESHOLD evaluations opens the product's `sla_breach` at `warning`;
    one already open is held, and a later breach or recovery moves it like any other.
    """
    if now.tzinfo is None:
        raise ValueError("alert timestamps must be timezone-aware")
    now = now.astimezone(UTC)
    observed = {
        key: item
        for key, item in _classify(signals, policy).items()
        if _is_active(item.scope, active_stages, active_scopes)
    }
    incidents = {incident.fingerprint: incident for incident in previous.incidents}
    sequences = dict(previous.sequences)
    notifications: list[Notification] = []
    events: list[HistoryEvent] = []

    def record(
        event: AlertEvent, incident: Incident, run_id: str | None = None, *, notify: bool = True, reason: str = ""
    ) -> None:
        events.append(HistoryEvent(event, incident, now, run_id))
        if notify:
            notifications.append(_notify(event, incident, now, run_id, links, reason or incident.reason))

    for key, incident in list(incidents.items()):
        if not _is_active(incident.scope, active_stages, active_scopes) or _undeclared(incident, policy):
            del incidents[key]
            record(AlertEvent.RESOLVED_SILENTLY, _close(incident, now), notify=False)

    # A counter whose unknown was not sent this evaluation drops out, so the count is of consecutive
    # evaluations: any other signal, or no signal at all, restarts it. The caller sends one for each stage.
    unknown_counts = {
        _unknown_key(item): min(
            previous.unknown_counts.get(_unknown_key(item), 0) + 1,
            SLA_UNJUDGED_THRESHOLD if item.unjudged else unreadable_threshold,
        )
        for item in observed.values()
        if item.unjudged or (item.kind in _COUNTED and item.health is HealthState.UNKNOWN)
    }

    # Causes first, so a stale output can see whether one of them is open.
    for key, item in sorted(observed.items(), key=lambda pair: pair[1].kind is AlertKind.STALE_OUTPUT):
        current = incidents.get(key)
        if current and item.grace_due and item.grace_due <= current.opened_at:
            # The incident opened for this very occurrence, which now reads as inside its grace: a rule raised the
            # grace. A later occurrence came due after the incident opened, and does not clear an older miss.
            item = replace(item, health=HealthState.HEALTHY)
        if item.kind in _COUNTED and unknown_counts.get(_unknown_key(item), 0) >= unreadable_threshold:
            item = replace(item, health=HealthState.CRITICAL, reason=_DEFAULT_REASON[item.kind])
        elif item.unjudged and current is None and unknown_counts[_unknown_key(item)] >= SLA_UNJUDGED_THRESHOLD:
            item = replace(item, health=HealthState.WARNING, severity=AlertSeverity.WARNING)
        if item.health in (HealthState.WARNING, HealthState.CRITICAL) and item.severity is not None:
            if current is None:
                if item.kind is AlertKind.STALE_OUTPUT and _has_cause(incidents.values(), item.scope):
                    continue
                sequences[key] = sequences.get(key, 0) + 1
                current = _open(item, f"{key}-{int(now.timestamp())}-{sequences[key]}", now)
                incidents[key] = current
                record(AlertEvent.OPENED, current, item.run_id)
                continue
            updated = replace(
                current, last_seen_at=now, run_ids=_remember(current.run_ids, item.run_id), severity=item.severity
            )
            if current.reason.startswith(_SLA_UNJUDGED):
                # A breach observed since: a rule of `warning` severity escalates nothing, so the reason moves here.
                updated = replace(updated, reason=item.reason)
            if _SEVERITY_RANK[item.severity] > _SEVERITY_RANK[current.notified_severity]:
                updated = replace(updated, notified_severity=item.severity, reason=item.reason)
                record(AlertEvent.ESCALATED, updated, item.run_id)
            elif item.severity is not current.severity:
                record(AlertEvent.SEVERITY_CHANGED, updated, item.run_id, notify=False)
            incidents[key] = updated
        elif current is not None and item.health is HealthState.HEALTHY:
            resolved = _close(current, now, item.run_id)
            del incidents[key]
            record(AlertEvent.RESOLVED, resolved, item.run_id, reason=_RECOVERED)
        elif current is not None and item.health is HealthState.DISABLED and item.kind in _SILENT_ON_DISABLED:
            del incidents[key]
            record(AlertEvent.RESOLVED_SILENTLY, _close(current, now), notify=False)

    state = AlertState(
        incidents=tuple(sorted(incidents.values(), key=lambda incident: (incident.opened_at, incident.id))),
        outbox=(
            *(replace(entry, runs=entry.runs + 1) for entry in previous.outbox),
            *(OutboxEntry(notification) for notification in notifications),
        ),
        unknown_counts=dict(sorted(unknown_counts.items())),
        sequences=dict(sorted(sequences.items())),
    )
    return Evaluation(state, notifications, events)


@dataclass(frozen=True)
class _Observed:
    kind: AlertKind
    scope: Scope
    component: str | None
    health: HealthState
    severity: AlertSeverity | None
    reason: str
    run_id: str | None
    fingerprint: str
    # Set for a missed-run observation that is only inside its grace period: when its occurrence came due.
    grace_due: datetime | None = None
    # An SLA that reads unknown for a cause that points to a fault.
    unjudged: bool = False


# Firing outranks unknown, which outranks healthy, which outranks disabled: when several signals share a
# fingerprint, an unknown must not resolve an incident that another signal still reports as firing.
_PRECEDENCE = {
    HealthState.DISABLED: 0,
    HealthState.HEALTHY: 1,
    HealthState.UNKNOWN: 2,
    HealthState.WARNING: 3,
    HealthState.CRITICAL: 3,
}


def _classify(signals: Iterable[Signal], policy: Mapping[str, ResolvedPolicy]) -> dict[str, _Observed]:
    observed: dict[str, _Observed] = {}
    for signal in signals:
        for item in _observe(signal, policy):
            existing = observed.get(item.fingerprint)
            winner = item if existing is None or _rank(item) > _rank(existing) else existing
            run_id = winner.run_id or item.run_id or (existing.run_id if existing else None)
            observed[item.fingerprint] = replace(winner, run_id=run_id)
    return observed


def _rank(item: _Observed) -> tuple[int, int]:
    if item.kind in _COUNTED and item.health is HealthState.UNKNOWN:
        # Either read being unknown keeps the stage unreadable, even beside a degraded answer from the other.
        return 4, 0
    return _PRECEDENCE[item.health], 1 if item.severity is AlertSeverity.CRITICAL else 0


def _declared(policy: Mapping[str, ResolvedPolicy], scope: Scope, kind: AlertKind) -> ConditionOptions | None:
    """The options of the rule that enables `kind` for the scope's job; None when no rule does or the stage has none."""
    resolved = policy.get(scope.stage)
    if resolved is None:
        return None
    conditions = resolved.for_job(scope.product) if scope.product is not None else resolved.unmatched
    found = conditions.get(POLICY_CONDITION[kind])
    return found.options if found else None


def _undeclared(incident: Incident, policy: Mapping[str, ResolvedPolicy]) -> bool:
    """Whether a rule change has switched the incident's condition off. A stage with no policy holds its incidents."""
    return (
        incident.kind in POLICY_CONDITION
        and incident.scope.stage in policy
        and _declared(policy, incident.scope, incident.kind) is None
    )


def _observe(signal: Signal, policy: Mapping[str, ResolvedPolicy]) -> list[_Observed]:
    scope = Scope(stage=signal.stage, domain=signal.domain, product=signal.product, table=signal.table)
    observed: list[_Observed] = []
    for kind in _kinds_of(signal):
        options = _declared(policy, scope, kind) if kind in POLICY_CONDITION else None
        if kind in POLICY_CONDITION and options is None:
            continue
        severity = _severity_of(kind, signal.state, options, signal.component)
        health = signal.state
        if health in (HealthState.WARNING, HealthState.CRITICAL) and severity is None:
            if kind is not AlertKind.STAGE_UNREADABLE:
                # A state this kind does not alert on (a canceled run, a freshness warning) says nothing either way.
                continue
            # A Dagster that answered, even degraded (no code location loaded, a repository-loading error), is
            # readable: for this condition the answer is a recovery observation, which restarts the counter and
            # resolves an open incident. An UNKNOWN pipeline read beside it still wins (see `_rank`).
            health = HealthState.HEALTHY
        elif health is HealthState.HEALTHY and (
            signal.reason not in _RECOVERY_REASONS.get(kind, {signal.reason})
            # A schedule switched back on owes nothing yet, but its output is no fresher than when the incident opened.
            or (kind is AlertKind.STALE_OUTPUT and signal.reason.startswith(NOT_YET_DUE))
        ):
            health = HealthState.UNKNOWN
        if (
            kind is AlertKind.STAGE_UNREADABLE
            and signal.component == DAGSTER_PIPELINES
            and health is not HealthState.UNKNOWN
        ):
            # Only a failed pipeline read means anything; it is never evidence that the stage is readable.
            continue
        component = signal.component if kind is AlertKind.SERVICE_DEGRADED else None
        reason = signal.reason if signal.reason in _REASONS else _DEFAULT_REASON[kind]
        if kind is AlertKind.SLA_BREACH and _is_breach_cause(signal.reason):
            reason = f"{_DEFAULT_REASON[kind]}: {signal.reason}"
        unjudged = (
            kind is AlertKind.SLA_BREACH and health is HealthState.UNKNOWN and signal.reason in _SLA_FAULT_CAUSES
        )
        if unjudged:
            reason = f"{_SLA_UNJUDGED}: {signal.reason}"
        if kind is AlertKind.SERVICE_DEGRADED:
            reason = _SERVICE_REASONS[str(signal.component)]
        observed.append(
            _Observed(
                kind=kind,
                scope=scope,
                component=component,
                health=health,
                severity=severity,
                reason=reason,
                run_id=signal.run,
                fingerprint=fingerprint(scope, kind, component),
                grace_due=signal.due if kind is AlertKind.MISSED_RUN and signal.reason == _WITHIN_GRACE else None,
                unjudged=unjudged,
            )
        )
    return observed


def _is_breach_cause(reason: str) -> bool:
    return reason in _SLA_BREACH_CAUSES or _UPSTREAM_CAUSE.fullmatch(reason) is not None


def _kinds_of(signal: Signal) -> tuple[AlertKind, ...]:
    if signal.kind is SignalKind.EXECUTION:
        return (AlertKind.RUN_FAILED,)
    if signal.kind is SignalKind.EXPECTED_RUN:
        if signal.state is HealthState.WARNING:
            return (AlertKind.SCHEDULE_MISMATCH,)
        if signal.state is HealthState.CRITICAL:
            return (AlertKind.MISSED_RUN,)
        # Healthy, disabled and unknown apply to both incident kinds this signal can have opened.
        return (AlertKind.MISSED_RUN, AlertKind.SCHEDULE_MISMATCH)
    if signal.kind is SignalKind.FRESHNESS:
        return (AlertKind.STALE_OUTPUT,)
    if signal.kind is SignalKind.QUALITY:
        return (AlertKind.QUALITY,)
    if signal.kind is SignalKind.SLA:
        return (AlertKind.SLA_BREACH,)
    if signal.kind is SignalKind.SERVICE and signal.component in UNREADABLE_COMPONENTS:
        return (AlertKind.STAGE_UNREADABLE,)
    if signal.kind is SignalKind.SERVICE and signal.component == ALERT_POLICY:
        return (AlertKind.POLICY_UNREADABLE,)
    if signal.kind is SignalKind.SERVICE and signal.component == PLATFORM_HEALTH:
        return (AlertKind.HEALTH_UNREADABLE,)
    if signal.kind is SignalKind.SERVICE and signal.component in SERVICE_COMPONENTS:
        return (AlertKind.SERVICE_DEGRADED,)
    return ()


def _severity_of(
    kind: AlertKind, state: HealthState, options: ConditionOptions | None, component: str | None = None
) -> AlertSeverity | None:
    if kind is AlertKind.SERVICE_DEGRADED:
        if state is HealthState.CRITICAL:
            return AlertSeverity.CRITICAL
        return (
            AlertSeverity.WARNING if state is HealthState.WARNING and SERVICE_COMPONENTS.get(str(component)) else None
        )
    if kind is AlertKind.POLICY_UNREADABLE:
        return AlertSeverity.WARNING if state is HealthState.WARNING else None
    if kind in _COUNTED:
        # Becomes critical only through the consecutive-unknown counter, never from a single signal.
        return AlertSeverity.CRITICAL if state is HealthState.UNKNOWN else None
    if kind is AlertKind.QUALITY:
        return {HealthState.WARNING: AlertSeverity.WARNING, HealthState.CRITICAL: AlertSeverity.CRITICAL}.get(state)
    if isinstance(options, Freshness) and (options.warn_after is not None or options.critical_after is not None):
        # Age bounds carry their own severity: past warn_after is a warning, past critical_after is critical.
        return {HealthState.WARNING: AlertSeverity.WARNING, HealthState.CRITICAL: AlertSeverity.CRITICAL}.get(state)
    firing = HealthState.WARNING if kind is AlertKind.SCHEDULE_MISMATCH else HealthState.CRITICAL
    severity = getattr(options, "severity", None)
    return AlertSeverity(severity) if state is firing and severity else None


def _unknown_key(item: _Observed) -> str:
    # The stage alone for `stage_unreadable`, as stored since it was built; one counter per condition otherwise, and
    # one per product for an SLA.
    if item.unjudged:
        return f"{item.scope.stage}:{item.kind.value}:{item.scope.product}"
    return item.scope.stage if item.kind is AlertKind.STAGE_UNREADABLE else f"{item.scope.stage}:{item.kind.value}"


def _is_active(scope: Scope, stages: Collection[str] | None, scopes: Collection[Scope] | None) -> bool:
    if stages is not None and scope.stage not in stages:
        return False
    if scopes is not None and scope.product is not None:
        return _scope_key(scope) in {_scope_key(candidate) for candidate in scopes}
    return True


def _scope_key(scope: Scope) -> tuple[str, str | None, str | None]:
    return scope.stage, scope.domain, scope.product


def _has_cause(incidents: Iterable[Incident], scope: Scope) -> bool:
    return any(
        incident.kind in _STALE_CAUSES
        and (incident.scope.stage, incident.scope.domain, incident.scope.product)
        == (scope.stage, scope.domain, scope.product)
        for incident in incidents
    )


def _open(item: _Observed, incident_id: str, now: datetime) -> Incident:
    assert item.severity is not None
    return Incident(
        id=incident_id,
        fingerprint=item.fingerprint,
        kind=item.kind,
        severity=item.severity,
        notified_severity=item.severity,
        scope=item.scope,
        opened_at=now,
        last_seen_at=now,
        reason=item.reason,
        component=item.component,
        run_ids=_remember((), item.run_id),
    )


def _close(incident: Incident, now: datetime, run_id: str | None = None) -> Incident:
    return replace(
        incident,
        state=IncidentState.RESOLVED,
        resolved_at=now,
        last_seen_at=now,
        run_ids=_remember(incident.run_ids, run_id),
    )


def _remember(run_ids: tuple[str, ...], run_id: str | None) -> tuple[str, ...]:
    if run_id is None or run_id in run_ids:
        return run_ids
    return (*run_ids, run_id)[-MAX_RUN_IDS:]


def _notify(
    event: AlertEvent,
    incident: Incident,
    now: datetime,
    run_id: str | None,
    links: Callable[[Incident], Mapping[str, str]] | None,
    reason: str,
) -> Notification:
    return Notification(
        id=f"{incident.id}:{event.value}",
        event=event,
        incident_id=incident.id,
        severity=incident.severity,
        kind=incident.kind,
        scope=incident.scope,
        reason=reason,
        event_at=now,
        opened_at=incident.opened_at,
        run_id=run_id,
        links=tuple(sorted(links(incident).items())) if links else (),
    )
