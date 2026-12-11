from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from olf.infra.commands import openmetadata as om_commands
from olf.infra.e2e import _glossary


class _Stop(Exception):
    pass


def test_the_glossary_check_logs_in_when_there_is_no_automation_token(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    client = object()

    @contextmanager
    def no_token_client(_cfg):
        yield client, None

    def snapshot(seen, *_args):
        calls.append(("snapshot", seen))
        raise _Stop

    environ = {"OPENLAKEFORGE_CATALOG_DATABASE_FQN": "polaris.lakehouse_dev"}
    monkeypatch.setattr(_glossary, "cfg_environ", lambda _cfg: environ)
    monkeypatch.setattr(om_commands, "deploy_openmetadata_metadata", lambda **_kwargs: None)
    monkeypatch.setattr(_glossary, "openmetadata_client", no_token_client)
    monkeypatch.setattr(_glossary, "_admin_login", lambda _cfg, token: {} if token else {"admin_password": "pw"})
    monkeypatch.setattr(_glossary, "_openmetadata_e2e_login", lambda seen, pw: calls.append(("login", seen, pw)))
    monkeypatch.setattr(_glossary, "_snapshot", snapshot)

    with pytest.raises(_Stop):
        _glossary.check_glossary_publication(SimpleNamespace(inventory=SimpleNamespace(glossaries=[object()])))

    assert calls == [("login", client, "pw"), ("snapshot", client)]
