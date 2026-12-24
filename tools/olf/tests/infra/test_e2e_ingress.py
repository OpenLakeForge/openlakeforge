from __future__ import annotations

import contextlib
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests
from conftest import e2e_cfg

from olf.infra import access
from olf.infra.e2e import _ingress
from olf.infra.e2e._shell import E2EError

_URL = "https://dagster-dev.olf.localhost"
_REAL_NO_ROUTE_TLS = _ingress._no_route_tls


def _reply(status: int) -> requests.Response:
    reply = requests.Response()
    reply.status_code = status
    return reply


def _drill(monkeypatch: pytest.MonkeyPatch, served: list[str | Exception], conditions: str = "") -> list[list[str]]:
    commands: list[list[str]] = []
    serials = iter(served)

    def _served_serial(_host: str, _port: int, _verify: bool | str) -> str:
        serial = next(serials)
        if isinstance(serial, Exception):
            raise serial
        return serial

    def _kubectl(_cfg: object, args: list[str], **_kwargs: object) -> str:
        commands.append(args)
        return conditions if args[0] == "get" else ""

    monkeypatch.setattr(_ingress, "kubectl", _kubectl)
    monkeypatch.setattr(_ingress, "_no_ingress", lambda _cfg: False)
    monkeypatch.setattr(_ingress, "_no_route_tls", lambda _cfg: False)
    monkeypatch.setattr(_ingress, "_route", lambda _cfg: contextlib.nullcontext(access.Route(_URL)))
    monkeypatch.setattr(_ingress, "_served_serial", _served_serial)
    monkeypatch.setattr(_ingress.time, "sleep", lambda _seconds: None)
    monkeypatch.delenv("OLF_PORT_FORWARD", raising=False)
    return commands


def test_drills_leave_the_cluster_alone_when_port_forwarding(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands = _drill(monkeypatch, [])
    monkeypatch.setenv("OLF_PORT_FORWARD", "1")

    _ingress.check_traefik_restart_recovery(e2e_cfg(tmp_path))
    _ingress.check_certificate_renewal(e2e_cfg(tmp_path))

    assert commands == []


def test_renewal_drill_waits_for_a_new_serial_and_keeps_the_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = _drill(monkeypatch, ["0A", "0A", "0B"])

    _ingress.check_certificate_renewal(e2e_cfg(tmp_path))

    patch = commands[-1]
    assert patch[:4] == ["patch", "certificate", "openlakeforge-routes-tls", "-n"]
    assert [c["type"] for c in json.loads(patch[-1])[0]["value"]] == ["Issuing"]
    evidence = json.loads((tmp_path / ".tmp/e2e-evidence/certificate-renewal-lakehouse.json").read_text())
    assert evidence["serial_before"] == "0A"
    assert evidence["serial_after"] == "0B"
    assert evidence["failed_handshakes"] == []


def test_renewal_drill_replaces_a_left_over_issuing_condition(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    existing = [
        {"type": "Ready", "status": "True"},
        {"type": "Issuing", "status": "False", "reason": "Failed"},
    ]
    commands = _drill(monkeypatch, ["0A", "0B"], conditions=json.dumps(existing))

    _ingress.check_certificate_renewal(e2e_cfg(tmp_path))

    written = json.loads(commands[-1][-1])[0]["value"]
    assert [(c["type"], c["status"]) for c in written] == [("Ready", "True"), ("Issuing", "True")]


def test_renewal_drill_fails_on_a_dropped_handshake_even_when_the_serial_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _drill(monkeypatch, ["0A", ssl.SSLError("certificate verify failed"), "0B"])

    with pytest.raises(E2EError, match="1 of 2 TLS handshakes"):
        _ingress.check_certificate_renewal(e2e_cfg(tmp_path))

    assert (tmp_path / ".tmp/e2e-evidence/certificate-renewal-lakehouse.json").is_file()


def test_restart_drill_keeps_its_evidence_when_the_route_does_not_recover(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _drill(monkeypatch, [])
    # Traefik itself answers 404 while it has no backend: that is not recovery.
    monkeypatch.setattr(requests.Session, "request", lambda *_a, **_k: _reply(404))
    monkeypatch.setattr(_ingress.time, "sleep", lambda _seconds: None)

    with pytest.raises(E2EError, match="did not answer"):
        _ingress.check_traefik_restart_recovery(e2e_cfg(tmp_path))

    evidence = json.loads((tmp_path / ".tmp/e2e-evidence/traefik-restart-lakehouse.json").read_text())
    assert evidence["recovered"] is False


def test_portal_must_link_exactly_the_enabled_user_facing_routes() -> None:
    routes = {
        "shared/portal": {"url": "https://olf.localhost", "enabled": True, "exposure": "user-facing"},
        "shared/query": {"url": "https://trino.olf.localhost", "enabled": True, "exposure": "user-facing"},
        "shared/catalog_service": {"url": "https://polaris.olf.localhost", "enabled": True, "exposure": "internal"},
        "shared/identity": {"url": "https://auth.olf.localhost", "enabled": True, "exposure": "user-facing"},
        "stage/dev/reporting": {"url": "https://bi-dev.olf.localhost", "enabled": False, "exposure": "user-facing"},
    }
    _ingress.assert_portal_lists_routes('<a href="https://trino.olf.localhost">query</a>', routes)
    _ingress.assert_portal_lists_routes(
        '<a href="https://trino.olf.localhost">q</a><a href="https://github.com/orgs/acme/teams">t</a>', routes
    )
    _ingress.assert_portal_lists_routes(
        '<a href="https://oauth2.olf.localhost/oauth2/sign_out?rd=https%3A%2F%2Folf.localhost%2Fsigned-out.html">'
        'out</a><a href="https://trino.olf.localhost">q</a>',
        routes,
    )
    _ingress.assert_portal_lists_routes(
        '<a href="/services">s</a><a href="/queries">q</a><a href="https://trino.olf.localhost">q</a>'
        '<link rel="modulepreload" href="/assets/root-DxK2_a9.js">',
        routes,
    )
    with pytest.raises(E2EError, match="expected"):
        _ingress.assert_portal_lists_routes("<html></html>", routes)
    with pytest.raises(E2EError, match="expected"):
        _ingress.assert_portal_lists_routes('<a href="/services">s</a>', routes)
    with pytest.raises(E2EError, match="//evil.example"):
        _ingress.assert_portal_lists_routes(
            '<a href="https://trino.olf.localhost">q</a><a href="//evil.example/x">x</a>', routes
        )
    with pytest.raises(E2EError, match="/a/b"):
        _ingress.assert_portal_lists_routes('<a href="https://trino.olf.localhost">q</a><a href="/a/b">x</a>', routes)
    with pytest.raises(E2EError, match="polaris"):
        _ingress.assert_portal_lists_routes(
            '<a href="https://trino.olf.localhost">q</a><a href="https://polaris.olf.localhost">p</a>', routes
        )
    with pytest.raises(E2EError, match="evil"):
        _ingress.assert_portal_lists_routes(
            '<a href="https://trino.olf.localhost">q</a><a href="https://evil.example">x</a>', routes
        )


def test_portal_on_a_duckdb_stack_must_not_link_trino_and_must_link_the_rest() -> None:
    routes = {
        "stage/dev/query": {"url": "https://trino-dev.olf.localhost", "enabled": True, "exposure": "user-facing"},
        "stage/dev/reporting": {"url": "https://bi-dev.olf.localhost", "enabled": True, "exposure": "user-facing"},
    }
    _ingress.assert_portal_lists_routes('<a href="https://bi-dev.olf.localhost">bi</a>', routes, duckdb=True)
    with pytest.raises(E2EError, match="expected"):
        _ingress.assert_portal_lists_routes(
            '<a href="https://bi-dev.olf.localhost">bi</a><a href="https://trino-dev.olf.localhost">q</a>',
            routes,
            duckdb=True,
        )
    with pytest.raises(E2EError, match="expected"):
        _ingress.assert_portal_lists_routes("<html></html>", routes, duckdb=True)


def test_a_route_behind_the_perimeter_answers_only_with_a_redirect_to_login_from_any_issuer() -> None:
    callback = "redirect_uri=https%3A%2F%2Foauth2.olf.localhost%2Foauth2%2Fcallback"
    dex = f"https://auth.olf.localhost/auth?{callback}"
    external = f"https://login.example/authorize?client_id=perimeter&{callback}"
    cases = (
        (200, "", True),
        (302, dex, True),
        (302, external, True),
        (302, "https://elsewhere.example", False),
        (404, "", False),
    )

    for status, location, answered in cases:

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self, status: int = status, location: str = location) -> None:
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            route = access.Route(f"http://127.0.0.1:{server.server_port}", {"no_proxy": "127.0.0.1"})
            assert _ingress._dagster_answers(route, attempts=1, delay=0) is answered
        finally:
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize("tls_mode", ["none", "edge-terminated"])
def test_renewal_drill_skips_when_traefik_holds_no_route_certificate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tls_mode: str
) -> None:
    commands = _drill(monkeypatch, [])
    monkeypatch.setattr(_ingress, "_no_route_tls", _REAL_NO_ROUTE_TLS)
    monkeypatch.setattr(
        _ingress, "load_provider_contracts_or_raise", lambda _cfg: {"shared": {"access": {"tls_mode": tls_mode}}}
    )

    _ingress.check_certificate_renewal(e2e_cfg(tmp_path))

    assert commands == []
