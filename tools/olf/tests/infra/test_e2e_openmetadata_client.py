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


class _Domains:
    """Domain tags as OpenMetadata keeps them, written by whichever account holds the client."""

    def __init__(self, tags: dict[str, list[dict]], user: str) -> None:
        self.tags, self.user = tags, user
        self.base_url, self.session = "http://om", None

    def request(self, method: str, path: str, *, json_body: list | None = None, **_kwargs: object) -> dict:
        name = path.rsplit("/", 1)[1]
        if method == "PATCH":
            for op in json_body or []:
                if op["op"] == "remove":
                    self.tags[name].pop(int(op["path"].rsplit("/", 1)[1]))
                    continue
                values = op["value"] if isinstance(op["value"], list) else [op["value"]]
                self.tags[name] += [{**value, "appliedBy": self.user} for value in values]
        return {"id": name, "tags": [dict(tag) for tag in self.tags[name]]}


def _run_stale_tag_check(monkeypatch: pytest.MonkeyPatch, tags: dict[str, list[dict]]) -> list[str]:
    bot = _Domains(tags, "olf-automation")

    @contextmanager
    def client(_cfg):
        yield bot, "bot-jwt"

    def redeploy(*_args, **_kwargs) -> list[str]:
        for held in tags.values():
            held[:] = [tag for tag in held if tag.get("appliedBy") != "olf-automation"]
        return []

    warnings: list[str] = []
    monkeypatch.setattr(_assertions, "openmetadata_client", client)
    monkeypatch.setattr(_assertions, "OpenMetadataClient", lambda *_a, **_k: _Domains(tags, "ingestion-bot"))
    monkeypatch.setattr(_assertions.k8s, "secret_value", lambda *_a, **_k: "ingestion-jwt")
    monkeypatch.setattr(_assertions, "cfg_environ", lambda _cfg: {})
    monkeypatch.setattr(_assertions, "_project", lambda _cfg: None)
    monkeypatch.setattr(_assertions.log, "warn", warnings.append)
    monkeypatch.setattr("olf.infra.openmetadata._drift.redeploy_writes", redeploy)
    domains = [SimpleNamespace(name=name) for name in tags]
    cfg = SimpleNamespace(
        inventory=SimpleNamespace(domains=domains), platform_namespace="ns", kube_context=None, environ={}
    )
    _assertions.check_openmetadata_stale_tag_removal(cfg)
    return warnings


_HELD = {"tagFQN": "Tier.Tier5", "source": "Classification", "appliedBy": "ana"}


def test_the_stale_tag_check_leaves_every_domain_as_it_found_it(monkeypatch: pytest.MonkeyPatch) -> None:
    tags: dict[str, list[dict]] = {"sales": [dict(_HELD)], "supply": [], "finance": []}

    assert _run_stale_tag_check(monkeypatch, tags) == []
    assert tags == {"sales": [_HELD], "supply": [], "finance": []}


def test_the_stale_tag_check_skips_rather_than_replace_a_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    tags: dict[str, list[dict]] = {"sales": [dict(_HELD)], "supply": []}

    warnings = _run_stale_tag_check(monkeypatch, tags)

    assert "two domains with no Tier tag" in warnings[0]
    assert tags == {"sales": [_HELD], "supply": []}
