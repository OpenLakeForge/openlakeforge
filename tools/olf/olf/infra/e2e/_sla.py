"""The observed SLA compliance of the products a project declares one for, read through the platform API.

The e2e's own pipeline runs and quality manifests are the evidence, so this runs after them and before the alert
drill, which overwrites the latest run's manifest with synthetic outcomes. What it proves is that the real Dagster and
the real manifests yield `compliant` for each declared SLA, through the route a viewer reads on DEV. The breach and
stopped-schedule rules cannot be staged here (a 26 hour objective does not elapse in an e2e, and DEV defines no product
schedule); they are proven by the evaluator's and the route's tests.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from olf.common import log
from olf.infra.contracts import CONTRACT_STAGE_ENV
from olf.infra.e2e._metrics import api_session
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ, kubectl

SLA_FLOOR = "viewer"


def sla_problems(body: Mapping[str, Any], declared: Sequence[str]) -> list[str]:
    """How the route's answer differs from every declared product reading `compliant`; empty when it matches."""
    observed = body.get("observed", {})
    if observed.get("state") != "ok":
        return [f"the stage's SLA could not be observed: {observed.get('state')}: {observed.get('reason')}"]
    answered = {entry["product"]: entry for entry in body.get("products", [])}
    problems = []
    for product in declared:
        entry = answered.get(product)
        if entry is None:
            problems.append(f"{product}: declares an sla but the route lists no answer for it")
            continue
        sla = entry.get("sla") or {}
        if sla.get("state") != "compliant":
            problems.append(
                f"{product}: {sla.get('state')} ({sla.get('cause')}), age {sla.get('age_seconds')}s of "
                f"{sla.get('maximum_age_seconds')}s, quality {sla.get('quality_score')} of "
                f"{sla.get('minimum_quality_score')}; the section says {entry.get('state')}: {entry.get('reason')}"
            )
    return problems


def describe(body: Mapping[str, Any]) -> list[str]:
    """One line per product the route answered: its state, cause and the data its answer rests on, for the log."""
    lines = []
    for entry in body.get("products", []):
        sla = entry.get("sla") or {}
        lines.append(
            f"{entry.get('product')}: {sla.get('state')} ({sla.get('cause')}), data as of {sla.get('data_as_of')} "
            f"limited by {sla.get('limited_by')}, age {sla.get('age_seconds')}s of {sla.get('maximum_age_seconds')}s, "
            f"quality {sla.get('quality_score')} of {sla.get('minimum_quality_score')}"
        )
    return lines


def _job_owned(pod: Mapping[str, Any]) -> bool:
    return any(owner.get("kind") == "Job" for owner in (pod.get("metadata") or {}).get("ownerReferences") or [])


def pods_not_ready(listing: Mapping[str, Any]) -> list[str]:
    """The pods of a `kubectl get pods -o json` listing that are not Running with every container ready.

    An empty listing is a problem too: a platform API with no pod answers nothing, and a route that does would be
    someone else's.
    """
    # The label also selects the pods of the platform's one-shot jobs (superset-users, ...): a finished Job pod is
    # `Succeeded` and is not the API, so only pods that no Job owns are the API's.
    items = [pod for pod in listing.get("items") or [] if not _job_owned(pod)]
    if not items:
        return ["no platform API pod exists"]
    problems = []
    for pod in items:
        status = pod.get("status") or {}
        containers = status.get("containerStatuses") or []
        if status.get("phase") != "Running" or not containers or not all(c.get("ready") for c in containers):
            ready = [c.get("ready") for c in containers]
            problems.append(f"{pod['metadata']['name']}: {status.get('phase')}, containers ready={ready}")
    return problems


def check_platform_api_ready(cfg: E2EConfig) -> None:
    """The platform API's pods are Running and Ready: the first Full run to carry the API's /tmp volume (#1487)."""
    listing = json.loads(
        kubectl(
            cfg,
            ["get", "pods", "-n", cfg.platform_namespace, "-l", "app.kubernetes.io/name=platform-api", "-o", "json"],
            capture=True,
        )
    )
    if problems := pods_not_ready(listing):
        raise E2EError("The platform API is not Ready:\n" + "\n".join(problems))
    log.info(f"{len([pod for pod in listing['items'] if not _job_owned(pod)])} platform API pod(s) Running and Ready.")


def _admits(stage: str) -> Callable[[Sequence[str]], Callable[[str], bool]]:
    # A viewer reads the SLA of DEV only (permissions.toml); any role above reads every stage.
    return lambda _precedence: lambda role: stage == "dev" or role != "viewer"


def check_sla_compliance(cfg: E2EConfig) -> None:
    """Each product that declares an `sla` reads `compliant` after the e2e's own runs."""
    declared = [product.id for product in cfg.inventory.products if product.sla]
    if not declared:
        log.info("No product declares an sla; nothing to observe.")
        return
    stage = cfg_environ(cfg).get(CONTRACT_STAGE_ENV, "dev")
    with api_session(cfg, floor=SLA_FLOOR, admits=_admits(stage), what="the SLA compliance read") as api:
        if api is None:
            return
        # After the session's own availability check: a deployment with no access has no platform API pod to require.
        check_platform_api_ready(cfg)
        log.step(f"Reading the observed SLA of {', '.join(declared)} through the platform API as {api.reader}...")
        body = api.read(f"/api/v1/stages/{stage}/sla")
    for line in describe(body):
        log.info(f"  {line}")
    if problems := sla_problems(body, declared):
        raise E2EError("The observed SLA is not compliant after the e2e's own runs:\n" + "\n".join(problems))
    log.info(f"{len(declared)} product SLA(s) read compliant from real runs and quality manifests.")
