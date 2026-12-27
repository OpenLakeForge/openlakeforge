"""The e2e run's configuration, and the names every `olf.infra.e2e` submodule takes from `olf.infra.stage_run`.

It depends on no other submodule, so it stays a true leaf and keeps the
package's import graph acyclic.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from olf.infra import access
from olf.infra.stage_run import (
    ENVIRONMENTS,
    Environment,
    StageConfig,
    StageError,
    _run,
    _run_retry,
    aws_stack_region,
    cfg_environ,
    kubectl,
    load_provider_contracts_or_raise,
    terraform_output,
    terraform_output_json,
)

__all__ = [
    "ENVIRONMENTS",
    "Checks",
    "E2EConfig",
    "E2EError",
    "Environment",
    "Group",
    "Layer",
    "Suite",
    "_run",
    "_run_retry",
    "aws_stack_region",
    "cfg_environ",
    "kubectl",
    "load_provider_contracts_or_raise",
    "terraform_output",
    "terraform_output_json",
    "user_trust_environment",
]

Suite = Literal["full", "smoke"]
Layer = Literal["governance", "analytics"]
Checks = Literal["core", "all"]
# One part of the full suite. Any group can run without the others: they share only the product pipelines.
Group = Literal[
    "data",
    "access",
    "recovery",
    "governance",
    "analytics",
    "observability",
    "logs",
    "query",
    "isolation",
    "measurements",
]

# The same class, so a check that catches it also catches what the shared helpers raise.
E2EError = StageError


@dataclass(frozen=True, kw_only=True)
class E2EConfig(StageConfig):
    """The stage a run works against, plus what only the suite asks: which checks run, and its deployment."""

    suite: Suite
    # The DeploymentContext `olf infra e2e run` resolved; the rotation drill re-applies the platform from it.
    deployment: Any = None
    # The Deployment Profile `-f` named; None where the project root's openlakeforge.yaml is the one.
    profile_file: Path | None = None
    # "core" skips the slow drills (FullAssertion.tier == "drill"); "all" runs them.
    checks: Checks = "all"
    # The groups of the full suite to run; empty runs every one.
    groups: tuple[Group, ...] = ()


@contextlib.contextmanager
def user_trust_environment(route: access.Route) -> Iterator[None]:
    """Sets what a user would set to point the olf CLI at a private CA (docs/reference/cli.md); used only where
    e2e drives the CLI's documented env contract."""
    wanted = {name: route.proxies["no_proxy"] for name in ("NO_PROXY", "no_proxy") if "no_proxy" in route.proxies}
    if isinstance(route.verify, str):
        wanted["REQUESTS_CA_BUNDLE"] = route.verify
    previous = {name: os.environ.get(name) for name in wanted}
    os.environ.update(wanted)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
