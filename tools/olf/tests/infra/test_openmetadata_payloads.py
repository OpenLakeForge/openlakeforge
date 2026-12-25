from pathlib import Path

from openlakeforge_services import governance_payloads as governance


def _domain(**overrides: object) -> governance.DomainSpec:
    fields = {
        "descriptor_path": Path("governance.yml"),
        "name": "sales",
        "display_name": "Sales",
        "description": "Sales domain",
        "silver_tables": ("orders",),
        "bronze": (),
        "products": (),
    }
    return governance.DomainSpec(**{**fields, **overrides})


def test_domain_payload_carries_the_governance_description_unchanged() -> None:
    payload = governance.domain_payload(_domain())

    assert payload == {
        "name": "sales",
        "displayName": "Sales",
        "domainType": "Source-aligned",
        "description": "Sales domain",
    }


def test_a_domain_without_description_has_an_empty_description() -> None:
    assert governance.domain_payload(_domain(description=""))["description"] == ""


def test_product_payload_names_its_domain() -> None:
    product = governance.ProductSpec(
        id="order_revenue",
        display_name="Sales Order Revenue",
        description="Revenue from orders.",
        domain_name="sales",
        gold_tables=("mart_order_revenue_by_day",),
    )

    assert governance.product_payload(product) == {
        "name": "order_revenue",
        "displayName": "Sales Order Revenue",
        "description": "Revenue from orders.",
        "domains": ["sales"],
    }
