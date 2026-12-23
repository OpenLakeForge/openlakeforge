"""ClaimManager against an in-memory fake of the SandboxClaim API."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from openlakeforge_query_gateway.claims import CREATED_ANNOTATION, ClaimError, ClaimManager, Pod

NAMESPACE = "olf-query"
BASE = f"/apis/extensions.agents.x-k8s.io/v1beta1/namespaces/{NAMESPACE}/sandboxclaims"
START = datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)


class FakeApi:
    def __init__(self) -> None:
        self.claims: dict[str, dict[str, Any]] = {}
        self.paths: list[str] = []
        self.now = START

    def __call__(
        self, method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None, content_type: str
    ) -> tuple[int, Mapping[str, Any]]:
        self.paths.append(path)
        if method == "GET" and path == BASE:
            key, _, value = query["labelSelector"].partition("=")
            items = [c for c in self.claims.values() if c["metadata"]["labels"].get(key) == value]
            return 200, {"items": copy.deepcopy(items)}
        if method == "POST" and path == BASE and body:
            claim = copy.deepcopy(dict(body))
            self.claims[claim["metadata"]["name"]] = claim
            return 201, claim
        name = path.removeprefix(f"{BASE}/")
        if name not in self.claims:
            return 404, {}
        if method == "PATCH" and body:
            assert content_type == "application/merge-patch+json"
            self.claims[name]["spec"]["lifecycle"].update(body["spec"]["lifecycle"])
        return 200, copy.deepcopy(self.claims[name])

    def make_ready(self, name: str) -> None:
        self.claims[name]["status"] = {
            "conditions": [{"type": "Ready", "status": "True"}],
            "sandbox": {"name": name, "serviceFQDN": f"{name}.{NAMESPACE}.svc.cluster.local"},
        }


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def manager(api: FakeApi) -> ClaimManager:
    def sleep(seconds: float) -> None:
        api.now += timedelta(seconds=seconds)

    return ClaimManager(NAMESPACE, transport=api, clock=lambda: api.now, sleep=sleep)


def shutdown(api: FakeApi, pod: Pod) -> str:
    return str(api.claims[pod.name]["spec"]["lifecycle"]["shutdownTime"])


def test_creates_a_claim_when_none_exists(api: FakeApi, manager: ClaimManager) -> None:
    pod = manager.ensure("alice@example.com")

    claim = api.claims[pod.name]
    assert claim["spec"]["warmPoolRef"] == {"name": "duckdb-query"}
    assert claim["spec"]["lifecycle"] == {"shutdownPolicy": "Delete", "shutdownTime": "2026-12-21T09:15:00Z"}
    assert claim["spec"]["env"] == [{"name": "QUACK_TOKEN", "value": pod.token}]
    assert len(pod.token) >= 40
    assert pod.fqdn is None


def test_subject_is_not_in_names_or_labels(api: FakeApi, manager: ClaimManager) -> None:
    pod = manager.ensure("alice@example.com")

    meta = api.claims[pod.name]["metadata"]
    assert re.fullmatch(r"duckdb-[0-9a-f]{10}-[0-9a-f]{8}", meta["name"])
    assert "alice" not in meta["name"] + "".join(meta["labels"].values())
    assert meta["annotations"]["openlakeforge.io/query-subject"] == "alice@example.com"


def test_reuses_and_extends_a_live_claim_and_reads_the_token_back(api: FakeApi, manager: ClaimManager) -> None:
    first = manager.ensure("alice@example.com")
    api.make_ready(first.name)
    api.now += timedelta(minutes=10)

    second = ClaimManager(NAMESPACE, transport=api, clock=lambda: api.now).ensure("alice@example.com")

    assert second.name == first.name
    assert second.token == first.token
    assert second.fqdn == f"{first.name}.{NAMESPACE}.svc.cluster.local"
    assert len(api.claims) == 1
    assert shutdown(api, first) == "2026-12-21T09:25:00Z"


def test_extension_never_passes_the_max_age(api: FakeApi, manager: ClaimManager) -> None:
    pod = manager.ensure("alice@example.com")
    api.now = START + timedelta(hours=7, minutes=55)

    manager.extend(pod)

    assert shutdown(api, pod) == "2026-12-21T17:00:00Z"


def test_a_claim_past_max_age_is_replaced(api: FakeApi, manager: ClaimManager) -> None:
    old = manager.ensure("alice@example.com")
    api.now = START + timedelta(hours=8, seconds=1)

    new = manager.ensure("alice@example.com")

    assert new.name != old.name
    assert new.token != old.token


def test_a_terminating_claim_is_replaced(api: FakeApi, manager: ClaimManager) -> None:
    old = manager.ensure("alice@example.com")
    api.claims[old.name]["metadata"]["deletionTimestamp"] = "2026-12-21T09:01:00Z"

    assert manager.ensure("alice@example.com").name != old.name


def test_a_claim_whose_annotation_names_another_subject_is_not_reused(api: FakeApi, manager: ClaimManager) -> None:
    old = manager.ensure("alice@example.com")
    api.claims[old.name]["metadata"]["annotations"]["openlakeforge.io/query-subject"] = "mallory@example.com"

    assert manager.ensure("alice@example.com").name != old.name


def test_two_subjects_never_share_a_claim(api: FakeApi, manager: ClaimManager) -> None:
    alice = manager.ensure("alice@example.com")
    bob = manager.ensure("bob@example.com")

    assert alice.name != bob.name
    assert alice.token != bob.token
    assert api.claims[alice.name]["metadata"]["annotations"][CREATED_ANNOTATION]


def test_wait_ready_returns_once_ready_and_times_out_otherwise(api: FakeApi, manager: ClaimManager) -> None:
    pod = manager.ensure("alice@example.com")

    with pytest.raises(ClaimError, match="not Ready within 3 seconds"):
        manager.wait_ready(pod, 3)

    api.make_ready(pod.name)
    assert manager.wait_ready(pod, 3).fqdn == f"{pod.name}.{NAMESPACE}.svc.cluster.local"


def test_only_sandboxclaims_in_the_one_namespace_are_touched(api: FakeApi, manager: ClaimManager) -> None:
    pod = manager.ensure("alice@example.com")
    manager.ensure("alice@example.com")
    manager.extend(pod)

    assert api.paths
    assert all(p == BASE or p.startswith(f"{BASE}/") for p in api.paths)


def test_a_claim_past_its_shutdown_time_is_replaced(api: FakeApi, manager: ClaimManager) -> None:
    old = manager.ensure("alice@example.com")
    api.now = START + timedelta(minutes=15)

    assert manager.ensure("alice@example.com").name != old.name


def test_the_first_shutdown_time_is_capped_at_the_max_age(api: FakeApi) -> None:
    short = ClaimManager(NAMESPACE, max_age=timedelta(minutes=5), transport=api, clock=lambda: api.now)

    assert shutdown(api, short.ensure("alice@example.com")) == "2026-12-21T09:05:00Z"


def test_expire_sets_the_shutdown_time_to_now_so_the_next_ensure_makes_a_new_claim(
    api: FakeApi, manager: ClaimManager
) -> None:
    pod = manager.ensure("alice@example.com")
    manager.expire(pod)

    assert shutdown(api, pod) == "2026-12-21T09:00:00Z"
    assert manager.ensure("alice@example.com").name != pod.name


def test_concurrent_ensures_for_one_person_create_one_claim(api: FakeApi) -> None:
    import threading
    import time

    real = api.__call__

    def slow(
        method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None, content_type: str
    ) -> tuple[int, Mapping[str, Any]]:
        result = real(method, path, query, body, content_type)
        if method == "GET" and path == BASE:
            time.sleep(0.2)  # both callers have listed before either has created
        return result

    manager = ClaimManager(NAMESPACE, transport=slow, clock=lambda: api.now)
    pods: list[Pod] = []
    threads = [threading.Thread(target=lambda: pods.append(manager.ensure("alice@example.com"))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(api.claims) == 1
    assert pods[0].name == pods[1].name


def test_a_late_extend_does_not_revive_an_expired_claim(api: FakeApi, manager: ClaimManager) -> None:
    pod = manager.ensure("alice@example.com")
    manager.expire(pod)
    expired = shutdown(api, pod)

    manager.extend(pod)
    replacement = manager.ensure("alice@example.com")

    assert shutdown(api, pod) == expired
    assert replacement.name != pod.name
