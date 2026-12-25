"""Ingress drills: Traefik restart and certificate renewal on the local stack.

Both drive the stage's Dagster route, the one route every stage has, and keep
what they observed under `.tmp/e2e-evidence/` for the workflow to upload.
"""

from __future__ import annotations

import contextlib
import json
import re
import socket
import ssl
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import requests

from olf.common import config, log
from olf.infra import access
from olf.infra.contracts import CONTRACT_STAGE_ENV
from olf.infra.dagster import DAGSTER_WEBSERVER_SERVICE_NAME
from olf.infra.e2e._duckdb import duckdb_selected
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ, kubectl, load_provider_contracts_or_raise

TRAEFIK_DEPLOYMENT = "deploy/traefik"
# cert-manager's ingress-shim names the Certificate after the Ingress's TLS
# secret; the one in the platform namespace is Traefik's default (modules/access/traefik).
ROUTES_CERTIFICATE = "openlakeforge-routes-tls"
DRILL_TIMEOUT_SECONDS = 180
PORTAL_REF = "shared/portal"


def check_traefik_restart_recovery(cfg: E2EConfig) -> None:
    if _no_ingress(cfg) or _skipped(cfg, "the Traefik restart drill"):
        return
    log.step("Checking ingress routes recover from a Traefik restart...")
    started = time.monotonic()
    kubectl(cfg, ["rollout", "restart", TRAEFIK_DEPLOYMENT, "-n", cfg.platform_namespace])
    kubectl(
        cfg,
        ["rollout", "status", TRAEFIK_DEPLOYMENT, "-n", cfg.platform_namespace, f"--timeout={DRILL_TIMEOUT_SECONDS}s"],
    )
    with _route(cfg) as route:
        url = route.url
        recovered = _dagster_answers(route, attempts=DRILL_TIMEOUT_SECONDS // 2, delay=2)
    elapsed = round(time.monotonic() - started, 1)
    _retain(cfg, "traefik-restart", {"route": url, "recovered": recovered, "elapsed_seconds": elapsed})
    if not recovered:
        raise E2EError(f"{url} did not answer within {elapsed}s of Traefik restarting.")


def check_portal_lists_routes(cfg: E2EConfig) -> None:
    """The landing page at the base domain links every enabled user-facing route and nothing else."""
    if _no_ingress(cfg):
        return
    log.step("Checking the landing page lists the user-facing routes...")
    routes = load_provider_contracts_or_raise(cfg)["shared"]["access"]["routes"]
    with access.service_route(
        PORTAL_REF,
        service="portal",
        remote_port=8080,
        namespace=cfg.platform_namespace,
        log_path=f"/tmp/openlakeforge-{cfg.env}-portal-port-forward.log",
        shared_namespace=cfg.platform_namespace,
        kube_context=cfg.kube_context,
        environ=cfg_environ(cfg),
    ) as route:
        response = route.session().get(route.url, timeout=10)
    response.raise_for_status()
    assert_portal_lists_routes(response.text, routes, duckdb=duckdb_selected(cfg))


def check_signed_out_page(cfg: E2EConfig) -> None:
    """Without the portal, the static pages server answers the signed-out page sign-out lands on."""
    if _no_ingress(cfg):
        return
    log.step("Checking the signed-out page without the portal...")
    page = kubectl(
        cfg,
        [
            "exec",
            "deploy/static-pages",
            "-n",
            cfg.platform_namespace,
            "--",
            "wget",
            "-qO-",
            "http://127.0.0.1:8080/signed-out.html",
        ],
        capture=True,
    )
    if "Signed out" not in page:
        raise E2EError(f"The static signed-out page answered {page!r}, expected 'Signed out'.")


def assert_portal_lists_routes(page: str, routes: dict[str, Any], *, duckdb: bool = False) -> None:
    # The page omits itself and the identity login surface, and may end with the
    # issuer's account link (GitHub's /orgs/<org>/teams) and the Sign out
    # button (the perimeter's /oauth2/sign_out), which are no routes. The React
    # portal also links its own pages (/services, /queries) and preloads
    # /assets/<chunk>-<hash>.js. Every configured route is an absolute http(s)
    # URL, so same-origin paths never hide one.
    # On a DuckDB stack it also omits the routes of a Trino kept for other components.
    others = {
        ref: route
        for ref, route in routes.items()
        if ref not in (PORTAL_REF, "shared/identity") and not (duckdb and ref.endswith("/query"))
    }
    not_a_route = re.compile(r"/orgs/[^/]+/teams$|/oauth2/sign_out\?|^/[^/?#]+$|^/assets/")
    listed = {u for u in re.findall(r'href="([^"]*)"', page) if not not_a_route.search(u)}
    wanted = {route["url"] for route in others.values() if route["enabled"] and route["exposure"] == "user-facing"}
    if listed != wanted:
        raise E2EError(f"Landing page links {sorted(listed)}, expected {sorted(wanted)}.")


def _dagster_answers(route: access.Route, *, attempts: int, delay: float) -> bool:
    # Traefik answers 404/503 itself while it has no backend for the host, so
    # any HTTP status is not recovery: only Dagster's own endpoint returning 200,
    # or, behind the perimeter, the proxy's redirect to the issuer's login. The
    # redirect is recognised by the proxy's own callback in `redirect_uri`, not
    # by a path that only one issuer serves.
    session = route.session()
    for _ in range(attempts):
        try:
            reply = session.get(f"{route.url}/server_info", allow_redirects=False, timeout=5)
            if reply.status_code == 200 or (
                reply.status_code == 302 and "%2Foauth2%2Fcallback" in reply.headers.get("Location", "")
            ):
                return True
        except requests.RequestException:
            pass
        time.sleep(delay)
    return False


def check_certificate_renewal(cfg: E2EConfig) -> None:
    """Force a renewal of the served wildcard certificate and require a new serial with no failed handshake.

    Renewal is triggered the way `cmctl renew` does it, an Issuing condition on
    the Certificate's status, so the old Secret keeps serving until the new
    one replaces it.
    """
    if _no_ingress(cfg) or _no_route_tls(cfg) or _skipped(cfg, "the certificate renewal drill"):
        return
    log.step("Checking the served route certificate renews without downtime...")
    with _route(cfg) as route:
        url = route.url
        host, port = urlsplit(url).hostname or "", urlsplit(url).port or 443
        before = _served_serial(host, port, route.verify)
        issuing = {
            "type": "Issuing",
            "status": "True",
            "reason": "ManuallyTriggered",
            "message": "olf e2e certificate renewal drill",
            "lastTransitionTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        # Conditions are keyed by type, so a left-over Issuing (say, False
        # after a failed issuance) is replaced rather than duplicated.
        current = kubectl(
            cfg,
            [
                "get",
                "certificate",
                ROUTES_CERTIFICATE,
                "-n",
                cfg.platform_namespace,
                "-o",
                "jsonpath={.status.conditions}",
            ],
            capture=True,
        )
        conditions = [c for c in json.loads(current or "[]") if c.get("type") != "Issuing"] + [issuing]
        kubectl(
            cfg,
            [
                "patch",
                "certificate",
                ROUTES_CERTIFICATE,
                "-n",
                cfg.platform_namespace,
                "--subresource=status",
                "--type=json",
                "-p",
                json.dumps([{"op": "add", "path": "/status/conditions", "value": conditions}]),
            ],
        )
        serial, handshakes, failures = before, 0, []
        deadline = time.monotonic() + DRILL_TIMEOUT_SECONDS
        while serial == before and time.monotonic() < deadline:
            time.sleep(1)
            handshakes += 1
            try:
                serial = _served_serial(host, port, route.verify)
            except OSError as exc:  # ssl.SSLError included
                failures.append(str(exc))
    evidence = {
        "route": url,
        "certificate": f"{cfg.platform_namespace}/{ROUTES_CERTIFICATE}",
        "serial_before": before,
        "serial_after": serial,
        "handshakes": handshakes,
        "failed_handshakes": failures,
    }
    _retain(cfg, "certificate-renewal", evidence)
    if failures:
        raise E2EError(f"{len(failures)} of {handshakes} TLS handshakes to {host} failed during renewal: {failures[0]}")
    if serial == before:
        raise E2EError(f"{host} still served serial {before} {DRILL_TIMEOUT_SECONDS}s after renewal was triggered.")


@contextlib.contextmanager
def _route(cfg: E2EConfig) -> Iterator[access.Route]:
    # The drills test the ingress itself, so they take the public URL even when
    # the route is behind the perimeter.
    with access.service_route(
        f"stage/{cfg_environ(cfg).get(CONTRACT_STAGE_ENV, 'dev')}/orchestration",
        service=DAGSTER_WEBSERVER_SERVICE_NAME,
        remote_port=80,
        namespace=cfg.namespace,
        log_path=f"/tmp/openlakeforge-{cfg.env}-dagster-port-forward.log",
        shared_namespace=cfg.platform_namespace,
        kube_context=cfg.kube_context,
        environ=cfg_environ(cfg),
        through_ingress=True,
    ) as route:
        yield route


def _no_ingress(cfg: E2EConfig) -> bool:
    # A quickstart contract (no spec.access) carries no routes: everything is port-forwarded.
    if "routes" in load_provider_contracts_or_raise(cfg)["shared"]["access"]:
        return False
    log.info("Skipping the ingress checks: the contract declares no ingress.")
    return True


def _no_route_tls(cfg: E2EConfig) -> bool:
    # Only `ingress-terminated` has a route certificate to renew: `none` serves plain HTTP, and under
    # `edge-terminated` the customer's proxy owns the certificate.
    mode = load_provider_contracts_or_raise(cfg)["shared"]["access"].get("tls_mode")
    if mode in ("none", "edge-terminated"):
        log.info(f"Skipping the certificate renewal drill: Traefik holds no route certificate (tls_mode {mode}).")
        return True
    return False


def _skipped(cfg: E2EConfig, drill: str) -> bool:
    # OLF_PORT_FORWARD is the documented way to run e2e around a broken ingress.
    if config.truthy(cfg_environ(cfg).get(access.PORT_FORWARD_ENV, "")):
        log.info(f"Skipping {drill}: {access.PORT_FORWARD_ENV} bypasses the ingress.")
        return True
    return False


def _served_serial(host: str, port: int, verify: bool | str) -> str:
    # Inside `_route`, *.localhost resolves to loopback and the route's `verify`
    # is the local CA, so this verifies exactly what a client would.
    context = ssl.create_default_context(cafile=verify if isinstance(verify, str) else None)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with (
        socket.create_connection((host, port), timeout=5) as raw,
        context.wrap_socket(raw, server_hostname=host) as tls,
    ):
        return str((tls.getpeercert() or {})["serialNumber"])


def _retain(cfg: E2EConfig, drill: str, evidence: dict[str, Any]) -> None:
    path = cfg.repo_root / ".tmp/e2e-evidence" / f"{drill}-{cfg.namespace}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, indent=2) + "\n")
    log.info(f"{drill}: {json.dumps(evidence)} (kept in {path})")
