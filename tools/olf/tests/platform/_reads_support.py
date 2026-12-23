"""The fake platform API, its answers and its `fake` fixture, shared by the platform command tests."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.platform import api
from olf.platform import session as sessions

GITHUB_PROFILE = str(Path(__file__).parents[1] / "fixtures/profiles/valid_github_identity.yaml")


def _jwt(claims: dict[str, object]) -> str:
    def part(value: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature-not-checked"


def _token() -> str:
    # Minted per test: a module-level token is signed at collection and expires before a slow full run reaches it.
    return _jwt({"exp": int(time.time()) + 300, "email": "ada@example.com", "groups": ["acme:data-engineers"]})


RUN = {
    "run_id": "6c1f3a5e-0000-4000-8000-000000000001",
    "job_name": "orders_job",
    "status": "SUCCESS",
    "created_at": 1761800000.0,
    "started_at": 1761800001.0,
    "ended_at": 1761800091.0,
    "tags": {"dagster/from_ui": "true"},
}


ANSWERS: dict[str, Any] = {
    "/api/v1/stages/dev/jobs": {
        "jobs": [
            {"location": "project-code", "repository": "__repository__", "name": "orders_job", "description": "Orders"}
        ]
    },
    "/api/v1/stages/dev/runs": {"runs": [RUN]},
    f"/api/v1/stages/dev/runs/{RUN['run_id']}": RUN,
    "/api/v1/stages/dev/logs": {
        "lines": [
            {
                "archived_at": "2026-10-30T09:00:00+00:00",
                "namespace": "olf-dev",
                "pod": "run-1",
                "container": "main",
                "line": "2026-10-30T08:59:58Z started",
                "error": None,
            },
            {
                "archived_at": "2026-10-30T09:00:00+00:00",
                "namespace": "olf-dev",
                "pod": "run-1",
                "container": "sidecar",
                "line": None,
                "error": "container not started",
            },
        ],
        "truncated": False,
    },
    "/api/v1/domains": {"domains": [{"name": "sales", "display_name": "Sales"}]},
    "/api/v1/data-products": {
        "data_products": [{"name": "orders_mart", "display_name": "Orders", "domains": ["sales", "finance"]}]
    },
}


LAUNCHED = {"run_id": "run-new", "job": "orders_job", "stage": "dev", "request_id": "0" * 32}


POST_ANSWERS: dict[str, Any] = {"/api/v1/stages/dev/runs": LAUNCHED}


class FakeAPI:
    """Answers each known path with its JSON; `status` and `body` replace every answer with a refusal."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.body: bytes | None = None
        # Headers of a refusal, and how many requests it answers before the paths answer again (None: every one).
        self.refusal_headers: dict[str, str] = {}
        self.refusals: int | None = None
        self.token = _token()
        api_ = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.answer(ANSWERS, 200)

            def do_POST(self) -> None:
                self.answer(POST_ANSWERS, 202)

            def answer(self, answers: dict[str, Any], ok: int) -> None:
                url = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                api_.requests.append(
                    {
                        "method": self.command,
                        "path": url.path,
                        "query": parse_qs(url.query),
                        "authorization": self.headers.get("Authorization"),
                        "body": self.body(self.rfile.read(length)) if length else None,
                    }
                )
                headers: dict[str, str] = {}
                if api_.status != 200 and api_.refusals != 0:
                    payload, status, headers = api_.body or b"", api_.status, api_.refusal_headers
                    if api_.refusals is not None:
                        api_.refusals -= 1
                elif isinstance(answers.get(url.path), bytes):
                    payload, status = answers[url.path], ok
                elif url.path in answers:
                    payload, status = json.dumps(answers[url.path]).encode(), ok
                else:
                    payload, status = json.dumps({"detail": "Not Found"}).encode(), 404
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(payload)

            def body(self, raw: bytes) -> Any:
                """JSON as its value; anything else, such as a zipped report, as its bytes."""
                return json.loads(raw) if self.headers.get("Content-Type") == "application/json" else raw

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/api"

    def refuse(
        self, status: int, detail: str | None, *, times: int | None = None, headers: dict[str, str] | None = None
    ) -> None:
        self.status = status
        self.body = json.dumps({"detail": detail}).encode() if detail is not None else b"<html>Forbidden</html>"
        self.refusals = times
        self.refusal_headers = headers or {}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeAPI]:
    monkeypatch.setenv("OLF_HOME", str(tmp_path / "home"))
    # Platform commands need no cluster access: a kubeconfig that does not exist changes nothing.
    monkeypatch.setenv("KUBECONFIG", "/nonexistent")
    server = FakeAPI()
    threading.Thread(target=server.server.serve_forever, daemon=True).start()
    monkeypatch.setattr(api, "base_url", lambda instance: server.url)
    instance = sessions.resolve_instance(GITHUB_PROFILE)
    sessions.save(instance, sessions.Session(instance.issuer, server.token, "", "refresh"))
    yield server
    server.server.shutdown()


def _olf(*args: str) -> Any:
    return CliRunner().invoke(app, [*args, "-f", GITHUB_PROFILE])
