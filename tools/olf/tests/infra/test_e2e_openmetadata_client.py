from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from olf.infra.e2e import _assertions


class _Client:
    def __init__(self, token: str | None) -> None:
        self.token = token
        self.logins: list[tuple[str, str]] = []

    def login(self, email: str, password: str) -> None:
        self.logins.append((email, password))
        self.token = "session"


def _client_for(monkeypatch: pytest.MonkeyPatch, bot_token: str | None) -> _Client:
    @contextmanager
    def route(*_args, **_kwargs):
        yield SimpleNamespace(url="http://om", session=lambda: None, client=lambda _cls, token: _Client(token))

    monkeypatch.setattr(_assertions.access, "service_route", route)
    monkeypatch.setattr(_assertions.k8s, "http_wait", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(_assertions, "automation_token", lambda *_args, **_kwargs: bot_token)
    monkeypatch.setattr(_assertions, "admin_password", lambda *_args, **_kwargs: "pw")
    monkeypatch.setattr(_assertions, "cfg_environ", lambda _cfg: {})
    cfg = SimpleNamespace(
        openmetadata_local_port=18585, env="ovhcloud", platform_namespace="olf-system", kube_context="ctx", environ={}
    )
    with _assertions.openmetadata_client(cfg) as (client, _token):
        return client


def test_without_the_automation_token_the_client_logs_in_as_the_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client_for(monkeypatch, None)

    assert client.logins == [("admin@open-metadata.org", "pw")]
    assert client.token == "session"


def test_with_the_automation_token_the_client_does_not_log_in(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _client_for(monkeypatch, "bot").logins == []


def test_the_stale_tag_check_fails_when_a_patch_re_stamps_another_persons_tag() -> None:
    kept = {"Tier.Tier5": "ingestion-bot"}

    assert _assertions.stale_tag_problems({"PII.NonSensitive": "ingestion-bot"}, kept) == []
    assert _assertions.stale_tag_problems({"PII.NonSensitive": "olf-automation"}, kept)
    assert _assertions.stale_tag_problems({"PII.NonSensitive": "ingestion-bot", "Tier.Tier4": "olf-automation"}, kept)
    assert _assertions.stale_tag_problems({"PII.NonSensitive": "ingestion-bot"}, {})
