"""The v0.7.5 exit gate (#1128): the business-governance chain end to end, and the drills the gate names.

`check_exit_chain` walks the chain on this run's stage through the platform API and prints every hop, reusing the
published and observed readers of `_context`. The other assertions here are the gate's drills: DEV and PROD each carry
their own governance state from one revision, a stopped PROD schedule reads `not_applicable`, a scratch project that
drops a metric and renames a term reads `stale` without deleting anything, and a person's tag and description survive
a redeploy. A missed upstream run cannot age past a 26 hour objective inside a run, so that breach stays proven by
`test_stands_in_for_the_live_scenario_a_missed_upstream_run_breaches_the_consumer_whose_own_run_succeeded`
(packages/platform-api/tests/test_sla_compliance.py) and the route-level
`test_a_missed_upstream_run_breaches_the_product_that_reads_it`.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openlakeforge_core import profiling_metrics
from openlakeforge_services.drift import STALE, DriftItem
from openlakeforge_services.openmetadata import OpenMetadataClient, OpenMetadataError, fqn_part
from openlakeforge_services.ownership import tag_ref

from olf.common import config, log
from olf.common.project import ProjectSpec
from olf.infra.contracts import CONTRACT_STAGE_ENV
from olf.infra.e2e._alerts import SCHEDULES, ScheduleRef, find_schedule
from olf.infra.e2e._assertions import _admin_login, _project, openmetadata_client
from olf.infra.e2e._context import (
    CONTEXT_FLOOR,
    METRIC,
    PRODUCT,
    TERM,
    _check_observed_sla,
    _check_profiles,
    _expected,
    _published_ok,
    _undeclared,
)
from olf.infra.e2e._dagster import dagster_client
from olf.infra.e2e._isolation import _other_enabled_stages
from olf.infra.e2e._metrics import ApiSession, api_session
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ, load_provider_contracts_or_raise
from olf.infra.e2e._sla import _admits

CONSUMER = "order_revenue"
FACT = "fct_order_lines"
DIMENSION = "dim_account"
# The fulfilled-orders-only rule of the metric, which the chain must show in the published expression.
FULFILLED_FILTER = re.compile(r"order_status\s*=\s*'fulfilled'", re.IGNORECASE)
# What the stopped-schedule drill waits for: the route reads Dagster on each request, so a few reads cover a slow one.
SLA_SETTLE_SECONDS = 90
HUMAN_TAG = "PII.NonSensitive"
HUMAN_DESCRIPTION = "Kept by a person: the e2e wrote this note and a redeploy must leave it."
RENAMED_TERM = "GrossRevenue"


def _undeclared_chain(cfg: E2EConfig) -> str | None:
    """What the chain needs that the project does not declare; another project skips the gate's checks."""
    if (absent := _undeclared(cfg)) is not None:
        return absent
    if CONSUMER not in {product.id for product in cfg.inventory.products}:
        return f"product {CONSUMER}"
    models = [m for m in cfg.inventory.semantic_inventory.models if any(x.name == METRIC for x in m.metrics)]
    if not any(
        FACT in {d.name for d in model.datasets}
        and any(r.from_dataset == FACT and r.to_dataset == DIMENSION for r in model.relationships)
        for model in models
    ):
        return f"a join from {FACT} to {DIMENSION} in the model of metric {METRIC}"
    return None


def _stage(cfg: E2EConfig) -> str:
    return cfg_environ(cfg).get(CONTRACT_STAGE_ENV, "dev")


def _gold_table(cfg: E2EConfig, table: str) -> str:
    schemas = json.loads(config.env("OPENLAKEFORGE_CATALOG_GOLD_SCHEMA_FQNS_JSON", "{}", environ=cfg_environ(cfg)))
    return f"{schemas[PRODUCT]}.{table}"


def chain_problems(
    stage: str,
    consumer: Mapping[str, Any],
    term: Mapping[str, Any],
    metric: Mapping[str, Any],
    producer: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    """The hops of the chain as the four context reads show them, and what each lacks.

    Each hop is a line for the log; a hop that does not hold adds a problem and no line.
    """
    hops: list[str] = []
    problems: list[str] = []

    edges = {d["producer"]: d["models"] for d in consumer["declared"].get("consumes_from") or []}
    if PRODUCT in edges:
        hops.append(f"{CONSUMER} consumesFrom {PRODUCT} (models {edges[PRODUCT]})")
    else:
        problems.append(f"{CONSUMER} does not declare consumesFrom {PRODUCT}: {sorted(edges)}")

    declared_term = term["declared"].get("term") or {}
    linked = {
        "product": CONSUMER in (declared_term.get("products") or []),
        "column": any(
            c["product"] == PRODUCT and c["model"] == FACT and c["column"] == "net_amount"
            for c in declared_term.get("columns") or []
        ),
        # The route names a metric `<product>.<metric>`.
        "metric": f"{PRODUCT}.{METRIC}" in (declared_term.get("metrics") or []),
    }
    if all(linked.values()):
        hops.append(f"glossary term {TERM} links product {CONSUMER}, column {FACT}.net_amount and metric {METRIC}")
    problems += [f"{TERM} does not link its {what}" for what, ok in linked.items() if not ok]

    declared_metric = metric["declared"].get("metric") or {}
    published = metric["published"]
    expression = published.get("expression") or ""
    reads_fact = FACT in (
        declared_metric.get("source_dataset"),
        str(declared_metric.get("source_table") or "").split(".")[-1],
    )
    if declared_metric.get("product") != PRODUCT or not reads_fact:
        problems.append(
            f"{METRIC} is declared on {declared_metric.get('product')}.{declared_metric.get('source_dataset')}, "
            f"not {PRODUCT}.{FACT}"
        )
    elif not FULFILLED_FILTER.search(expression):
        problems.append(f"{METRIC} published expression has no fulfilled-orders filter: {expression!r}")
    else:
        hops.append(f"metric {METRIC} on {PRODUCT}.{FACT} (published as {published.get('fqn')}): {expression}")
    for what, held in (
        ("glossary tag", TERM in (published.get("glossary_terms") or [])),
        ("data product", PRODUCT in (published.get("data_products") or [])),
        ("Ossie provenance", all(published.get(k) for k in ("ossie_version", "source_file", "content_hash"))),
    ):
        if not held:
            problems.append(f"the published {METRIC} has no {what}")
    if published.get("in_sync") is not True:
        problems.append(f"the published {METRIC} is not in sync with Git")
    if published.get("fqn") != fqn_part(f"{METRIC}_{stage}"):
        problems.append(f"the published {METRIC} is {published.get('fqn')!r}, not {METRIC}_{stage}")

    paths = [
        p
        for p in producer["declared"].get("join_paths") or []
        if p["from_dataset"] == FACT and p["to_dataset"] == DIMENSION
    ]
    tables = {t["name"]: t for t in producer["published"].get("tables") or []}
    constraints = (tables.get(FACT) or {}).get("constraints") or []
    if paths:
        path = paths[0]
        targets = {f"{DIMENSION}.{column}" for column in path["to_columns"]}
        foreign = [
            c
            for c in constraints
            if c["type"] == "FOREIGN_KEY"
            and c["columns"] == path["from_columns"]
            and any(ref.endswith(target) for ref in c["referred_columns"] for target in targets)
        ]
    else:
        foreign = []
    if paths and foreign:
        hops.append(
            f"join path {FACT}.{path['from_columns']} -> {DIMENSION}.{path['to_columns']} ({path['cardinality']}), "
            f"published as FOREIGN_KEY {foreign[0]['columns']} -> {foreign[0]['referred_columns']}"
        )
    else:
        problems.append(
            f"no join path {FACT} -> {DIMENSION}: {len(paths)} declared, {len(foreign)} published as a foreign key"
        )
    return hops, problems


def _read(api: ApiSession, path: str, role: str | None = None) -> dict[str, Any]:
    return api.read(path, role)


def check_exit_chain(cfg: E2EConfig) -> None:
    """The v0.7.5 exit chain on this stage: consumesFrom, glossary term, metric, join path, then what was observed."""
    log.step("Walking the v0.7.5 exit chain through the platform API...")
    if (absent := _undeclared_chain(cfg)) is not None:
        log.info(f"Skipping the exit chain: the project declares no {absent}.")
        return
    stage = _stage(cfg)
    with api_session(cfg, floor=CONTEXT_FLOOR, admits=_admits(stage), what="the exit chain reads") as api:
        if api is None:
            return
        base = f"/api/v1/stages/{stage}"
        consumer = _read(api, f"{base}/products/{CONSUMER}/context")
        term = _read(api, f"{base}/glossary/terms/{urllib.parse.quote(TERM, safe='')}")
        metric = _read(api, f"{base}/semantic/metrics/{METRIC}")
        producer_path = f"{base}/products/{PRODUCT}/context"
        producer = _read(api, producer_path)
        for path, body in (
            (f"{base}/products/{CONSUMER}/context", consumer),
            (f"{base}/glossary/terms/{TERM}", term),
            (f"{base}/semantic/metrics/{METRIC}", metric),
            (producer_path, producer),
        ):
            _published_ok(path, body)
        hops, problems = chain_problems(stage, consumer, term, metric, producer)
        for number, hop in enumerate(hops, 1):
            log.info(f"  hop {number} ({stage}): {hop}")
        if problems:
            raise E2EError(f"The exit chain is broken on {stage}:\n" + "\n".join(problems))
        _, fact = _expected(cfg)
        # The dependency chain's data is read where the chain ends: the profile and SLA of what the metric reads.
        product = next(p for p in cfg.inventory.products if p.id == PRODUCT)
        values = "min" in (profiling_metrics(product.classification) or ())
        _check_profiles(producer_path, producer["observed"]["profiles"], fact, values=values)
        _check_observed_sla(api, base, CONSUMER)
        sla = consumer["observed"]["sla"]["sla"] or {}
        log.info(
            f"  hop {len(hops) + 1} ({stage}): observed {CONSUMER} {sla.get('state')} ({sla.get('cause')}), "
            f"data as of {sla.get('data_as_of')} limited by {sla.get('limited_by')}, quality "
            f"{sla.get('quality_score')} of {sla.get('minimum_quality_score')}"
        )
        if sla.get("state") != "compliant":
            raise E2EError(f"{CONSUMER} reads {sla.get('state')} on {stage}, not compliant: {sla}")
    log.info(f"The exit chain holds on {stage}: {len(hops) + 1} hops.")


@dataclass(frozen=True)
class StageEvidence:
    """What one stage's own routes say about the chain, for comparison with the other stages'."""

    stage: str
    metric_fqn: str | None
    fact_fqn: str | None
    constraint_types: tuple[str, ...]
    profile_fqn: str | None
    profile_rows: float | None
    sla_state: str | None
    revision: str | None


# The promotion order: a revision reaches DEV, then UAT, then PROD, so a stage may still hold an older one than the
# stage it is validated from while it waits to be promoted.
STAGE_ORDER = ("dev", "uat", "prod")


def isolation_problems(evidence: Sequence[StageEvidence], current: str | None = None) -> list[str]:
    """How the stages' own state differs from one stage's metric, tables, profiles and SLA each.

    `current` is the stage whose suite compares: it must hold the revision of every stage before it in the promotion
    order, and says nothing of one after it, which that revision has not reached yet. Without it every stage is held
    to one revision.
    """
    problems: list[str] = []
    for item in evidence:
        stage = item.stage
        if item.metric_fqn != fqn_part(f"{METRIC}_{stage}"):
            problems.append(f"{stage}: the metric is {item.metric_fqn!r}, not {METRIC}_{stage}")
        if not item.fact_fqn or f"lakehouse_{stage}" not in item.fact_fqn.split("."):
            problems.append(f"{stage}: the {FACT} table is {item.fact_fqn!r}, not in catalog lakehouse_{stage}")
        for kind in ("PRIMARY_KEY", "FOREIGN_KEY"):
            if kind not in item.constraint_types:
                problems.append(f"{stage}: {FACT} has no {kind} constraint")
        if item.profile_fqn is not None and f"lakehouse_{stage}" not in item.profile_fqn.split("."):
            problems.append(f"{stage}: the {FACT} profile is of {item.profile_fqn!r}, another stage's table")
        if item.sla_state is None:
            problems.append(f"{stage}: its own SLA answer has no entry for {CONSUMER}")
    names = [item.metric_fqn for item in evidence]
    if len(set(names)) != len(names):
        problems.append(f"the stages share a metric: {names}")
    behind = [
        item
        for item in evidence
        if current is None
        or item.stage == current
        or (
            item.stage in STAGE_ORDER
            and current in STAGE_ORDER
            and STAGE_ORDER.index(item.stage) < STAGE_ORDER.index(current)
        )
    ]
    if len({item.revision for item in behind}) > 1:
        problems.append(f"the stages hold different revisions: { {i.stage: i.revision for i in behind} }")
    return problems


def _evidence(api: ApiSession, stage: str) -> StageEvidence | None:
    """The stage's evidence, or None when it does not answer yet (a stage not activated has nothing to compare)."""
    base = f"/api/v1/stages/{stage}"
    replies = {
        name: api.get(path, api.reader)
        for name, path in (
            ("metric", f"{base}/semantic/metrics/{METRIC}"),
            ("product", f"{base}/products/{PRODUCT}/context"),
            ("sla", f"{base}/sla"),
        )
    }
    if any(reply.status_code != 200 for reply in replies.values()):
        return None
    metric, product, sla = (replies[name].json() for name in ("metric", "product", "sla"))
    if metric["declared"]["state"] != "ok" or product["declared"]["state"] != "ok":
        return None
    tables = {t["name"]: t for t in product["published"].get("tables") or []}
    profiles = {t["name"]: t for t in product["observed"]["profiles"].get("tables") or []}
    fact = tables.get(FACT) or {}
    profile = profiles.get(FACT) or {}
    entry = next((e for e in sla.get("products", []) if e["product"] == CONSUMER), None)
    return StageEvidence(
        stage=stage,
        metric_fqn=metric["published"].get("fqn"),
        fact_fqn=fact.get("fqn"),
        constraint_types=tuple(c["type"] for c in fact.get("constraints") or []),
        profile_fqn=profile.get("fqn"),
        profile_rows=profile.get("row_count"),
        sla_state=((entry or {}).get("sla") or {}).get("state"),
        revision=metric["declared"].get("project_revision"),
    )


def check_stage_governance_isolation(cfg: E2EConfig) -> None:
    """DEV and PROD carry their own metric, table constraints, profile and SLA state, from the same revision.

    A stage compares itself with every other stage that already answers: DEV's suite runs before PROD is activated and
    defers, PROD's suite then compares the pair.
    """
    log.step("Comparing the stages' own governance state...")
    if (absent := _undeclared_chain(cfg)) is not None:
        log.info(f"Skipping the governance isolation check: the project declares no {absent}.")
        return
    stage = _stage(cfg)
    contracts = load_provider_contracts_or_raise(cfg)
    others = _other_enabled_stages(cfg, contracts.get("stages") or {})
    if not others:
        log.info("Skipping the governance isolation check: only one stage is enabled.")
        return
    with api_session(cfg, floor=CONTEXT_FLOOR, admits=_admits(stage), what="the stage comparison reads") as api:
        if api is None:
            return
        evidence = [e for e in (_evidence(api, stage),) if e is not None]
        if not evidence:
            raise E2EError(f"{stage} does not answer its own chain reads")
        for other in others:
            if api.reader == "viewer" and other != "dev":
                log.info(f"  {other}: a viewer reads DEV only; its own suite compares it.")
                continue
            found = _evidence(api, other)
            if found is None:
                log.info(f"  {other}: not activated or not published yet; its own suite compares the pair.")
                continue
            evidence.append(found)
    for item in evidence:
        log.info(
            f"  {item.stage}: metric {item.metric_fqn}, {FACT} {item.fact_fqn} {list(item.constraint_types)}, "
            f"profile rows {item.profile_rows}, {CONSUMER} SLA {item.sla_state}, revision {item.revision}"
        )
    if problems := isolation_problems(evidence, stage):
        raise E2EError("The stages' governance state is not separate:\n" + "\n".join(problems))


def not_applicable_problem(body: Mapping[str, Any], product: str) -> str | None:
    """Why the answer does not read `product` as `not_applicable` for a stopped schedule; None when it does."""
    entry = next((e for e in body.get("products", []) if e["product"] == product), None)
    if entry is None:
        return f"the route lists no answer for {product}"
    sla = entry.get("sla") or {}
    if sla.get("state") != "not_applicable" or sla.get("cause") != "schedule_stopped":
        return f"{product} reads {sla.get('state')} ({sla.get('cause')}), not not_applicable (schedule_stopped)"
    return None


_STATE = """
query S($s: ScheduleSelector!) {
  scheduleOrError(scheduleSelector: $s) {
    __typename
    ... on Schedule { scheduleState { id selectorId status } }
    ... on PythonError { message }
    ... on ScheduleNotFoundError { message }
  }
}
"""
_MUTATION_ARGS = '{ __type(name: "Mutation") { fields { name args { name } } } }'


def stop_mutation(arguments: Mapping[str, set[str]], state: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    """The `stopRunningSchedule` mutation for the arguments this Dagster's schema gives it, and its variables.

    Releases name its arguments differently, so the schema is asked instead of assumed.
    """
    names = arguments.get("stopRunningSchedule")
    if names is None:
        raise E2EError("this Dagster has no stopRunningSchedule mutation")
    if {"scheduleOriginId", "scheduleSelectorId"} <= names:
        declaration, call = "($o: String, $s: String)", "scheduleOriginId: $o, scheduleSelectorId: $s"
        variables = {"o": state["id"], "s": state["selectorId"]}
    elif "id" in names:
        declaration, call, variables = "($i: String)", "id: $i", {"i": state["id"]}
    else:
        raise E2EError(f"stopRunningSchedule takes {sorted(names)}, which this check does not know")
    selection = "__typename ... on PythonError { message } ... on UnauthorizedError { message }"
    return f"mutation Stop{declaration} {{ stopRunningSchedule({call}) {{ {selection} }} }}", variables


class ScheduleControl:
    """Stops and starts one Dagster schedule, and reads its status back so a refused mutation is never taken as done."""

    def __init__(self, client: Any, ref: ScheduleRef) -> None:
        self.client = client
        self.ref = ref

    def state(self) -> Mapping[str, Any]:
        found = self.client.graphql(_STATE, {"s": self.ref.selector()})["scheduleOrError"]
        if found["__typename"] != "Schedule":
            raise E2EError(f"Dagster does not answer the state of {self.ref.name}: {found}")
        return dict(found["scheduleState"])

    def status(self) -> str:
        return str(self.state()["status"])

    def stop(self) -> None:
        schema = self.client.graphql(_MUTATION_ARGS)["__type"]["fields"]
        mutation, variables = stop_mutation({f["name"]: {a["name"] for a in f["args"]} for f in schema}, self.state())
        result = self.client.graphql(mutation, variables)["stopRunningSchedule"]
        if result["__typename"] != "ScheduleStateResult":
            raise E2EError(f"stopRunningSchedule {self.ref.name}: {result}")
        if (status := self.status()) != "STOPPED":
            raise E2EError(f"{self.ref.name} reads {status} after it was stopped")

    def start(self) -> None:
        result = self.client.graphql(
            "mutation S($s: ScheduleSelector!) { startSchedule(scheduleSelector: $s) { __typename "
            "... on PythonError { message } ... on UnauthorizedError { message } "
            "... on ScheduleNotFoundError { message } } }",
            {"s": self.ref.selector()},
        )["startSchedule"]
        if result["__typename"] != "ScheduleStateResult":
            raise E2EError(f"startSchedule {self.ref.name}: {result}")
        if (status := self.status()) != "RUNNING":
            raise E2EError(f"{self.ref.name} reads {status} after it was started")


def _sla_until(read: Callable[[], Mapping[str, Any]], problem: Callable[[Mapping[str, Any]], str | None]) -> None:
    """Read until the answer is the expected one or the wait ends, then say how it differed."""
    deadline = time.monotonic() + SLA_SETTLE_SECONDS
    while True:
        why = problem(read())
        if why is None:
            return
        if time.monotonic() >= deadline:
            raise E2EError(why)
        time.sleep(5)


def check_stopped_schedule_is_not_applicable(cfg: E2EConfig) -> None:
    """A stopped product schedule reads `not_applicable` on PROD, the only stage that has one; it is restored after."""
    stage = _stage(cfg)
    log.step(f"Stopping the {CONSUMER} schedule and reading the {stage} SLA...")
    if (absent := _undeclared_chain(cfg)) is not None:
        log.info(f"Skipping the stopped-schedule drill: the project declares no {absent}.")
        return
    if stage != "prod":
        log.info(f"Skipping the stopped-schedule drill: product schedules exist only in PROD, not {stage}.")
        return
    with api_session(cfg, floor="viewer", admits=_admits(stage), what="the stopped-schedule read") as api:
        if api is None:
            return
        with dagster_client(cfg) as client:
            job = next(p.job_name for p in cfg.inventory.products if p.id == CONSUMER)
            ref = find_schedule(client.graphql(SCHEDULES), job)
            if ref is None:
                raise E2EError(f"{job} has no Dagster schedule in {stage}, which the SLA drill needs")
            control = ScheduleControl(client, ref)
            before = control.status()
            log.info(f"  schedule {ref.name} reads {before}")
            if before != "RUNNING":
                raise E2EError(f"{ref.name} reads {before} before the drill; PROD runs it (enabled_in_prod)")
            try:
                control.stop()
                _sla_until(
                    lambda: api.read(f"/api/v1/stages/{stage}/sla"), lambda body: not_applicable_problem(body, CONSUMER)
                )
                log.info(
                    f"  {CONSUMER} reads not_applicable (schedule_stopped) on {stage} while its schedule is stopped"
                )
            finally:
                control.start()
            log.info(f"  schedule {ref.name} restored: {control.status()}")


def _copy_project(source: Path, scratch: Path) -> Path:
    """A copy of the project's `lakehouse_code`, the only part the metadata deploy reads; returns its path."""
    target = scratch / "lakehouse_code"
    shutil.copytree(
        source / "lakehouse_code",
        target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".dbt", "target", "dbt_packages", "logs"),
    )
    return target


def drop_metric_and_rename_term(code_root: Path) -> None:
    """Remove `net_revenue` from the scratch Ossie file and rename a term that every file refers to by name."""
    ossie = next((code_root / "semantic" / PRODUCT).glob("*.ossie.y*ml"))
    text = ossie.read_text(encoding="utf-8")
    dropped = re.sub(rf"^      - name: {METRIC}\n(?:(?!^      - name: ).*\n)*", "", text, count=1, flags=re.MULTILINE)
    if dropped == text:
        raise E2EError(f"{ossie} declares no metric {METRIC} to drop")
    ossie.write_text(dropped, encoding="utf-8")
    renamed = f"{RENAMED_TERM}Renamed"
    changed = 0
    for path in [*code_root.rglob("*.yml"), *code_root.rglob("*.yaml")]:
        body = path.read_text(encoding="utf-8")
        edited = body.replace(f"sales.{RENAMED_TERM}", f"sales.{renamed}").replace(
            f"- name: {RENAMED_TERM}\n", f"- name: {renamed}\n"
        )
        if edited != body:
            path.write_text(edited, encoding="utf-8")
            changed += 1
    if not changed:
        raise E2EError(f"no file refers to the glossary term {RENAMED_TERM}")


def stale_problems(items: Sequence[DriftItem], stage: str) -> list[str]:
    """What the drift report of the scratch project lacks: the dropped metric and the renamed term, each as `stale`."""
    stale = [(item.entity, item.fqn, item.stage) for item in items if item.kind == STALE]
    wanted = [
        ("metric", fqn_part(f"{METRIC}_{stage}"), stage),
        ("glossary term", f"sales.{RENAMED_TERM}", "shared"),
    ]
    return [
        f"{entity} {fqn} is not reported stale for {where}: {stale}"
        for entity, fqn, where in wanted
        if (entity, fqn, where) not in stale
    ]


def _held(client: OpenMetadataClient, collection: str, fqn: str) -> bool:
    entity = client.request(
        "GET", f"/api/v1/{collection}/name/{urllib.parse.quote(fqn, safe='')}", ok_statuses=(200, 404)
    )
    return bool(entity.get("id"))


def check_drift_reports_stale_and_deletes_nothing(cfg: E2EConfig) -> None:
    """A scratch project that drops a metric and renames a term reads `stale` against the live stage, which keeps both.

    The scratch revision is never activated: the drift report only reads, and the live project is untouched.
    """
    from olf.infra.openmetadata._drift import drift_report

    stage = _stage(cfg)
    log.step(f"Reading the {stage} drift report of a scratch project that drops {METRIC} and renames a term...")
    if (absent := _undeclared_chain(cfg)) is not None:
        log.info(f"Skipping the stale drill: the project declares no {absent}.")
        return
    metric_fqn = fqn_part(f"{METRIC}_{stage}")
    with tempfile.TemporaryDirectory(prefix="olf-e2e-scratch-") as tmp:
        code_root = _copy_project(_project(cfg).root, Path(tmp))
        drop_metric_and_rename_term(code_root)
        environ = {
            **cfg_environ(cfg),
            "OPENMETADATA_METADATA_ROOT": str(code_root),
            "OPENMETADATA_METADATA_SOURCE_DIR": "",
        }
        scratch = ProjectSpec(root=Path(tmp), distribution_root=cfg.distribution_root)
        with openmetadata_client(cfg) as (client, token):
            try:
                items = drift_report(environ, client, project=scratch, **_admin_login(cfg, token))
            except OpenMetadataError as exc:
                raise E2EError(str(exc)) from exc
            for item in items:
                if item.kind == STALE:
                    log.info(f"  {item.line()}")
            problems = stale_problems(items, stage)
            for collection, fqn in (("metrics", metric_fqn), ("glossaryTerms", f"sales.{RENAMED_TERM}")):
                if not _held(client, collection, fqn):
                    problems.append(f"{collection} {fqn} was deleted; a drift report never deletes")
    if problems:
        raise E2EError("The scratch drift report is wrong:\n" + "\n".join(problems))


@contextmanager
def _human_edit(client: OpenMetadataClient, table_fqn: str) -> Iterator[dict[str, Any]]:
    """A person's tag and description on a table, removed again afterwards; yields the table as first read."""
    path = f"/api/v1/tables/name/{urllib.parse.quote(table_fqn, safe='')}"
    table = client.request("GET", path, params={"fields": "tags"})
    if not table.get("id"):
        raise E2EError(f"OpenMetadata holds no table {table_fqn!r}")
    original = table.get("description") or ""
    # A person may already have put this tag there: it is then not the drill's to add, and not to remove.
    had_tag = any(tag.get("tagFQN") == HUMAN_TAG for tag in table.get("tags") or [])
    patch = "application/json-patch+json"
    edits: list[dict[str, Any]] = [
        {"op": "replace" if original else "add", "path": "/description", "value": HUMAN_DESCRIPTION}
    ]
    if not had_tag:
        edits.append(
            {"op": "add", "path": "/tags/-", "value": tag_ref(HUMAN_TAG)}
            if table.get("tags")
            else {"op": "add", "path": "/tags", "value": [tag_ref(HUMAN_TAG)]}
        )
    client.request("PATCH", f"/api/v1/tables/{table['id']}", json_body=edits, content_type=patch)
    try:
        yield dict(table)
    finally:
        now = client.request("GET", path, params={"fields": "tags"})
        restore: list[dict[str, Any]] = [
            {"op": "replace", "path": "/description", "value": original}
            if original
            else {"op": "remove", "path": "/description"}
        ]
        if not had_tag:
            restore += [
                {"op": "remove", "path": f"/tags/{index}"}
                for index, tag in reversed(list(enumerate(now.get("tags") or [])))
                if tag.get("tagFQN") == HUMAN_TAG
            ]
        client.request("PATCH", f"/api/v1/tables/{table['id']}", json_body=restore, content_type=patch)


def survived_problems(after: Mapping[str, Any]) -> list[str]:
    """What a redeploy took from the table's person-made edits and OLF's own tags; empty when it kept them all."""
    problems = []
    if after.get("description") != HUMAN_DESCRIPTION:
        problems.append(f"the human description is {after.get('description')!r} after the redeploy")
    held = {tag.get("tagFQN") for tag in after.get("tags") or []}
    if HUMAN_TAG not in held:
        problems.append(f"the human tag {HUMAN_TAG} is gone after the redeploy: {sorted(held)}")
    if not any(fqn.startswith("GoldRole.") for fqn in held):
        problems.append(f"the table lost its GoldRole tag: {sorted(held)}")
    return problems


def check_human_edits_survive_a_redeploy(cfg: E2EConfig) -> None:
    """A tag and a description a person adds to a Gold table are still there after the metadata is deployed again."""
    from olf.infra.openmetadata._drift import redeploy_writes

    log.step(f"Adding a human tag and description to {DIMENSION}, redeploying the metadata...")
    if (absent := _undeclared_chain(cfg)) is not None:
        log.info(f"Skipping the human-edit drill: the project declares no {absent}.")
        return
    table_fqn = _gold_table(cfg, DIMENSION)
    with openmetadata_client(cfg) as (client, token):
        try:
            with _human_edit(client, table_fqn):
                writes = redeploy_writes(cfg_environ(cfg), client, project=_project(cfg), **_admin_login(cfg, token))
                after = client.request(
                    "GET", f"/api/v1/tables/name/{urllib.parse.quote(table_fqn, safe='')}", params={"fields": "tags"}
                )
                log.info(f"  the redeploy made {len(writes)} write request(s); the table kept its edits")
                problems = survived_problems(after)
        except OpenMetadataError as exc:
            raise E2EError(str(exc)) from exc
    if problems:
        raise E2EError(f"A redeploy overwrote a person's edits to {table_fqn}:\n" + "\n".join(problems))
