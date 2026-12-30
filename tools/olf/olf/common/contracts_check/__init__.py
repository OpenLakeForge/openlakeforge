"""Behavioral provider-contract validation for `olf contracts check`.

Structured checks: parsed Terraform HCL, the canonical domain model plus
JSON Schema, the Floe project layout and parsed Helm values. There is no shell to
cover — `olf check structure` rejects tracked `.sh` files (ADR 0008 D2). Deploy
phase ordering is covered separately by
`tools/olf/tests/infra/test_deployment_engine.py`, not by this module.
"""

from __future__ import annotations

from pathlib import Path

from olf.common.contracts_check._alert_policy import _check_alert_policy_conformance
from olf.common.contracts_check._descriptors import (
    _check_deployment_profile_schema_conformance,
    _check_descriptor_schema_conformance,
    descriptor_schema_errors,
    profile_schema_errors,
)
from olf.common.contracts_check._glossary import _check_glossary_conformance
from olf.common.contracts_check._governance import (
    _check_gold_roles,
    _check_governance_conformance,
    _check_product_dependencies,
)
from olf.common.contracts_check._hcl import _check_hcl_phase_two_invariants, _check_hcl_structured_contracts
from olf.common.contracts_check._job_profiles import _check_job_profiles
from olf.common.contracts_check._maintenance_policy import _check_maintenance_policy
from olf.common.contracts_check._rendered import (
    _check_floe_contract_structure,
    _check_helm_values_as_data,
    _check_silver_load_modes,
)
from olf.common.contracts_check._report import CheckResult, ContractsCheckReport
from olf.common.contracts_check._semantic import _check_semantic_models

__all__ = [
    "CheckResult",
    "ContractsCheckReport",
    "descriptor_schema_errors",
    "profile_schema_errors",
    "run_contracts_check",
]


def run_contracts_check(
    repo_root: str | Path = ".", *, distribution_root: str | Path | None = None, strict: bool = False
) -> ContractsCheckReport:
    """Run every behavioral contract check against `repo_root`.

    `distribution_root` is where the immutable platform payload lives —
    `infra/terraform`, `infra/helm`, `docs/schema` — and
    defaults to `repo_root` for a source checkout, where the two coincide. An
    installed project's `repo_root` has only `lakehouse_code/` (ADR 0009), so
    every payload-owned check below runs against `distribution_root` instead;
    the Floe project under `lakehouse_code/silver/` remains project-owned and
    always reads from `repo_root`.

    `strict` additionally requires every product to resolve an owner, a tier
    and a lifecycle; without it those governance fields are optional.
    """
    root = Path(repo_root).resolve()
    if not root.is_dir():
        raise ValueError(f"repo root does not exist: {root}")
    dist_root = Path(distribution_root).resolve() if distribution_root is not None else root

    report = ContractsCheckReport()
    report.results.append(_check_descriptor_schema_conformance(root, schema_root=dist_root / "docs" / "schema"))
    report.results.append(_check_governance_conformance(root, schema_root=dist_root / "docs" / "schema", strict=strict))
    report.results.append(_check_product_dependencies(root))
    report.results.append(_check_gold_roles(root))
    report.results.append(_check_glossary_conformance(root, schema_root=dist_root / "docs" / "schema"))
    report.results.append(_check_semantic_models(root, schema_root=dist_root / "docs" / "schema"))
    report.results.append(_check_alert_policy_conformance(root, schema_root=dist_root / "docs" / "schema"))
    report.results.append(_check_job_profiles(root, distribution_root=dist_root))
    report.results.append(_check_maintenance_policy(root, schema_root=dist_root / "docs" / "schema"))
    report.results.append(
        _check_deployment_profile_schema_conformance(
            root, schema_root=dist_root / "docs" / "schema", distribution_root=dist_root
        )
    )
    report.results.append(_check_hcl_structured_contracts(dist_root))
    report.results.append(_check_hcl_phase_two_invariants(dist_root))
    report.results.append(_check_floe_contract_structure(root))
    report.results.append(_check_silver_load_modes(root))
    report.results.append(_check_helm_values_as_data(dist_root))
    return report
