from __future__ import annotations

import contextlib
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import E2E_INVENTORY, e2e_cfg

from olf.infra.e2e import _issuer_outage as drill
from olf.infra.e2e._shell import E2EError

REASON = "e2e issuer-outage drill abc"


def _record(service: str, **extra: str) -> dict[str, str]:
    return {"service": service, "reason": REASON, "user": "op", "ended": "t", "duration_seconds": "3", **extra}


class Cluster:
    """A Dex with a replica count; the break-glass paths answer only while it is at zero."""

    def __init__(self, **overrides: Any) -> None:
        self.dex = 2
        self.waited_up = False
        self.refused = overrides.get("refused", True)
        self.sign_ins = overrides.get("sign_ins", [True])
        self.statuses = overrides.get("statuses", {"trino": 200, "dagster": 200})
        self.recorded = overrides.get("recorded", [_record("trino"), _record("dagster")])
        self.reached_while_down: list[str] = []
        self.scale_error = overrides.get("scale_error", False)
        self.up_error = overrides.get("up_error", False)
        self.ingress_after = overrides.get("ingress_after", "same")
        self.protected_error = overrides.get("protected_error", False)
        self.person_open = overrides.get("person_open", False)
        self.person_error = overrides.get("person_error", False)
        self.person_queried_with_dex = None
        self.person_checked_while_down = False
        self.ingress_reads = 0
        self.services = overrides.get("services", ("trino", "dagster"))

    def scale(self, n: int) -> None:
        self.dex = n
        if self.scale_error and n == 0:
            raise E2EError("ambiguous scale")

    def wait(self, up: bool) -> None:
        if up and self.up_error:
            raise E2EError("dex never ready")
        self.waited_up = self.waited_up or (up and self.dex > 0)

    def ingresses(self) -> str:
        self.ingress_reads += 1
        return "same" if self.ingress_reads == 1 else self.ingress_after

    def protected(self) -> None:
        if self.protected_error:
            raise E2EError("route open")

    def person_path_closed(self) -> None:
        self.person_checked_while_down = self.dex == 0
        if self.person_open:
            raise E2EError("a query without a token got HTTP 200")

    def person_query(self) -> None:
        self.person_queried_with_dex = self.dex
        if self.person_error:
            raise E2EError("A person's query after the Dex restart was refused, expected ok.")

    def reach(self, service: str) -> int | None:
        if self.dex == 0:
            self.reached_while_down.append(service)
        return self.statuses[service]

    def run(self, ticks: Any = None) -> drill.Timings:
        extra: dict[str, Any] = {"clock": lambda: float(next(ticks))} if ticks else {}
        return drill.run_drill(
            scale_dex=self.scale,
            wait_dex=self.wait,
            signed_in=lambda: self.sign_ins.pop(0),
            refused=lambda: self.refused,
            reach=self.reach,
            records=lambda: self.recorded,
            ingresses=self.ingresses,
            still_protected=self.protected,
            person_path_closed=self.person_path_closed,
            person_query=self.person_query,
            replicas=2,
            services=self.services,
            reason=REASON,
            pause=lambda _s: None,
            **extra,
        )


def test_the_drill_reaches_both_services_during_the_outage_and_restores_dex() -> None:
    cluster = Cluster()
    cluster.run()
    assert cluster.reached_while_down == ["trino", "dagster"]
    assert cluster.person_checked_while_down
    assert cluster.dex == 2
    assert cluster.waited_up


def test_the_drill_ends_with_a_person_query_after_dex_is_back() -> None:
    cluster = Cluster()
    cluster.run()
    assert cluster.person_queried_with_dex == 2


def test_a_person_query_that_fails_after_the_restart_fails_the_drill() -> None:
    with pytest.raises(E2EError, match="after the Dex restart"):
        Cluster(person_error=True).run()


def test_no_person_query_runs_when_sign_in_never_returns() -> None:
    cluster = Cluster(sign_ins=[False] * 30)
    with pytest.raises(E2EError, match="Sign-in did not work"):
        cluster.run()
    assert cluster.person_queried_with_dex is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"refused": False}, "was not refused"),
        ({"statuses": {"trino": 200, "dagster": 503}}, "dagster did not answer"),
        ({"statuses": {"trino": None, "dagster": 200}}, "trino did not answer"),
        ({"recorded": [_record("trino")]}, "No complete break-glass record for dagster"),
        ({"person_open": True}, "without a token"),
        ({"recorded": [_record("trino"), _record("dagster", ended="")]}, "No complete break-glass record for dagster"),
        # An older drill's complete record must not vouch for this run.
        ({"recorded": [_record("trino"), {**_record("dagster"), "reason": "e2e issuer-outage drill old"}]}, "dagster"),
    ],
)
def test_a_failed_step_still_restores_dex(overrides: dict[str, Any], message: str) -> None:
    cluster = Cluster(**overrides)
    with pytest.raises(E2EError, match=message):
        cluster.run()
    assert cluster.dex == 2
    assert cluster.waited_up


def test_an_ambiguous_scale_down_still_restores_dex() -> None:
    cluster = Cluster(scale_error=True)
    with pytest.raises(E2EError, match="ambiguous scale"):
        cluster.run()
    assert cluster.dex == 2


def test_a_dex_that_never_becomes_ready_fails_the_drill() -> None:
    with pytest.raises(E2EError, match="never ready"):
        Cluster(up_error=True).run()


def test_a_restore_failure_does_not_hide_the_drills_own_failure() -> None:
    with pytest.raises(E2EError, match="was not refused"):
        Cluster(refused=False, up_error=True).run()


def test_changed_ingresses_fail_the_drill() -> None:
    with pytest.raises(E2EError, match="ingresses changed"):
        Cluster(ingress_after="other").run()


def test_a_protected_route_that_is_no_longer_protected_fails_the_drill() -> None:
    with pytest.raises(E2EError, match="route open"):
        Cluster(protected_error=True).run()


class Forward:
    def __init__(self, stdout: Any, alive: bool = True) -> None:
        self.stdout = stdout
        self.alive = alive

    def poll(self) -> int | None:
        return None if self.alive else 1


def test_probe_waits_for_the_forwarding_line(tmp_path: Any) -> None:
    out = tmp_path / "out"
    out.write_text("Forwarding from 127.0.0.1:15558 -> 8080\n")
    with out.open() as stdout:
        drill.wait_forwarding(Forward(stdout), 15558, "trino")  # type: ignore[arg-type]


def test_probe_fails_when_the_forward_exits_without_the_line(tmp_path: Any) -> None:
    out = tmp_path / "out"
    out.write_text("error: unable to listen on port 15558\n")
    with out.open() as stdout, pytest.raises(E2EError, match="never reported"):
        drill.wait_forwarding(Forward(stdout, alive=False), 15558, "trino")  # type: ignore[arg-type]


def test_sign_in_must_work_again_after_the_restore() -> None:
    with pytest.raises(E2EError, match="did not work again"):
        Cluster(sign_ins=[False] * drill.RESTORE_ATTEMPTS).run()


def test_timings_are_measured_from_the_outage_and_from_the_restore() -> None:
    timings = Cluster(sign_ins=[False, True]).run(ticks=iter(range(0, 100, 5)))
    assert (timings.outage_to_break_glass_seconds, timings.restore_to_sign_in_seconds) == (5.0, 5.0)


def test_without_trino_break_glass_is_proven_on_dagster_alone() -> None:
    cluster = Cluster(services=("dagster",), recorded=[_record("dagster")])
    cluster.run()
    assert cluster.reached_while_down == ["dagster"]


def _wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, coordinator: str | None) -> tuple[dict, list]:
    """What `check_issuer_outage` hands `run_drill` on a stack with or without Trino, and its workload reads."""
    contracts = {
        "shared": {
            "access": {"perimeter": {"enabled": True}, "routes": {"shared/portal": {"url": "https://p.localhost"}}},
            "identity": {
                "adapter": "dex",
                "issuer_url": "https://dex.localhost",
                "roles": {"precedence": ["viewer"], "grants": {"query_api": ["viewer"]}},
                "role_mapping": {"viewer": ["o:v"]},
            },
        },
        "stages": {"dev": {"query": {"coordinator": coordinator} if coordinator else {}}},
    }
    wired: dict[str, Any] = {}
    reads: list = []

    def run_drill(**kwargs: Any) -> drill.Timings:
        wired.update(kwargs)
        return drill.Timings(0, 0)

    def contract_service(*_a: Any, **_kw: Any) -> tuple[str, str]:
        reads.append("trino service")
        return "trino", "olf-dev"

    monkeypatch.setattr(drill, "run_drill", run_drill)
    monkeypatch.setattr(drill, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    monkeypatch.setattr(drill, "dex_points_at_stub", lambda _cfg: True)
    monkeypatch.setattr(drill, "kubectl", lambda *_a, **_kw: "1")
    monkeypatch.setattr(drill, "github_stub", lambda *_a: contextlib.nullcontext())
    monkeypatch.setattr(drill.access, "service_route", lambda *_a, **_kw: contextlib.nullcontext(object()))
    monkeypatch.setattr(drill.Toolkit, "default", lambda **_kw: SimpleNamespace(kubectl=None))
    monkeypatch.setattr(drill.trino, "contract_service", contract_service)
    monkeypatch.setattr(drill, "trino_scalar", lambda _cfg, sql: reads.append(sql) or "1")
    monkeypatch.setattr(drill, "catalog_tables", lambda _cfg, schemas: reads.append(tuple(schemas)) or {})
    cfg = dataclasses.replace(
        e2e_cfg(tmp_path), provider_contracts=contracts, environ={"OPENLAKEFORGE_QUERY_TRINO_CATALOG": "lakehouse_dev"}
    )
    drill.check_issuer_outage(cfg)
    wired["person_path_closed"]()
    return wired, reads


def test_without_trino_the_drill_reads_the_catalog_while_dex_is_down_and_opens_no_trino(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wired, reads = _wired(monkeypatch, tmp_path, coordinator="none")

    assert wired["services"] == ["dagster"]
    assert reads == [(sorted(E2E_INVENTORY.gold_namespace_names)[0],)]


def test_with_trino_the_drill_still_opens_both_and_selects_through_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wired, reads = _wired(monkeypatch, tmp_path, coordinator=None)

    assert set(wired["services"]) == {"trino", "dagster"}
    assert set(reads) == {"trino service", "SELECT 1"}
