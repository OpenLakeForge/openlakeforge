"""Typed provider-contract values handed to runtime consumers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from olf.common.contract_validation import ProviderContractError
from olf.common.profile import StageName
from olf.common.provider_contracts._validation import _stage_name

# What a stage runs when its contract predates the field. A platform applied
# before the field existed has a persisted 3.0.0 orchestration object with only the two
# refs, and its Dagster release is running the Terraform module's own default
# (modules/orchestration/dagster/variables.tf). Requiring the field instead
# would make every artifacts-phase deploy against that state demand a platform
# apply first, which is the lifecycle boundary ADR 0002 exists to hold.
_LEGACY_CODE_LOCATIONS = (
    MappingProxyType({"name": "openlakeforge-dagster", "definitions_module": "lakehouse_code.pipelines.definitions"}),
)


@dataclass(frozen=True)
class CodeLocation:
    """One Dagster user-code deployment: its in-cluster name and its module."""

    name: str
    definitions_module: str


@dataclass(frozen=True)
class SharedPlatformContract:
    """Provider-owned services that must not be repeated for every stage."""

    values: Mapping[str, Mapping[str, Any]]


@dataclass(frozen=True)
class StageContract:
    """One selected stage's provider bindings and runtime environment shape."""

    name: StageName
    namespace: str
    storage: Mapping[str, Any]
    catalog: Mapping[str, Any]
    query: Mapping[str, Any]
    orchestration: Mapping[str, Any]
    activation: Mapping[str, Any]
    endpoints: Mapping[str, Any]
    runtime_identity: Mapping[str, Any]
    reporting: Mapping[str, Any] | None
    governance: Mapping[str, Any] | None
    shared: SharedPlatformContract

    @property
    def code_locations(self) -> tuple[CodeLocation, ...]:
        """The stage's Dagster code locations, in contract order.

        A contract that predates the field (a v3 document emitted before
        the field) resolves to the single merged location those platforms are
        actually running, so a code commit can still deploy against Terraform
        state nobody has re-applied.
        """
        return tuple(
            CodeLocation(name=entry["name"], definitions_module=entry["definitions_module"])
            for entry in self.orchestration.get("code_locations", _LEGACY_CODE_LOCATIONS)
        )


@dataclass(frozen=True)
class ProviderContracts:
    """A provider contract that can expose only explicitly enabled stages."""

    schema_version: str
    deployment: Mapping[str, Any]
    shared: SharedPlatformContract
    stages: Mapping[StageName, StageContract]

    def for_stage(self, stage: StageName | str | None = None) -> StageContract:
        if stage is None:
            raise ProviderContractError("native provider-contract v3 requires an explicit stage")
        stage_name = _stage_name(stage)
        try:
            return self.stages[stage_name]
        except KeyError as exc:
            raise ProviderContractError(f"provider contract has no enabled {stage_name.value!r} stage") from exc

    @property
    def governed_stages(self) -> Mapping[StageName, StageContract]:
        """Every enabled stage whose governance capability is on, keyed by
        stage name. `bootstrap_inputs` loops over it for the database and
        pipeline roots (catalog.catalog_name,
        orchestration.pipeline_service_name).

        Not for dashboard roots -- see `analytics_stages`. Analytics and
        governance are independent per-stage capabilities (ADR 0011), so the
        two sets differ whenever a stage enables one and not the other."""
        return MappingProxyType({name: stage for name, stage in self.stages.items() if stage.governance is not None})

    @property
    def analytics_stages(self) -> Mapping[StageName, StageContract]:
        """Every enabled stage whose analytics capability is on, keyed by
        stage name. Separate from `governed_stages` because the capabilities
        are independent: with governance on DEV and analytics on PROD, looping
        the governed set alone would register DEV's services and silently skip
        `superset_prod`, which is the one Superset root that exists. Terraform
        already draws this distinction -- main.tf selects the Superset
        connection from `analytics_stages`, not the governed set."""
        return MappingProxyType({name: stage for name, stage in self.stages.items() if stage.reporting is not None})
