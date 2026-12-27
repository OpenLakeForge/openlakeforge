"""Descriptors, deployers and Gold models shared by the governance metadata tests."""

from pathlib import Path

import pytest
from conftest import write_floe_entity
from fake_openmetadata import FakeOpenMetadata
from openlakeforge_services.governance import MetadataDeployer
from openlakeforge_services.metadata_reconciler import MetadataConfig
from openlakeforge_services.openmetadata import OpenMetadataClient

GOLD = "polaris.lakehouse_dev.order_revenue_gold"


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def step(self, message: str) -> None:
        self.messages.append(("step", message))

    def info(self, message: str) -> None:
        self.messages.append(("info", message))

    def warn(self, message: str) -> None:
        self.messages.append(("warn", message))


def _descriptors(root: Path) -> list[Path]:
    """One domain, one product, one Bronze resource, written where any caller might keep them."""
    (root / "bronze" / "crm").mkdir(parents=True)
    source = root / "bronze" / "crm" / "source.yaml"
    source.write_text(
        "apiVersion: openlakeforge.io/v1beta1\nkind: Source\nname: crm\ndisplayName: CRM\n"
        "description: crm source.\nstatus: active\nresources:\n  - name: orders\n    description: Raw sales orders.\n"
    )
    governance = root / "governance.yml"
    governance.write_text(
        "apiVersion: openlakeforge.io/v1beta2\nkind: Governance\n"
        "domains:\n  - name: sales\n    displayName: Sales\n    description: Sales domain\n"
        "    products:\n      - id: order_revenue\n        displayName: Sales Order Revenue\n"
        "        description: Revenue from orders.\n"
    )
    write_floe_entity(root, "sales", "orders", "crm")
    return [governance, source]


def _deployer(
    root: Path,
    *,
    allow_missing_assets: bool,
    progress: _Recorder,
    descriptor_paths: list[Path] | None = None,
    revision: str = "rev1",
    gold_root: str = GOLD,
) -> MetadataDeployer:
    config = MetadataConfig(
        base_url="http://openmetadata",
        admin_email="admin@example.org",
        admin_password="secret",
        allow_missing_assets=allow_missing_assets,
        catalog_service="polaris",
        catalog_database="lakehouse_dev",
        catalog_database_fqn="polaris.lakehouse_dev",
        catalog_silver_schema_fqns={"sales": "polaris.lakehouse_dev.sales_silver"},
        catalog_gold_schema_fqns={"order_revenue": gold_root},
        storage_service="seaweedfs",
        storage_display_name="SeaweedFS S3",
        storage_endpoint="http://seaweedfs-s3:8333",
        storage_region="us-east-1",
        storage_bronze_bucket="lakehouse-bronze",
        storage_silver_bucket="lakehouse-silver",
        storage_gold_bucket="lakehouse-gold",
    )
    # A token on the client means the deployer never logs in with the admin password.
    return MetadataDeployer(
        config,
        OpenMetadataClient(config.base_url, token="bot-token"),
        descriptor_paths=_descriptors(root) if descriptor_paths is None else descriptor_paths,
        rerun_hint="then run it again.",
        revision=revision,
        progress=progress,
    )


GOVERNANCE = """\
apiVersion: openlakeforge.io/v1beta2
kind: Governance
domains:
  - name: sales
    displayName: Sales
    description: Sales domain
    domainType: Consumer-aligned
    owner: {type: team, ref: sales_data}
    experts: [{type: user, ref: finance_analyst}]
    classification: Internal
    products:
      - id: order_revenue
        displayName: Sales Order Revenue
        description: Revenue from orders.
        type: REPORTS
        tier: Tier2
        lifecycle: PRODUCTION
        classification: Confidential
        reviewers: [{type: user, ref: finance_lead}]
        termsOfUse: {allowed: [internal_reporting], prohibited: [external_redistribution]}
"""


def _fake(*, org_owner: bool = False) -> FakeOpenMetadata:
    fake = FakeOpenMetadata()
    fake.seed("teams", "sales_data", {"teamType": "Organization" if org_owner else "Group"})
    for name in ("finance_analyst", "finance_lead"):
        fake.seed("users", name, {})
    fake.seed("tags", "Tier.Tier1", {})
    fake.seed("tags", "Tier.Tier2", {})
    fake.seed("tags", "Tier.Tier3", {})
    fake.seed("tables", f"{GOLD}.order_revenue", {"columns": [{"name": "revenue", "description": "from dbt"}]})
    return fake


def _deploy(
    root: Path, fake: FakeOpenMetadata, monkeypatch: pytest.MonkeyPatch, revision: str = "rev1"
) -> MetadataDeployer:
    paths = _descriptors(root)
    paths[0].write_text(GOVERNANCE)
    model = root / "gold" / "models" / "order_revenue" / "order_revenue.sql"
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_text("select 1")
    deployer = _deployer(
        root, allow_missing_assets=False, progress=_Recorder(), descriptor_paths=paths, revision=revision
    )
    monkeypatch.setattr(deployer.client, "request", fake.request)
    deployer.deploy()
    return deployer


def _model(root: Path, product: str, name: str, sql: str) -> None:
    folder = root / "lakehouse_code" / "gold" / "models" / product
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.sql").write_text(sql, encoding="utf-8")


def _schema(root: Path, product: str, **access: str) -> None:
    folder = root / "lakehouse_code" / "gold" / "models" / product
    folder.mkdir(parents=True, exist_ok=True)
    models = "".join(f"  - name: {name}\n    access: {level}\n" for name, level in access.items())
    (folder / "schema.yml").write_text(f"version: 2\nmodels:\n{models}", encoding="utf-8")
