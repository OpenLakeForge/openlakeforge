"""The `observed` section of a product's context: profile statistics from OpenMetadata and the observed SLA.

The OpenMetadata is the loopback one of the published tests, the Dagster the loopback one of the SLA tests, and the
project is the sample one (`sales_core` enables profiling as Internal; `order_revenue` does not).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import test_context_reads
from _alerting_fakes import FakeBucket
from _declared_fakes import publish_project, replaced
from conftest import Mint
from fastapi.testclient import TestClient
from test_context_published import SCHEMA, FakeEntities, _api
from test_context_reads import _client, _get
from test_health import ScheduledDagster
from test_reads import UNREACHABLE
from test_sla_routes import HOUR, _run, _schedule, _tags

from openlakeforge_platform_api import observed_reads
from openlakeforge_platform_api.settings import Settings

bucket = test_context_reads.bucket
viewer = test_context_reads.viewer

COVERED = ["dim_account", "dim_channel", "dim_date", "dim_product", "dim_promotion", "fct_order_lines"]
TABLES = "/api/v1/tables/"


def _ms(hours_ago: float) -> int:
    return int((time.time() - hours_ago * HOUR) * 1000)


def _profiles(fake: FakeEntities, *, hours_ago: float = 2) -> None:
    """A table profile for each covered table and a row for every column asked for, written `hours_ago` ago."""

    def answer(path: str) -> Any:
        if path.endswith("/tableProfile"):
            return {"data": [{"timestamp": _ms(hours_ago), "rowCount": 120.0}]}
        if path.endswith("/columnProfile"):
            row: dict[str, Any] = {
                "timestamp": _ms(hours_ago),
                "valuesCount": 120.0,
                "nullCount": 6.0,
                "nullProportion": 0.05,
                "distinctCount": 40.0,
            }
            if path.endswith(".net_amount/columnProfile"):
                row |= {"min": 1.5, "max": 980.0, "mean": 210.25}
            if path.endswith(".order_date/columnProfile"):
                row |= {"min": "2026-01-01", "max": "2026-11-27"}
            return {"data": [row]}
        return (404, {"message": "entity instance not found"})

    fake.fallback = answer


@pytest.fixture
def om() -> Iterator[FakeEntities]:
    fake = FakeEntities()
    _profiles(fake)
    yield fake
    fake.close()


@pytest.fixture
def dagster() -> Iterator[ScheduledDagster]:
    fake = ScheduledDagster()
    fake.jobs = [
        {"name": f"{product}_pipeline", "description": "", "tags": _tags(product)}
        for product in ("sales_core", "order_revenue")
    ]
    fake.schedules = [_schedule("sales_core"), _schedule("order_revenue")]
    fake.runs = [_run("sales_core", 10), _run("order_revenue", 9)]
    yield fake
    fake.close()


@pytest.fixture
def client(settings: Settings, bucket: FakeBucket, om: FakeEntities, dagster: ScheduledDagster) -> TestClient:
    return _api(settings, bucket, om, dagster_graphql_urls={"dev": f"{dagster.url}/graphql"})


def _observed(client: TestClient, viewer: dict, product: str = "sales_core") -> dict[str, Any]:
    return _get(client, f"products/{product}/context", viewer)["observed"]


def test_a_product_shows_the_statistics_of_each_profiled_table_with_when_they_were_taken(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    observed = _observed(client, viewer)

    assert observed["state"] == "ok"
    profiles = observed["profiles"]
    assert profiles["state"] == "ok" and profiles["tables_reason"] == ""
    assert [t["name"] for t in profiles["tables"]] == COVERED
    fact = next(t for t in profiles["tables"] if t["name"] == "fct_order_lines")
    assert fact["fqn"] == f"{SCHEMA}.fct_order_lines"
    assert fact["row_count"] == 120.0 and fact["stale"] is False
    taken = datetime.fromisoformat(fact["profiled_at"])
    assert abs((datetime.now(UTC) - taken).total_seconds() - 2 * HOUR) < 120
    assert profiles["as_of"] is not None
    columns = {c["name"]: c for c in fact["columns"]}
    assert columns["net_amount"]["minimum"] == 1.5 and columns["net_amount"]["maximum"] == 980.0
    assert columns["net_amount"]["mean"] == 210.25
    assert columns["order_date"]["minimum"] == "2026-01-01" and columns["order_date"]["maximum"] == "2026-11-27"
    assert columns["line_id"]["null_proportion"] == 0.05 and columns["line_id"]["distinct_count"] == 40.0
    assert columns["line_id"]["minimum"] is None


def test_profiles_are_read_with_the_callers_own_token(
    client: TestClient, om: FakeEntities, mint: Mint, viewer: dict
) -> None:
    _observed(client, viewer)

    reads = [request for request in om.seen if request["path"].startswith(TABLES)]
    assert reads and len({request["authorization"] for request in reads}) == 1
    assert all(request["authorization"].startswith("Bearer ") for request in reads)


def test_a_profile_older_than_the_refresh_is_returned_as_stale_not_as_current(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    _profiles(om, hours_ago=72)

    profiles = _observed(client, viewer)["profiles"]

    assert profiles["state"] == "ok"
    assert {t["stale"] for t in profiles["tables"]} == {True}
    assert all(t["row_count"] == 120.0 for t in profiles["tables"])


def test_a_column_the_profiler_wrote_no_row_for_carries_no_numbers(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    standard = om.fallback

    def without_cost_amount(path: str) -> Any:
        if path.endswith(".cost_amount/columnProfile"):
            return {"data": []}
        return standard(path)

    om.fallback = without_cost_amount

    fact = next(t for t in _observed(client, viewer)["profiles"]["tables"] if t["name"] == "fct_order_lines")
    cost = next(c for c in fact["columns"] if c["name"] == "cost_amount")

    assert cost["profiled_at"] is None
    assert [cost[key] for key in ("values_count", "null_proportion", "distinct_count", "minimum", "maximum")] == [
        None
    ] * 5
    assert fact["stale"] is False


def test_a_product_reclassified_as_confidential_shows_no_extremum_even_if_old_rows_hold_one(
    settings: Settings, om: FakeEntities, dagster: ScheduledDagster, viewer: dict
) -> None:
    """The profiler keeps old rows: min, max and mean stored while the product was Internal are not for a
    Confidential one. `om` still answers them for every column."""
    confidential = FakeBucket()
    publish_project(
        confidential,
        edit=replaced("descriptors", "governance.yml", "classification: Internal", "classification: Confidential"),
    )
    client = _api(settings, confidential, om, dagster_graphql_urls={"dev": f"{dagster.url}/graphql"})

    fact = next(t for t in _observed(client, viewer)["profiles"]["tables"] if t["name"] == "fct_order_lines")
    net_amount = next(c for c in fact["columns"] if c["name"] == "net_amount")

    assert net_amount["minimum"] is None and net_amount["maximum"] is None and net_amount["mean"] is None
    # The counts the classification allows are still there.
    assert net_amount["null_proportion"] == 0.05 and net_amount["distinct_count"] == 40.0
    assert fact["row_count"] == 120.0


def test_a_measurement_stored_as_nan_is_not_shown_and_the_response_says_so(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    standard = om.fallback

    def with_nan(path: str) -> Any:
        answer = standard(path)
        if path.endswith(".net_amount/columnProfile"):
            row = {**answer["data"][0], "nullProportion": float("nan"), "max": float("inf")}
            return {"data": [row]}
        return answer

    om.fallback = with_nan

    profiles = _observed(client, viewer)["profiles"]
    fact = next(t for t in profiles["tables"] if t["name"] == "fct_order_lines")
    net_amount = next(c for c in fact["columns"] if c["name"] == "net_amount")

    assert net_amount["null_proportion"] is None and net_amount["maximum"] is None
    assert net_amount["minimum"] == 1.5
    assert "2 measurement(s) OpenMetadata stored as NaN or infinite are not shown" in profiles["tables_reason"]


def test_a_confidential_profile_has_no_extremum_to_show(client: TestClient, om: FakeEntities, viewer: dict) -> None:
    om.fallback = lambda path: (
        {"data": [{"timestamp": _ms(1), "rowCount": 9.0}]}
        if path.endswith("/tableProfile")
        else {"data": [{"timestamp": _ms(1), "valuesCount": 9.0, "nullCount": 0.0, "distinctCount": 9.0}]}
    )

    fact = next(t for t in _observed(client, viewer)["profiles"]["tables"] if t["name"] == "fct_order_lines")

    assert all(c["minimum"] is None and c["maximum"] is None and c["mean"] is None for c in fact["columns"])


def test_a_table_openmetadata_does_not_hold_is_named_not_filled_in(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    standard = om.fallback
    om.fallback = lambda path: (
        (404, {"message": "table instance not found"}) if "dim_promotion" in path else standard(path)
    )

    profiles = _observed(client, viewer)["profiles"]

    assert profiles["state"] == "ok"
    assert [t["name"] for t in profiles["tables"]] == [n for n in COVERED if n != "dim_promotion"]
    assert "not in OpenMetadata: dim_promotion" in profiles["tables_reason"]


def test_no_profiled_table_in_openmetadata_is_not_published(client: TestClient, om: FakeEntities, viewer: dict) -> None:
    om.fallback = lambda _path: (404, {"message": "table instance not found"})

    profiles = _observed(client, viewer)["profiles"]

    assert profiles["state"] == "not_published" and profiles["tables"] == []
    assert "sales_core" in profiles["reason"]


@pytest.mark.parametrize(
    ("status", "state"),
    [(403, "permission_denied"), (401, "permission_denied"), (500, "openmetadata_unavailable")],
)
def test_a_refused_or_failed_profile_read_is_a_state(
    client: TestClient, om: FakeEntities, viewer: dict, status: int, state: str
) -> None:
    om.fallback = lambda _path: (status, {"message": "no"})

    observed = _observed(client, viewer)

    assert observed["profiles"]["state"] == state and observed["profiles"]["tables"] == []
    assert observed["profiles"]["reason"].startswith("OpenMetadata")
    # The SLA part is read apart from the profiles, so the product's observed state still says what could be read.
    assert observed["sla"]["state"] == "ok" and observed["state"] == "ok"


def test_a_product_that_does_not_enable_profiling_has_no_profiles_and_says_why(
    client: TestClient, om: FakeEntities, viewer: dict
) -> None:
    profiles = _observed(client, viewer, "order_revenue")["profiles"]

    assert profiles["state"] == "capability_unavailable" and profiles["tables"] == []
    assert "profiling" in profiles["reason"]
    assert not [r for r in om.seen if r["path"].startswith(TABLES)]


def test_a_stage_with_no_database_named_does_not_look_profiles_up(
    settings: Settings, bucket: FakeBucket, om: FakeEntities, viewer: dict
) -> None:
    client = _client(settings, bucket, openmetadata_url=om.url)

    profiles = _observed(client, viewer)["profiles"]

    assert profiles["state"] == "unknown" and "no OpenMetadata database named" in profiles["reason"]
    assert not [r for r in om.seen if r["path"].startswith(TABLES)]


def test_the_requests_a_product_makes_are_capped(
    client: TestClient, om: FakeEntities, viewer: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(observed_reads, "MAX_PROFILED_COLUMNS", 20)

    profiles = _observed(client, viewer)["profiles"]

    assert sum(len(t["columns"]) for t in profiles["tables"]) <= 20
    assert "columns are read" in profiles["tables_reason"] or "column budget" in profiles["tables_reason"]


def test_a_slim_deployment_has_no_profiles_to_read(
    settings: Settings, bucket: FakeBucket, viewer: dict, dagster: ScheduledDagster
) -> None:
    slim = _client(settings, bucket, openmetadata_url=None, dagster_graphql_urls={"dev": f"{dagster.url}/graphql"})

    observed = _observed(slim, viewer)

    assert observed["profiles"]["state"] == "capability_unavailable"
    assert observed["sla"]["state"] == "ok" and observed["state"] == "ok"


def test_the_observed_sla_of_a_product_is_the_stage_s_own_answer(client: TestClient, viewer: dict) -> None:
    sla = _observed(client, viewer)["sla"]
    stage = _get(client, "sla", viewer)
    expected = next(entry for entry in stage["products"] if entry["product"] == "sales_core")

    assert sla["state"] == "ok"
    assert sla["sla"]["state"] == "compliant"
    assert sla["sla"]["maximum_age_seconds"] == 26 * HOUR
    assert sla["sla"]["age_seconds"] == pytest.approx(expected["sla"]["age_seconds"], abs=5)
    assert "run-id" not in str(sla) and "_pipeline" not in str(sla)


def test_a_product_that_declares_no_sla_is_read_fine_and_has_nothing_to_observe(
    client: TestClient, viewer: dict
) -> None:
    sla = _observed(client, viewer, "customer_health")["sla"]

    assert sla["state"] == "ok" and sla["sla"] is None and "no sla" in sla["reason"]


def test_an_unreachable_dagster_leaves_the_sla_unknown_without_hiding_the_profiles(
    settings: Settings, bucket: FakeBucket, om: FakeEntities, viewer: dict
) -> None:
    client = _api(settings, bucket, om, dagster_graphql_urls={"dev": UNREACHABLE})

    observed = _observed(client, viewer)

    assert observed["sla"]["state"] == "unknown" and observed["sla"]["reason"]
    assert observed["profiles"]["state"] == "ok" and observed["state"] == "ok"


def test_a_stage_with_nothing_to_observe_with_says_capability_unavailable(
    settings: Settings, bucket: FakeBucket, viewer: dict
) -> None:
    slim = _client(settings, bucket, openmetadata_url=None)

    observed = _observed(slim, viewer)

    assert observed["state"] == "capability_unavailable"
    assert observed["profiles"]["state"] == "capability_unavailable"
    assert observed["sla"]["state"] == "capability_unavailable"


def test_an_unreadable_declared_project_gives_unknown_parts_and_no_openmetadata_call(
    settings: Settings, om: FakeEntities, viewer: dict
) -> None:
    client = _api(settings, FakeBucket(), om)

    observed = _get(client, "products/sales_core/context", viewer)["observed"]

    assert observed["state"] == "unknown"
    assert observed["profiles"]["state"] == "unknown" and observed["sla"]["state"] == "unknown"
    assert not [r for r in om.seen if r["path"].startswith(TABLES)]


def test_the_state_rolls_the_parts_up_without_inventing_one() -> None:
    from openlakeforge_platform_api.context_models import ObservedProfiles, ObservedSla

    def parts(profile: str, sla: str) -> Any:
        return observed_reads._rollup(  # noqa: SLF001
            [ObservedProfiles(state=profile, reason=profile), ObservedSla(state=sla, reason=sla)]  # type: ignore[arg-type]
        )

    assert parts("ok", "unknown").state == "ok"
    assert parts("permission_denied", "ok").state == "ok"
    assert parts("capability_unavailable", "capability_unavailable").state == "capability_unavailable"
    mixed = parts("permission_denied", "unknown")
    assert mixed.state == "unknown" and "permission_denied" in mixed.reason and "unknown" in mixed.reason
