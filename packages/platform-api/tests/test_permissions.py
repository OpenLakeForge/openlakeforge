"""The permission matrix: role floors, stage scope, and that no route escapes it."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from conftest import PRECEDENCE, ROLE_MAPPING, Mint, bearer
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from openlakeforge_platform_api.app import create_app
from openlakeforge_platform_api.permissions import PermissionMatrix, PermissionMatrixError
from openlakeforge_platform_api.settings import Settings

IDENTITY_ROLES = Path(__file__).resolve().parents[3] / "release/identity-roles.yaml"


def _token(mint: Mint, role: str) -> dict[str, str]:
    return bearer(mint(groups=list(ROLE_MAPPING[role])))


def _app(settings: Settings, operations: dict[str, dict[str, object]]) -> FastAPI:
    """The shipped app plus two probe routes, under a matrix the test chooses."""
    matrix = PermissionMatrix.from_mapping({"operations": operations}, settings.precedence)
    app = create_app(settings, permissions=matrix)
    app.add_api_route("/api/v1/probe", lambda: {"ok": True}, name="probe")
    app.add_api_route("/api/v1/stages/{stage}/probe", lambda stage: {"stage": stage}, name="stage_probe")
    return app


def test_the_shipped_matrix_uses_the_release_role_model() -> None:
    precedence = tuple(yaml.safe_load(IDENTITY_ROLES.read_text())["precedence"])

    assert precedence == PRECEDENCE
    PermissionMatrix.packaged(precedence)


def test_every_shipped_route_has_exactly_one_row_and_every_row_a_route(settings: Settings) -> None:
    app = create_app(settings)
    routes = {route.name for route in app.routes if isinstance(route, APIRoute)}

    assert routes == set(app.state.permissions.operations)


def test_the_shipped_app_serves_only_its_routes(settings: Settings) -> None:
    routes = [route for route in create_app(settings).routes if isinstance(route, APIRoute)]

    assert sorted((route.path, ",".join(sorted(route.methods or ()))) for route in routes) == [
        ("/api/healthz", "GET"),
        ("/api/v1/data-products", "GET"),
        ("/api/v1/domains", "GET"),
        ("/api/v1/file-capabilities", "GET"),
        ("/api/v1/monitoring-capabilities", "GET"),
        ("/api/v1/platform/logs", "GET"),
        ("/api/v1/platform/metrics/{series}", "GET"),
        ("/api/v1/query-capabilities", "GET"),
        ("/api/v1/stages/{stage}/alerts/incidents", "GET"),
        ("/api/v1/stages/{stage}/buckets", "GET"),
        ("/api/v1/stages/{stage}/buckets/{bucket}/folders", "POST"),
        ("/api/v1/stages/{stage}/buckets/{bucket}/objects", "GET"),
        ("/api/v1/stages/{stage}/buckets/{bucket}/objects/content", "GET"),
        ("/api/v1/stages/{stage}/buckets/{bucket}/objects/content", "PUT"),
        ("/api/v1/stages/{stage}/buckets/{bucket}/objects/delete", "POST"),
        ("/api/v1/stages/{stage}/buckets/{bucket}/objects/rename", "POST"),
        ("/api/v1/stages/{stage}/glossary", "GET"),
        ("/api/v1/stages/{stage}/glossary/terms/{fqn}", "GET"),
        ("/api/v1/stages/{stage}/health", "GET"),
        ("/api/v1/stages/{stage}/health/pipelines", "GET"),
        ("/api/v1/stages/{stage}/health/quality", "GET"),
        ("/api/v1/stages/{stage}/health/services", "GET"),
        ("/api/v1/stages/{stage}/jobs", "GET"),
        ("/api/v1/stages/{stage}/logs", "GET"),
        ("/api/v1/stages/{stage}/metrics", "GET"),
        ("/api/v1/stages/{stage}/metrics/{series}", "GET"),
        ("/api/v1/stages/{stage}/products/{product}/context", "GET"),
        ("/api/v1/stages/{stage}/queries", "POST"),
        ("/api/v1/stages/{stage}/queries/pod", "POST"),
        ("/api/v1/stages/{stage}/queries/{query_id}", "DELETE"),
        ("/api/v1/stages/{stage}/queries/{query_id}", "GET"),
        ("/api/v1/stages/{stage}/queries/{query_id}/export", "GET"),
        ("/api/v1/stages/{stage}/reports", "POST"),
        ("/api/v1/stages/{stage}/reports/{dashboard}/export", "GET"),
        ("/api/v1/stages/{stage}/runs", "GET"),
        ("/api/v1/stages/{stage}/runs", "POST"),
        ("/api/v1/stages/{stage}/runs/{run_id}", "GET"),
        ("/api/v1/stages/{stage}/runs/{run_id}/failure", "GET"),
        ("/api/v1/stages/{stage}/runs/{run_id}/logs", "GET"),
        ("/api/v1/stages/{stage}/runs/{run_id}/quality", "GET"),
        ("/api/v1/stages/{stage}/runs/{run_id}/quality/reports/{report_id}", "GET"),
        ("/api/v1/stages/{stage}/runs/{run_id}/usage", "GET"),
        ("/api/v1/stages/{stage}/schemas", "GET"),
        ("/api/v1/stages/{stage}/schemas/{schema}/tables", "GET"),
        ("/api/v1/stages/{stage}/semantic/metrics", "GET"),
        ("/api/v1/stages/{stage}/semantic/metrics/{name}", "GET"),
        ("/api/v1/stages/{stage}/sla", "GET"),
        ("/api/v1/whoami", "GET"),
    ]


# Read-only by construction (queries.py: Trino refuses anything but a query), so there is nothing to audit before.
READ_ONLY_WRITES = {"submit_query", "cancel_query", "open_query_pod"}


def test_every_route_that_is_not_a_get_is_marked_as_changing_state_and_so_audited(settings: Settings) -> None:
    app = create_app(settings)
    operations = app.state.permissions.operations

    for route in app.routes:
        if isinstance(route, APIRoute):
            assert operations[route.name].changes_state == (
                route.methods != {"GET"} and route.name not in READ_ONLY_WRITES
            ), route.name


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ({"role": "viewer", "stages": [], "changes_state": "yes"}, "changes_state must be true or false"),
        ({"role": "anonymous", "stages": [], "changes_state": True}, "anonymous operation cannot change state"),
        (
            {"role": "viewer", "stages": [], "audited": True},
            "keys other than role, stages, changes_state and role_stages",
        ),
    ],
)
def test_a_malformed_changes_state_row_stops_the_matrix_loading(row: dict[str, object], message: str) -> None:
    with pytest.raises(PermissionMatrixError, match=message):
        PermissionMatrix.from_mapping({"operations": {"op": row}}, PRECEDENCE)


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/api/docs", "/api/openapi.json"])
def test_no_framework_route_is_served_outside_the_matrix(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


@pytest.mark.parametrize(
    ("role", "status"),
    [("platform-admin", 200), ("data-engineer", 200), ("analyst", 403), ("viewer", 403)],
)
def test_an_operation_admits_its_floor_and_every_role_above(
    settings: Settings, mint: Mint, role: str, status: int
) -> None:
    client = TestClient(_app(settings, {"probe": {"role": "data-engineer", "stages": []}}))

    assert client.get("/api/v1/probe", headers=_token(mint, role)).status_code == status


def test_a_refusal_below_the_floor_names_the_role_it_needs(settings: Settings, mint: Mint) -> None:
    client = TestClient(_app(settings, {"probe": {"role": "data-engineer", "stages": []}}))

    response = client.get("/api/v1/probe", headers=_token(mint, "analyst"))

    assert response.json() == {"detail": "role 'analyst' may not perform 'probe'; it needs 'data-engineer' or above"}


def test_a_refusal_for_a_stage_outside_the_row_names_the_stage_not_a_role(settings: Settings, mint: Mint) -> None:
    client = TestClient(_app(settings, {"stage_probe": {"role": "viewer", "stages": ["dev"]}}))

    response = client.get("/api/v1/stages/prod/probe", headers=_token(mint, "platform-admin"))

    assert response.json() == {"detail": "'stage_probe' does not apply to stage 'prod'"}


def test_a_route_without_a_row_is_refused_even_to_platform_admin(settings: Settings, mint: Mint) -> None:
    client = TestClient(_app(settings, {}))

    response = client.get("/api/v1/probe", headers=_token(mint, "platform-admin"))

    assert response.status_code == 403
    assert "no permission row" in response.json()["detail"]


def test_a_route_without_a_row_is_refused_before_any_token_is_asked_for(settings: Settings) -> None:
    client = TestClient(_app(settings, {}))

    assert client.get("/api/v1/probe").status_code == 403


@pytest.mark.parametrize(("stage", "status"), [("dev", 200), ("prod", 403), ("uat", 404)])
def test_a_stage_scoped_operation_applies_to_its_stages_only(
    settings: Settings, mint: Mint, stage: str, status: int
) -> None:
    client = TestClient(_app(settings, {"stage_probe": {"role": "viewer", "stages": ["dev"]}}))

    assert client.get(f"/api/v1/stages/{stage}/probe", headers=_token(mint, "platform-admin")).status_code == status


def test_every_stage_is_every_enabled_stage(settings: Settings, mint: Mint) -> None:
    client = TestClient(_app(settings, {"stage_probe": {"role": "viewer", "stages": ["*"]}}))

    for stage in settings.stages:
        assert client.get(f"/api/v1/stages/{stage}/probe", headers=_token(mint, "viewer")).status_code == 200
    assert client.get("/api/v1/stages/uat/probe", headers=_token(mint, "viewer")).status_code == 404


def test_an_operation_that_names_no_stage_refuses_a_stage_in_its_path(settings: Settings, mint: Mint) -> None:
    client = TestClient(_app(settings, {"stage_probe": {"role": "viewer", "stages": []}}))

    assert client.get("/api/v1/stages/dev/probe", headers=_token(mint, "platform-admin")).status_code == 403


def test_an_anonymous_operation_takes_no_token(settings: Settings) -> None:
    client = TestClient(_app(settings, {"probe": {"role": "anonymous", "stages": []}}))

    assert client.get("/api/v1/probe").status_code == 200


@pytest.mark.parametrize(
    "operations",
    [
        {"probe": {"role": "owner", "stages": []}},
        {"probe": {"role": "viewer"}},
        {"probe": {"role": "viewer", "stages": [], "note": "extra"}},
        {"probe": {"role": "viewer", "stages": "dev"}},
        {"probe": {"role": "viewer", "stages": [""]}},
        {"probe": {"role": "anonymous", "stages": ["dev"]}},
    ],
)
def test_a_malformed_matrix_refuses_to_load(operations: dict[str, dict[str, object]]) -> None:
    with pytest.raises(PermissionMatrixError):
        PermissionMatrix.from_mapping({"operations": operations}, PRECEDENCE)


def test_a_role_outside_precedence_is_never_allowed() -> None:
    matrix = PermissionMatrix.from_mapping({"operations": {"probe": {"role": "viewer", "stages": []}}}, PRECEDENCE)

    assert not matrix.allows("probe", "owner")
    assert not matrix.allows("probe", None)
    assert not matrix.allows("unknown", "platform-admin")


def _limited(role_stages: object, stages: list[str] | None = None) -> dict[str, dict[str, object]]:
    row = {"role": "data-engineer", "stages": ["*"] if stages is None else stages, "role_stages": role_stages}
    return {"probe": row}


@pytest.mark.parametrize(
    ("operations", "message"),
    [
        (_limited({"owner": ["dev"]}), "not in"),
        (_limited({"analyst": ["dev"]}), "below the 'data-engineer' floor"),
        (_limited({"data-engineer": []}), "non-empty list"),
        (_limited({"data-engineer": [""]}), "non-empty list"),
        (_limited({"data-engineer": "dev"}), "non-empty list"),
        (_limited({"data-engineer": ["dev"]}, stages=[]), "names a stage"),
        (_limited(["dev"]), "table of role"),
    ],
)
def test_a_malformed_role_stages_refuses_to_load(operations: dict[str, dict[str, object]], message: str) -> None:
    with pytest.raises(PermissionMatrixError, match=message):
        PermissionMatrix.from_mapping({"operations": operations}, PRECEDENCE)


def test_a_role_is_limited_to_its_stages_and_the_roles_above_it_are_not() -> None:
    matrix = PermissionMatrix.from_mapping({"operations": _limited({"data-engineer": ["dev"]})}, PRECEDENCE)

    assert matrix.allows("probe", "data-engineer", "dev")
    assert not matrix.allows("probe", "data-engineer", "prod")
    assert matrix.allows("probe", "platform-admin", "prod")
    assert not matrix.allows("probe", "analyst", "dev")


def test_a_role_limited_to_every_stage_keeps_them_all() -> None:
    matrix = PermissionMatrix.from_mapping({"operations": _limited({"data-engineer": ["*"]})}, PRECEDENCE)

    assert matrix.allows("probe", "data-engineer", "prod")


def test_a_refusal_for_a_limited_role_names_the_stages_it_may_use(settings: Settings, mint: Mint) -> None:
    row: dict[str, object] = {
        "role": "data-engineer",
        "stages": ["*"],
        "role_stages": {"data-engineer": ["dev", "uat"]},
    }
    client = TestClient(_app(settings, {"stage_probe": row}))

    refused = client.get("/api/v1/stages/prod/probe", headers=_token(mint, "data-engineer"))

    assert refused.status_code == 403
    assert refused.json() == {"detail": "role 'data-engineer' may perform 'stage_probe' only on stages: dev, uat"}
    assert client.get("/api/v1/stages/dev/probe", headers=_token(mint, "data-engineer")).status_code == 200
    assert client.get("/api/v1/stages/prod/probe", headers=_token(mint, "platform-admin")).status_code == 200
