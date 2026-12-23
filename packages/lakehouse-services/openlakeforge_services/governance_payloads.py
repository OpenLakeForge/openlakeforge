"""What a deploy writes to OpenMetadata: the constants, specs and payload builders, with no client calls."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import Any

from openlakeforge_core import GOLD_ROLE_CLASSIFICATION, Domain, Product, ProductSla
from openlakeforge_core.governance import EntityRef

# `lifecycleStage` is ignored on write by OpenMetadata 1.13.6 (200, value unchanged), so the lifecycle and the
# terms of use live in custom properties on the data product. See docs/testing/openmetadata-governance-findings.md.
LIFECYCLE_PROPERTY = "olfLifecycle"
TERMS_PROPERTY = "olfTermsOfUse"
FRESHNESS_POLICY_PROPERTY = "olfFreshnessPolicy"
PRODUCT_PROPERTIES = (
    (LIFECYCLE_PROPERTY, "Lifecycle stage declared in governance.yml; the native lifecycleStage is not writable."),
    (TERMS_PROPERTY, "Terms of use declared in governance.yml, as JSON with `allowed` and `prohibited` lists."),
    (
        FRESHNESS_POLICY_PROPERTY,
        "The SLA declared in governance.yml, as JSON: the exact maximumAge plus readyBy, timezone, schedule and "
        "gracePeriod, which DataProduct.sla has no place for.",
    ),
)
SENSITIVITY_CLASSIFICATION = "DataSensitivity"
SENSITIVITY_DESCRIPTION = (
    "Data sensitivity declared in governance.yml. Metadata only: it does not grant or revoke access."
)
GOLD_ROLE_DESCRIPTION = (
    "Role of a Gold table, derived from its dbt model name prefix or meta.openlakeforge.role. Metadata only."
)
# Classifications OLF provisions itself, each mutually exclusive: a table holds one role, a product one sensitivity.
OLF_CLASSIFICATIONS = {
    SENSITIVITY_CLASSIFICATION: SENSITIVITY_DESCRIPTION,
    GOLD_ROLE_CLASSIFICATION: GOLD_ROLE_DESCRIPTION,
}


# The classifications a deploy writes and drift compares; any other tag on an entity belongs to a person.
OLF_TAG_CLASSIFICATIONS = ("Tier", SENSITIVITY_CLASSIFICATION, GOLD_ROLE_CLASSIFICATION)


def olf_tag_differences(entity: Mapping[str, Any], wanted: Sequence[str]) -> tuple[list[str], list[str]]:
    """The OLF-owned tags `entity` lacks and the ones it holds beyond `wanted`, both sorted.

    Glossary terms share the `<name>.<term>` shape, so only classification labels count. A derived label counts as
    held, as it does for `tag_operations`, so a deploy never reports as missing what it will not write; it is not
    ours to call extra.
    """
    labels = [
        tag
        for tag in entity.get("tags") or []
        if isinstance(tag, Mapping) and tag.get("source", "Classification") == "Classification"
    ]
    held = {tag["tagFQN"] for tag in labels}
    missing = sorted(set(wanted) - held)
    extra = sorted(
        {
            tag["tagFQN"]
            for tag in labels
            if tag.get("labelType") != "Derived"
            and tag["tagFQN"].partition(".")[0] in OLF_TAG_CLASSIFICATIONS
            and tag["tagFQN"] not in wanted
        }
    )
    return missing, extra


@dataclass(frozen=True)
class BronzeContainer:
    """One Bronze resource, landed at `<bucket>/<source>/<resource>`, to register under the storage service."""

    source: str
    resource: str
    description: str


@dataclass(frozen=True, kw_only=True)
class ProductSpec(Product):
    """One data product of the inventory, with what only a deploy knows about it."""

    gold_tables: tuple[str, ...]
    consumes_from: tuple[str, ...] = ()
    gold_roles: Mapping[str, str] = dataclass_field(default_factory=dict)
    # Gold models whose role cannot be resolved; `olf check contracts` refuses them, a deploy only reports them.
    role_problems: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class DomainSpec(Domain):
    """One domain of the inventory, its Silver tables and the Bronze resources they read."""

    products: tuple[ProductSpec, ...]
    silver_tables: tuple[str, ...]
    bronze: tuple[BronzeContainer, ...]


def domain_payload(domain: DomainSpec) -> dict:
    return {
        "name": domain.name,
        "displayName": domain.display_name,
        "domainType": domain.domain_type or "Source-aligned",
        "description": domain.description,
    }


def tag_fqns(tier: str | None, classification: str | None) -> tuple[str, ...]:
    return tuple(
        fqn
        for fqn in (
            f"Tier.{tier}" if tier else "",
            f"{SENSITIVITY_CLASSIFICATION}.{classification}" if classification else "",
        )
        if fqn
    )


def _people(
    resolved: Mapping[EntityRef, dict],
    owner: EntityRef | None,
    experts: Sequence[EntityRef],
    reviewers: Sequence[EntityRef] = (),
) -> dict[str, list[dict]]:
    """The owner, experts and reviewers a descriptor names, as the references OpenMetadata stores; none declared
    means none written, so a person's own assignment survives."""
    named = {"owners": [owner] if owner else [], "experts": experts, "reviewers": reviewers}
    return {field: [resolved[ref] for ref in refs] for field, refs in named.items() if refs}


def _is_sla_path(path: str) -> bool:
    return path == "/sla" or path.startswith("/sla/")


def sla_payload(sla: ProductSla | None) -> dict[str, Any]:
    """The native `DataProduct.sla` fields OLF owns. `availability` and `responseTime` are not declared, so they
    are never written and a person's values stay."""
    if sla is None:
        return {}
    native: dict[str, Any] = {"tier": sla.tier}
    if sla.maximum_age_minutes is not None:
        native["dataFreshness"] = sla.maximum_age_minutes
    if sla.minimum_quality_score is not None:
        native["dataQuality"] = sla.minimum_quality_score
    return {"sla": native}


def freshness_policy(sla: ProductSla | None) -> str | None:
    """The declared SLA as stable JSON for the `olfFreshnessPolicy` property; None when none is declared.

    It holds every declared field, not only the ones with no native home. OpenMetadata 1.13.6's data product
    updater records no change for `sla` itself, so a PATCH that changed only `sla` could answer 200 and store
    nothing; an extension that moves with every SLA edit keeps the write recorded. It also keeps the exact ISO
    duration, which `dataFreshness` rounds up to minutes.
    """
    if sla is None:
        return None
    policy = {
        key: value
        for key, value in (
            ("tier", sla.tier),
            ("maximumAge", sla.maximum_age),
            ("readyBy", sla.ready_by),
            ("timezone", sla.timezone),
            ("schedule", sla.schedule),
            ("gracePeriod", sla.grace_period),
            ("minimumQualityScore", sla.minimum_quality_score),
        )
        if value is not None
    }
    return json.dumps(policy, sort_keys=True)


def _product_extension(product: ProductSpec) -> dict[str, str]:
    extension = {}
    policy = freshness_policy(product.sla)
    if policy:
        extension[FRESHNESS_POLICY_PROPERTY] = policy
    if product.lifecycle:
        extension[LIFECYCLE_PROPERTY] = product.lifecycle
    if product.terms_of_use:
        extension[TERMS_PROPERTY] = json.dumps(product.terms_of_use, sort_keys=True)
    return extension


def product_payload(product: ProductSpec) -> dict:
    return {
        "name": product.id,
        "displayName": product.display_name,
        "description": product.description,
        "domains": [product.domain_name],
    }


def _gold_models(lakehouse_root: Path, product_id: str) -> list[str]:
    """A product's Gold tables: one per dbt model, named by its file (no model sets an alias)."""
    models = lakehouse_root / "gold" / "models" / product_id
    return sorted({path.stem for path in models.rglob("*.sql")})
