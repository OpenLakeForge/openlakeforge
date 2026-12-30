from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from olf.infra.e2e import _durability as durability
from olf.infra.e2e._shell import E2EError

SECRET = "s3cr3t-value-0123456789abcdef"


def _sources(**overrides: Any) -> durability.Sources:
    state: dict[str, Any] = {
        "tables": lambda: {
            "gold.orders": {"rows": 100, "snapshot_id": "111"},
            "silver.orders": {"rows": 120, "snapshot_id": "222"},
        },
        "dagster_runs": lambda: ["run-a", "run-b"],
        "dashboards": lambda: ["uuid-1"],
        "entities": lambda: ["sales", "svc.db.gold.orders"],
        "search_hits": lambda: 7,
        "activation": lambda: {"activations/dev/ACTIVE.json": "sha256:abc"},
        "objects": lambda: {"gold-bucket/a.parquet": 10, "ops/ACTIVE.json": 5},
    }
    return durability.Sources(**{**state, **overrides})


def test_an_unchanged_stage_verifies_clean_through_a_file(tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    durability.write_baseline(durability.capture(_sources(), stage="dev"), path, {})

    assert durability.verify(durability.load_baseline(path), _sources()) == []


def test_new_state_is_not_a_difference() -> None:
    baseline = durability.capture(_sources(), stage="dev")

    later = _sources(dagster_runs=lambda: ["run-a", "run-b", "run-c"], objects=lambda: {**_sources().objects(), "x": 1})

    assert durability.verify(baseline, later) == []


def test_a_removed_run_and_a_changed_snapshot_are_both_reported() -> None:
    baseline = durability.capture(_sources(), stage="dev")
    after = _sources(
        dagster_runs=lambda: ["run-a"],
        tables=lambda: {
            "gold.orders": {"rows": 100, "snapshot_id": "999"},
            "silver.orders": {"rows": 120, "snapshot_id": "222"},
        },
    )

    assert durability.verify(baseline, after) == [
        "table gold.orders changed its current snapshot: 111 before, 999 now",
        "Dagster run run-b is missing",
    ]


def test_every_kind_of_loss_is_reported() -> None:
    baseline = durability.capture(_sources(), stage="dev")
    after = _sources(
        tables=lambda: {"silver.orders": {"rows": 5, "snapshot_id": "222"}},
        dashboards=lambda: [],
        entities=lambda: ["sales"],
        search_hits=lambda: 0,
        activation=lambda: {},
        objects=lambda: {"gold-bucket/a.parquet": 11},
    )

    assert durability.verify(baseline, after) == [
        "table gold.orders is missing",
        "table silver.orders has fewer rows: 120 before, 5 now",
        "Superset dashboard uuid-1 is missing",
        "OpenMetadata entity svc.db.gold.orders is missing",
        "OpenMetadata search finds nothing; it found 7 hits before",
        "activation pointer activations/dev/ACTIVE.json was sha256:abc, now None",
        "object gold-bucket/a.parquet changed size: 10 bytes before, 11 now",
        "object ops/ACTIVE.json is missing",
    ]


def test_status_objects_rewritten_on_a_schedule_may_change_size_but_not_vanish() -> None:
    # The quality reconciler rewrote its summary (drill run 45879771136) and a run's sync state (run 45887371644)
    # between capture and verify.
    summary = "ops/activations/dev/quality-sync/summary.json"
    run_state = "ops/activations/dev/quality-sync/state/sales/order_revenue/run-1.json"
    state = "ops/alerts/state/v1/state.json"
    before = {summary: 411, run_state: 10011, state: 900, "ops/ACTIVE.json": 5}
    baseline = durability.capture(_sources(objects=lambda: before), stage="dev")

    after = {summary: 412, run_state: 9340, state: 950, "ops/ACTIVE.json": 6}
    assert durability.verify(baseline, _sources(objects=lambda: after)) == [
        "object ops/ACTIVE.json changed size: 5 bytes before, 6 now"
    ]
    assert durability.verify(baseline, _sources(objects=lambda: {summary: 411, state: 950, "ops/ACTIVE.json": 5})) == [
        f"object {run_state} is missing"
    ]


def test_a_source_that_cannot_be_read_is_a_difference_not_a_crash() -> None:
    def unreachable() -> list[str]:
        raise E2EError("Superset endpoint did not become reachable.")

    baseline = durability.capture(_sources(), stage="dev")

    assert durability.verify(baseline, _sources(dashboards=unreachable)) == [
        "the stage could not be read: Superset endpoint did not become reachable."
    ]


def test_a_capture_that_exposes_a_secret_is_not_written(tmp_path: Path) -> None:
    path = tmp_path / "baseline.json"
    leaking = _sources(entities=lambda: [f"svc.{SECRET}"])

    with pytest.raises(E2EError) as raised:
        durability.write_baseline(durability.capture(leaking, stage="dev"), path, {"ns/secret/key": SECRET})

    assert "the durability baseline contains the value of Secret ns/secret/key" in str(raised.value)
    assert SECRET not in str(raised.value)
    assert not path.exists()


def test_an_unreadable_or_foreign_file_is_not_a_baseline(tmp_path: Path) -> None:
    other = tmp_path / "other.json"
    other.write_text('{"version": 99}')

    with pytest.raises(E2EError, match="cannot read the durability baseline"):
        durability.load_baseline(tmp_path / "missing.json")
    with pytest.raises(E2EError, match="not a version 1 durability baseline"):
        durability.load_baseline(other)


def test_a_slim_stage_never_contacts_superset_or_openmetadata(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_a: Any) -> Any:
        raise AssertionError("a service the stage does not run was contacted")

    monkeypatch.setattr(durability, "configured_layers", lambda _cfg: {"analytics": False, "governance": False})
    for reader in ("_dashboards", "_entities", "_search_hits"):
        monkeypatch.setattr(durability, reader, forbidden)
    monkeypatch.setattr(durability, "_tables", lambda _cfg: {})
    monkeypatch.setattr(durability, "_dagster_runs", lambda _cfg: ["run-a"])
    monkeypatch.setattr(durability, "_activation", lambda _cfg, _stage: {})
    monkeypatch.setattr(durability, "_objects", lambda _cfg, _stage: {})
    cfg: Any = SimpleNamespace(environ={})

    baseline = durability.capture(durability.cluster_sources(cfg), stage="dev")

    assert baseline["superset"] == {"dashboards": []}
    assert baseline["openmetadata"] == {"entities": [], "search_hits": 0}
    assert durability.verify(baseline, durability.cluster_sources(cfg)) == []


def test_the_dashboard_list_is_followed_to_its_last_page() -> None:
    pages = {0: [f"{n:032x}" for n in range(100)], 1: [f"{n:032x}" for n in range(100, 150)]}
    asked: list[int] = []

    def get_page(query: dict[str, Any]) -> dict[str, Any]:
        asked.append(query["page"])
        return {"count": 150, "result": [{"uuid": uuid.upper()} for uuid in pages[query["page"]]]}

    assert durability.dashboard_uuids(get_page) == pages[0] + pages[1]
    assert asked == [0, 1]


def test_the_current_snapshot_is_the_main_ref_not_the_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    sql: list[str] = []
    monkeypatch.setattr(durability, "trino_query", lambda _cfg, query: sql.append(query) or "42\n")

    assert durability._current_snapshot(cast(Any, None), 'c.s."t$refs"') == "42"
    assert sql == ["SELECT snapshot_id FROM c.s.\"t$refs\" WHERE name = 'main'"]

    monkeypatch.setattr(durability, "trino_query", lambda _cfg, _query: "")
    assert durability._current_snapshot(cast(Any, None), 'c.s."t$refs"') == ""


class _FakeOpenMetadata:
    def list_domains(self) -> list[tuple[str, str]]:
        return [("sales_orders", "")]

    def list_data_products(self) -> list[Any]:
        return [SimpleNamespace(name="sales_orders")]

    def request(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"data": [{"fullyQualifiedName": "svc.db.gold.orders"}]}


def test_a_lost_data_product_is_not_hidden_by_a_domain_of_the_same_name(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def fake_client(_cfg: Any) -> Iterator[tuple[Any, None]]:
        yield _FakeOpenMetadata(), None

    monkeypatch.setattr(durability, "openmetadata_client", fake_client)
    monkeypatch.setattr(durability, "_login", lambda *_a: None)
    cfg: Any = SimpleNamespace(environ={"OPENLAKEFORGE_CATALOG_DATABASE_FQN": "svc.db"})

    entities = durability._entities(cfg)

    assert entities == ["domain:sales_orders", "dataProduct:sales_orders", "table:svc.db.gold.orders"]
    baseline = durability.capture(_sources(entities=lambda: entities), stage="dev")
    lost_product = _sources(entities=lambda: [e for e in entities if e != "dataProduct:sales_orders"])
    assert durability.verify(baseline, lost_product) == ["OpenMetadata entity dataProduct:sales_orders is missing"]


def _lake_with_only_the_default_product(monkeypatch: pytest.MonkeyPatch, *, gold_rows: str) -> None:
    """Trino answers as after the smoke suite: the default product's Silver and Gold hold tables, nothing else does."""
    from conftest import E2E_INVENTORY

    from olf.infra.e2e import _trino

    product = E2E_INVENTORY.default_product
    domain = E2E_INVENTORY.domain_for_product(product)
    tables = {
        domain.silver_namespace: [entity.name for entity in E2E_INVENTORY.floe_entities(domain)][:1],
        product.gold_namespace: ["mart"],
    }
    monkeypatch.setattr(_trino, "load_provider_contracts_or_raise", lambda _cfg: {})
    monkeypatch.setattr(_trino, "check_trino_catalog", lambda _cfg: None)
    monkeypatch.setattr(_trino, "trino_query", lambda _cfg, sql: "\n".join(tables.get(sql.rsplit(".", 1)[-1], [])))
    monkeypatch.setattr(_trino, "trino_scalar", lambda _cfg, _sql: gold_rows)
    monkeypatch.setattr(durability, "cluster_sources", lambda _cfg: _sources())
    monkeypatch.setattr(durability, "secret_values", lambda _cfg: {})


def test_a_lake_loaded_by_the_smoke_suite_can_be_captured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from conftest import E2E_INVENTORY, e2e_cfg

    # The upgrade drill loads data with the smoke suite: other domains and products stay empty.
    assert len(E2E_INVENTORY.domains) > 1
    _lake_with_only_the_default_product(monkeypatch, gold_rows="5")

    durability.capture_to_file(e2e_cfg(tmp_path, suite="smoke"), tmp_path / "baseline.json")

    assert (tmp_path / "baseline.json").exists()


def test_a_lake_whose_default_product_never_reached_gold_is_not_captured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from conftest import e2e_cfg

    _lake_with_only_the_default_product(monkeypatch, gold_rows="0")

    with pytest.raises(E2EError, match="to contain rows"):
        durability.capture_to_file(e2e_cfg(tmp_path, suite="smoke"), tmp_path / "baseline.json")
    assert not (tmp_path / "baseline.json").exists()


def test_an_upgrade_that_activates_a_new_revision_loses_nothing() -> None:
    # The upgrade's reconcile deploy rebuilds the project image with the new runtime and activates it.
    baseline = durability.capture(_sources(), stage="dev")
    after = _sources(activation=lambda: {"activations/dev/ACTIVE.json": "sha256:def"})

    assert durability.verify(baseline, after) == []


@pytest.mark.parametrize(
    ("env", "via"),
    [("local", "port-forward"), ("onprem", "port-forward"), ("scaleway", "direct"), ("ovhcloud", "direct")],
)
def test_a_managed_store_is_listed_at_its_endpoint(monkeypatch: pytest.MonkeyPatch, env: str, via: str) -> None:
    opened: list[tuple[str, str]] = []

    class Store:
        def get_paginator(self, _name: str) -> Store:
            return self

        def paginate(self, *, Bucket: str) -> list[dict[str, Any]]:  # noqa: N803
            return [{"Contents": [{"Key": "a", "Size": len(Bucket)}]}]

    @contextmanager
    def fake_client(transport: str, bucket: str, **_kw: Any) -> Iterator[Store]:
        opened.append((transport, bucket))
        yield Store()

    storage: dict[str, Any] = {layer: {"bucket_name": layer} for layer in durability.LAYERS}
    if env == "onprem":
        storage |= {"endpoint": "http://seaweedfs-s3.olf-system:8333", "s3_service_name": "seaweedfs-s3"}
    contracts = {"stages": {"dev": {"storage": storage}}, "shared": {"ops_storage": {"bucket_name": "ops"}}}
    monkeypatch.setattr(durability, "artifact_storage_client", fake_client)
    monkeypatch.setattr(durability, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    cfg: Any = SimpleNamespace(env=env, environ={})

    assert durability._objects(cfg, "dev") == {"bronze/a": 6, "silver/a": 6, "gold/a": 4, "ops/a": 3}
    assert opened == [(via, "ops")]


def test_a_bucket_that_cannot_be_listed_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    from botocore.exceptions import ClientError

    class Store:
        def get_paginator(self, _name: str) -> Store:
            return self

        def paginate(self, *, Bucket: str) -> list[dict[str, Any]]:  # noqa: N803
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "ListObjectsV2")

    contracts = {
        "stages": {"dev": {"storage": {layer: {"bucket_name": layer} for layer in durability.LAYERS}}},
        "shared": {"ops_storage": {"bucket_name": "ops"}},
    }
    monkeypatch.setattr(durability, "artifact_storage_client", lambda *_a, **_k: nullcontext(Store()))
    monkeypatch.setattr(durability, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    cfg: Any = SimpleNamespace(env="ovhcloud", environ={})

    with pytest.raises(E2EError, match="could not list bucket 'bronze'.*AccessDenied"):
        durability._objects(cfg, "dev")


def test_a_baseline_taken_with_trino_verifies_without_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from conftest import E2E_INVENTORY, e2e_cfg

    from olf.infra.e2e import _trino

    silver = {domain.silver_namespace for domain in E2E_INVENTORY.domains}
    gold = {product.gold_namespace for product in E2E_INVENTORY.products}
    snapshot_id = 8_113_222_333_444_555_666

    def cfg(coordinator: dict[str, str]):
        return dataclasses.replace(
            e2e_cfg(tmp_path),
            environ={"OPENLAKEFORGE_QUERY_TRINO_CATALOG": "lakehouse_dev"},
            provider_contracts={"stages": {"dev": {"query": coordinator}}},
        )

    monkeypatch.setattr(_trino, "trino_query", lambda _cfg, _sql: "t\n")
    monkeypatch.setattr(durability, "trino_scalar", lambda _cfg, _sql: "5")
    monkeypatch.setattr(durability, "trino_query", lambda _cfg, _sql: f"{snapshot_id}\n")
    table = _trino.CatalogTable(1, 5, str(snapshot_id), None, "", 0, [])
    monkeypatch.setattr(_trino, "catalog_states", lambda _cfg, schemas: {schema: {"t": table} for schema in schemas})

    with_trino = durability._tables(cfg({}))

    assert set(with_trino) == {f"{schema}.t" for schema in silver | gold}
    assert durability._tables(cfg({"coordinator": "none"})) == with_trino


def test_your_own_store_is_listed_with_the_key_in_the_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    class Store:
        def get_paginator(self, _name: str) -> Store:
            return self

        def paginate(self, *, Bucket: str) -> list[dict[str, Any]]:  # noqa: N803
            return [{"Contents": [{"Key": "a", "Size": 1}]}]

    @contextmanager
    def cluster_key_client(_cfg: Any) -> Iterator[tuple[Store, str]]:
        yield Store(), "ops"

    def needs_an_exported_key(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("the operator's environment or a SeaweedFS service was used")

    storage: dict[str, Any] = {layer: {"bucket_name": layer} for layer in durability.LAYERS}
    storage["endpoint"] = "https://s3.customer.test"
    contracts = {"stages": {"dev": {"storage": storage}}, "shared": {"ops_storage": {"bucket_name": "ops"}}}
    monkeypatch.setattr(durability, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    monkeypatch.setattr(durability, "ops_bucket_client", cluster_key_client)
    monkeypatch.setattr(durability, "artifact_storage_client", needs_an_exported_key)
    cfg: Any = SimpleNamespace(env="onprem", environ={})

    assert durability._objects(cfg, "dev") == {"bronze/a": 1, "silver/a": 1, "gold/a": 1, "ops/a": 1}
