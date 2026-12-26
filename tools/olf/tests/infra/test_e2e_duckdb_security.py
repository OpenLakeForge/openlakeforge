from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import e2e_cfg

from olf.common.profile import QueryEngine
from olf.infra.e2e import _duckdb, _duckdb_security, _runner
from olf.infra.e2e._shell import E2EError

NAMESPACE = "olf-dev-query"
GATEWAY = f"system:serviceaccount:{NAMESPACE}:query-gateway"


def test_the_security_checks_run_before_the_check_that_ends_the_pods(tmp_path: Path) -> None:
    deployment = SimpleNamespace(topology=SimpleNamespace(query_engine=QueryEngine.DUCKDB))
    labels = [a.label for a in _runner.full_assertions(dataclasses.replace(e2e_cfg(tmp_path), deployment=deployment))]
    ttl = labels.index(_duckdb.DUCKDB_CHECKS[-1][0])
    assert all(labels.index(label) < ttl for label, _ in _duckdb_security.DUCKDB_SECURITY_CHECKS)


def test_a_refusal_counts_only_for_the_expected_reason() -> None:
    markers = _duckdb_security.DISABLED
    message = "Permission Error: file system operations are disabled by configuration"
    assert _duckdb_security.refusal_problem("read", 400, message, markers) is None
    for status, text in ((200, ""), (400, "Catalog Error: Table does not exist"), (504, message)):
        assert _duckdb_security.refusal_problem("read", status, text, markers)


def test_the_grant_check_needs_a_role_with_gold_and_without_silver() -> None:
    _duckdb_security.require_no_silver({"gold": "read"}, "dev")
    for row in ({"gold": "read", "silver": "read"}, {}):
        with pytest.raises(E2EError):
            _duckdb_security.require_no_silver(row, "dev")


def test_the_data_file_is_one_of_the_table_asked_for() -> None:
    paths = ["b/s/order_items/data/a.parquet", "b/s/orders-1f2e/data/b.parquet", "b/s/orders/metadata/v1.json"]
    assert _duckdb_security.data_file(paths, "orders") == "b/s/orders-1f2e/data/b.parquet"
    with pytest.raises(E2EError):
        _duckdb_security.data_file(paths, "customers")


def test_the_pod_must_reach_the_allowed_targets_and_no_other() -> None:
    allowed = frozenset({"polaris"})
    assert _duckdb_security.reach_problems({"polaris": "open", "dex": "timeout", "api": "refused"}, allowed) == []
    problems = _duckdb_security.reach_problems({"polaris": "timeout", "dex": "open", "api": "error: x"}, allowed)
    assert len(problems) == 3


def test_only_a_listener_beyond_loopback_shows_a_port_is_served() -> None:
    table = (
        "  sl  local_address rem_address   st\n"
        "   0: 00000000:1F90 00000000:0000 0A\n"
        "   1: 0100007F:2516 00000000:0000 0A\n"
        "   2: 0100000A:1538 0200000A:9C40 01\n"
    )
    assert _duckdb_security.listening_ports(table) == {8080}


def test_every_review_carries_the_groups_of_a_service_account_token() -> None:
    names = {"sandboxclaims": ("c",), "sandboxes": ("s",), "pods": ("p",), "secrets": ("k", "t")}
    reviews = _duckdb_security.token_reviews([("olf-dev", "dagster")], NAMESPACE, names)
    asked = [r["spec"]["resourceAttributes"] for r in reviews]
    # A read of one object names it, or a grant limited by resourceNames goes unseen; a listing has no name.
    assert {a.get("name") for a in asked if a["verb"] in ("list", "watch")} == {None}
    assert {(a["resource"], a.get("name")) for a in asked if a["verb"] in ("get", "create")} == {
        ("sandboxclaims", "c"),
        ("sandboxes", "s"),
        ("pods", "p"),
        ("secrets", "k"),
        ("secrets", "t"),
    }
    assert {tuple(r["spec"]["groups"]) for r in reviews} == {
        ("system:serviceaccounts", "system:serviceaccounts:olf-dev", "system:authenticated")
    }
    exec_review = next(r for r in reviews if r["spec"]["resourceAttributes"].get("subresource") == "exec")
    assert exec_review["spec"]["resourceAttributes"]["verb"] == "create"


def test_the_answers_of_a_created_list_are_all_read() -> None:
    one, two = {"kind": "SubjectAccessReview", "n": 1}, {"kind": "SubjectAccessReview", "n": 2}
    for text in (f"{json.dumps(one)}\n{json.dumps(two)}\n", json.dumps({"kind": "List", "items": [one, two]})):
        assert _duckdb_security.parse_objects(text) == [one, two]


def _review(user: str, verb: str, resource: str, allowed: bool = True, subresource: str = "", name: str = "") -> dict:
    asked = {"verb": verb, "resource": resource, **({"subresource": subresource} if subresource else {})}
    asked |= {"name": name} if name else {}
    return {"spec": {"user": user, "resourceAttributes": asked}, "status": {"allowed": allowed}}


def test_only_the_documented_accounts_may_read_a_token() -> None:
    documented = [
        _review(GATEWAY, "get", "sandboxclaims"),
        _review(_duckdb_security.CONTROLLER, "list", "pods"),
        _review("system:serviceaccount:olf-system:cert-manager", "get", "secrets"),
        _review("system:serviceaccount:olf-dev:dagster", "get", "pods", allowed=False),
    ]
    assert _duckdb_security.access_problems(documented, NAMESPACE, "olf-system") == []
    others = [
        _review(GATEWAY, "list", "pods"),
        _review("system:serviceaccount:olf-system:cert-manager", "list", "sandboxes"),
        _review(_duckdb_security.CONTROLLER, "create", "pods", subresource="exec"),
        _review("system:serviceaccount:olf-dev:dagster", "get", "sandboxclaims"),
    ]
    assert len(_duckdb_security.access_problems([*documented, *others], NAMESPACE, "olf-system")) == len(others)
    assert "control:" in _duckdb_security.access_problems(documented[1:], NAMESPACE, "olf-system")[0]


def test_an_accepted_pod_reader_with_one_more_verb_is_reported() -> None:
    traefik = "system:serviceaccount:olf-system:traefik"
    reviews = [_review(GATEWAY, "get", "sandboxclaims"), *(_review(traefik, verb, "pods") for verb in ("get", "list"))]
    assert _duckdb_security.access_problems(reviews, NAMESPACE, "olf-system") == [
        f"{traefik} may list pods in {NAMESPACE}"
    ]


def test_a_named_grant_is_reported_except_the_key_jobs_read_of_its_key() -> None:
    job = "system:serviceaccount:olf-system:query-gateway-key-dev"
    control = _review(GATEWAY, "get", "sandboxclaims", name="c")
    exact = _review(job, "get", "secrets", name="query-gateway-key")
    assert _duckdb_security.access_problems([control, exact], NAMESPACE, "olf-system") == []
    others = [
        _review("system:serviceaccount:olf-dev:dagster", "get", "pods", name="p"),
        _review(job, "get", "secrets", name="duckdb-query-tls"),
        _review(job, "list", "secrets"),
    ]
    assert len(_duckdb_security.access_problems([control, *others], NAMESPACE, "olf-system")) == len(others)


def test_only_the_exact_secret_readers_of_the_platform_namespace_may_read_secrets() -> None:
    def reads(account: str) -> dict:
        return _review(f"system:serviceaccount:{account}", "get", "secrets", name="query-gateway-key")

    control = _review(GATEWAY, "get", "sandboxclaims", name="c")
    exact = [reads(f"olf-system:{name}") for name in ("cert-manager", "cert-manager-cainjector", "traefik")]
    assert _duckdb_security.access_problems([control, *exact], NAMESPACE, "olf-system") == []
    others = [reads("olf-system:cert-manager-untrusted"), reads("olf-dev:traefik")]
    assert len(_duckdb_security.access_problems([control, *others], NAMESPACE, "olf-system")) == len(others)


def test_the_expiry_wait_ends_after_the_token_and_never_outlasts_the_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_duckdb_security.session, "claims", lambda _token: {"exp": 1300})
    assert 1000 + _duckdb_security.expiry_wait("t", now=1000) > 1300
    assert _duckdb_security.expiry_wait("t", now=2000) > 0
    with pytest.raises(E2EError, match="too long"):
        _duckdb_security.expiry_wait("t", now=1299 - _duckdb_security.MAX_TOKEN_SECONDS)
