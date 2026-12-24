"""The client, fixtures and loopback OpenMetadata of the governed-context read tests."""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from _alerting_fakes import FakeBucket
from _dagster_fakes import _Handler, _Server
from _declared_fakes import publish_project
from conftest import ROLE_MAPPING, Mint, bearer
from fastapi.testclient import TestClient

from openlakeforge_platform_api.app import create_app
from openlakeforge_platform_api.settings import QueryEndpointSetting, Settings

OPS = "olf-ops"
TRINO = "https://trino.example.com/v1/statement"


def _headers(mint: Mint, role: str) -> dict[str, str]:
    return bearer(mint(groups=list(ROLE_MAPPING[role])))


@pytest.fixture
def bucket() -> FakeBucket:
    fake = FakeBucket()
    publish_project(fake, stage="dev")
    return fake


def _client(settings: Settings, bucket: FakeBucket, **extra: Any) -> TestClient:
    values: dict[str, Any] = {
        "stages": ("dev", "prod"),
        "ops_bucket": OPS,
        "openmetadata_url": "http://openmetadata.invalid",
        "query_endpoints": {"dev": QueryEndpointSetting(TRINO, "lakehouse_dev")},
        **extra,
    }
    return TestClient(create_app(replace(settings, **values), files_store=bucket))  # type: ignore[arg-type]


@pytest.fixture
def viewer(mint: Mint) -> dict[str, str]:
    return _headers(mint, "viewer")


def _get(client: TestClient, path: str, headers: dict[str, str], **params: Any) -> Any:
    response = client.get(f"/api/v1/stages/dev/{path}", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


DATABASE = "polaris.lakehouse_dev"
SCHEMA = f"{DATABASE}.sales_core_gold"


class FakeEntities(_Server):
    """Answers a GET by its decoded path with a body, or `(status, body)`; records the token and query of each."""

    def __init__(self) -> None:
        self.entities: dict[str, Any] = {}
        self.seen: list[dict[str, Any]] = []
        self.unknown: set[str] = set()
        self.registered: list[dict[str, Any]] = []
        # Answers a path `entities` does not hold; the default is an unknown entity.
        self.fallback: Callable[[str], Any] = lambda _path: (404, {"message": "entity instance not found"})
        server = self

        class Handler(_Handler):
            def do_GET(self) -> None:
                url = urllib.parse.urlsplit(self.path)
                path = urllib.parse.unquote(url.path)
                server.seen.append(
                    {
                        "path": path,
                        "query": urllib.parse.parse_qs(url.query),
                        "authorization": self.headers.get("Authorization"),
                    }
                )
                if path == "/api/v1/system/config/authorizer":
                    return self.reply(200, {"principalDomain": "open-metadata.org"})
                if server.unknown:
                    return self.reply(404, {"message": f"user instance for {next(iter(server.unknown))} not found"})
                answer = server.entities[path] if path in server.entities else server.fallback(path)
                status, body = answer if isinstance(answer, tuple) else (200, answer)
                self.reply(status, body)

            def do_POST(self) -> None:
                user = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                server.registered.append(user)
                server.unknown.discard(user["name"])
                self.reply(201, user)

        super().__init__(Handler)


def _api(settings: Settings, bucket: FakeBucket, om: FakeEntities, **extra: Any) -> TestClient:
    return _client(settings, bucket, openmetadata_url=om.url, openmetadata_databases={"dev": DATABASE}, **extra)
