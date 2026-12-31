"""Observed compliance with a product's declared SLA, and how it carries across product dependencies.

`sla.py` holds what an owner promises; this module judges what was observed against it. Nothing here performs I/O:
callers read Dagster and the quality manifests themselves, turn what they saw into a `ProductEvidence`, and pass it in,
so the same evidence and `now` always give the same answer.

Missing evidence is never compliance. A product with no successful run on record, an unreadable Dagster, or an
upstream product whose own state is unknown reads `unknown`; only a product whose schedule was intentionally stopped is
`not_applicable`, because nothing is owed by a schedule that is off. A product with no schedule is run by hand and is
judged by its declared bounds.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from .health import ScheduleState
from .sla import ProductSla, parse_duration

__all__ = [
    "SlaCause",
    "SlaCompliance",
    "SlaState",
    "ProductEvidence",
    "SuccessfulRun",
    "UPSTREAM_PREFIX",
    "evaluate_compliance",
]

UPSTREAM_PREFIX = "upstream:"


class SlaState(StrEnum):
    COMPLIANT = "compliant"
    BREACHED = "breached"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class SlaCause(StrEnum):
    """Why a state is what it is. A cause that blames an upstream product is `upstream:<product>`, not a member."""

    WITHIN_BOUNDS = "within_bounds"
    MAX_AGE_EXCEEDED = "max_age_exceeded"
    RUN_MISSED = "run_missed"
    READY_BY_MISSED = "ready_by_missed"
    QUALITY_BELOW_MINIMUM = "quality_below_minimum"
    NO_SUCCESS = "no_successful_run"
    NO_QUALITY_EVIDENCE = "no_quality_evidence"
    SCHEDULE_UNOBSERVED = "schedule_unobserved"
    EVIDENCE_UNAVAILABLE = "evidence_unavailable"
    SCHEDULE_STOPPED = "schedule_stopped"


@dataclass(frozen=True)
class SuccessfulRun:
    """One successful run of a product's job: when it began, and when its data was complete."""

    started_at: datetime
    ended_at: datetime


@dataclass(frozen=True)
class ProductEvidence:
    """What was observed about one product. The caller computes every time from the cron and the run history.

    `problem` is set when the evidence cannot be read at all (Dagster unavailable, a cron that cannot be evaluated):
    the product then reads `unknown` whatever else is filled in.
    """

    schedule: ScheduleState
    last_success_at: datetime | None = None
    # The successful runs seen, in any order. A consumer's data is only as old as the data its run read, so what an
    # upstream looked like when the consumer's run began is read from these. Without them `last_success_at` stands for
    # one run that began when it ended.
    successes: tuple[SuccessfulRun, ...] = ()
    # The latest availability due time whose grace has elapsed, from the declared `availability.schedule`; None when
    # none is declared or nothing is owed yet.
    owed_due: datetime | None = None
    # Nothing shows the schedule was on at the latest availability due time (it may have been deployed after it), so
    # whether that run was owed cannot be said.
    availability_unobserved: bool = False
    # The `readyBy` instant before the latest one at or before `now`: the data must be no older than this, because the
    # latest deadline has passed and the day's refresh was due by then. None without a declared `readyBy`.
    ready_floor: datetime | None = None
    # Percent of the latest complete run's quality checks that passed; None when no complete manifest was read.
    quality_score: float | None = None
    problem: str | None = None


@dataclass(frozen=True)
class SlaCompliance:
    product: str
    stage: str
    state: SlaState
    cause: str
    evaluated_at: datetime
    # When the data this product serves was last produced, counting the products it reads: the oldest successful run
    # along the chain. None when any of them has none on record.
    data_as_of: datetime | None = None
    # The product whose run limits `data_as_of`; the product itself when its own run is the oldest.
    limited_by: str | None = None
    age: timedelta | None = None
    maximum_age: timedelta | None = None
    quality_score: float | None = None
    minimum_quality_score: float | None = None


@dataclass(frozen=True)
class _DataTime:
    at: datetime | None
    origin: str


def evaluate_compliance(
    stage: str,
    slas: Mapping[str, ProductSla],
    evidence: Mapping[str, ProductEvidence],
    producers: Mapping[str, Sequence[str]],
    *,
    now: datetime,
) -> dict[str, SlaCompliance]:
    """The compliance of every product in `slas`, given the evidence for it and for the products it reads.

    `producers` maps a product to the products it reads (`ProductDependencies.producers_by_consumer`). A producer
    without a declared SLA has no state of its own, but its runs still limit how fresh its consumers' data can be.
    A product with no entry in `evidence` was not observed, which is `unknown`.
    """
    if now.tzinfo is None:
        raise ValueError("compliance is evaluated at a timezone-aware time")
    results: dict[str, SlaCompliance] = {}
    reading: set[str] = set()
    known: dict[tuple[str, datetime | None], _DataTime] = {}
    cuts = 0
    evaluating: set[str] = set()

    def data_at(product: str, moment: datetime | None) -> _DataTime:
        """The data `product` served at `moment` (now when None): from its latest successful run that had ended, and
        no newer than the data that run read from the products it reads, as they stood when it began."""
        nonlocal cuts
        if product in reading:
            cuts += 1
            return _DataTime(None, product)
        if (product, moment) in known:
            return known[product, moment]
        before = cuts
        runs = _runs(evidence.get(product))
        run = next((r for r in runs if moment is None or r.ended_at <= moment), None)
        if run is None:
            return _DataTime(None, product)
        found = _DataTime(run.ended_at, product)
        reading.add(product)
        for producer in producers.get(product, ()):
            upstream = data_at(producer, run.started_at)
            if upstream.at is None:
                found = _DataTime(None, upstream.origin)
                break
            if found.at is not None and upstream.at < found.at:
                found = upstream
        reading.discard(product)
        # A result the cycle guard cut short depends on who was asking, so it is not kept for another caller.
        if cuts == before:
            known[product, moment] = found
        return found

    def data_time(product: str) -> _DataTime:
        return data_at(product, None)

    def upstream_states(product: str, path: frozenset[str]) -> list[tuple[str, SlaState]]:
        """The states of the nearest products with a declared SLA that `product` reads, through those with none."""
        found: list[tuple[str, SlaState]] = []
        for producer in producers.get(product, ()):
            if producer in path:
                continue
            if producer in slas:
                found.append((producer, state_of(producer)))
            else:
                found.extend(upstream_states(producer, path | {producer}))
        return found

    def state_of(product: str) -> SlaState:
        if product in evaluating:
            # `olf check contracts` refuses a cycle between products; here it reads unknown rather than looping.
            return SlaState.UNKNOWN
        if product not in results:
            evaluating.add(product)
            results[product] = _evaluate(product)
            evaluating.discard(product)
        return results[product].state

    def _evaluate(product: str) -> SlaCompliance:
        sla = slas[product]
        seen = evidence.get(product)
        limit = _limit(sla)
        chain = data_time(product)
        score_floor = sla.minimum_quality_score
        age = now - chain.at if chain.at is not None else None

        def result(state: SlaState, cause: str) -> SlaCompliance:
            return SlaCompliance(
                product=product,
                stage=stage,
                state=state,
                cause=cause,
                evaluated_at=now,
                data_as_of=chain.at,
                limited_by=chain.origin if chain.at is not None else None,
                age=age,
                maximum_age=limit,
                quality_score=seen.quality_score if seen else None,
                minimum_quality_score=score_floor,
            )

        if seen is None:
            return result(SlaState.UNKNOWN, SlaCause.EVIDENCE_UNAVAILABLE)
        if seen.problem is not None:
            return result(SlaState.UNKNOWN, SlaCause.EVIDENCE_UNAVAILABLE)
        if seen.schedule is ScheduleState.STOPPED:
            # An intentionally stopped schedule owes no run, so its deadline is suspended rather than breached. A
            # product with no schedule at all is run by hand, and its declared bounds still hold.
            return result(SlaState.NOT_APPLICABLE, SlaCause.SCHEDULE_STOPPED)

        own_breach = _own_breach(sla, seen, chain, product, age, limit)
        if own_breach is not None:
            return result(SlaState.BREACHED, own_breach)
        upstream = upstream_states(product, frozenset({product}))
        for producer, state in upstream:
            if state is SlaState.BREACHED:
                return result(SlaState.BREACHED, f"{UPSTREAM_PREFIX}{producer}")
        if not _runs(seen):
            return result(SlaState.UNKNOWN, SlaCause.NO_SUCCESS)
        if chain.at is None:
            return result(SlaState.UNKNOWN, f"{UPSTREAM_PREFIX}{chain.origin}")
        for producer, state in upstream:
            if state is SlaState.UNKNOWN:
                return result(SlaState.UNKNOWN, f"{UPSTREAM_PREFIX}{producer}")
        if sla.schedule and seen.availability_unobserved:
            return result(SlaState.UNKNOWN, SlaCause.SCHEDULE_UNOBSERVED)
        if score_floor is not None and seen.quality_score is None:
            return result(SlaState.UNKNOWN, SlaCause.NO_QUALITY_EVIDENCE)
        return result(SlaState.COMPLIANT, SlaCause.WITHIN_BOUNDS)

    for product in slas:
        state_of(product)
    return results


def _runs(seen: ProductEvidence | None) -> list[SuccessfulRun]:
    """The product's successful runs, newest first; `last_success_at` alone stands for one that began as it ended."""
    if seen is None:
        return []
    runs = list(seen.successes)
    if not runs and seen.last_success_at is not None:
        runs = [SuccessfulRun(seen.last_success_at, seen.last_success_at)]
    return sorted(runs, key=lambda run: run.ended_at, reverse=True)


def _limit(sla: ProductSla) -> timedelta | None:
    return parse_duration(sla.maximum_age) if sla.maximum_age else None


def _own_breach(
    sla: ProductSla,
    seen: ProductEvidence,
    chain: _DataTime,
    product: str,
    age: timedelta | None,
    limit: timedelta | None,
) -> str | None:
    """The cause of the first declared bound the observations break, or None; one that cannot be judged is skipped."""
    if limit is not None and age is not None and age > limit:
        return SlaCause.MAX_AGE_EXCEEDED if chain.origin == product else f"{UPSTREAM_PREFIX}{chain.origin}"
    owed = seen.owed_due
    runs = _runs(seen)
    # With no success on record there is nothing to compare the due run to: that is unknown, not a breach.
    if sla.schedule and owed is not None and runs and runs[0].ended_at < owed:
        return SlaCause.RUN_MISSED
    if sla.ready_by and seen.ready_floor is not None and chain.at is not None and chain.at < seen.ready_floor:
        return SlaCause.READY_BY_MISSED if chain.origin == product else f"{UPSTREAM_PREFIX}{chain.origin}"
    floor = sla.minimum_quality_score
    if floor is not None and seen.quality_score is not None and seen.quality_score < floor:
        return SlaCause.QUALITY_BELOW_MINIMUM
    return None
