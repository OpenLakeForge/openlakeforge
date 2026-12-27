"""Typed provider-contract values handed to runtime consumers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from olf.common.contract_validation import ProviderContractError
from olf.common.profile import StageName
from olf.common.provider_contracts._validation import _stage_name

# What a stage runs when its persisted 3.0.0 contract predates the field: the Terraform module's default
# (modules/orchestration/dagster/variables.tf). Requiring the field would force a platform apply before any
# artifacts deploy, breaking the ADR 0002 lifecycle boundary.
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
        """The stage's code locations in contract order; an older contract resolves to the single merged one."""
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
        """Enabled stages with governance on, by name. Dashboard roots use `analytics_stages` instead (ADR 0011)."""
        return MappingProxyType({name: stage for name, stage in self.stages.items() if stage.governance is not None})

    @property
    def analytics_stages(self) -> Mapping[StageName, StageContract]:
        """Enabled stages with analytics on, by name: independent of governance (ADR 0011), so not `governed_stages`."""
        return MappingProxyType({name: stage for name, stage in self.stages.items() if stage.reporting is not None})
