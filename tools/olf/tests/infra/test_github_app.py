from __future__ import annotations

import base64
import contextlib
import html
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.common.profile import AccessSpec, GitHubOAuthRef, GitHubSpec, IdentitySpec, Provider
from olf.infra import github_app

CLIENT_SECRET, PEM = "s3cr3t-client-secret", "-----BEGIN RSA PRIVATE KEY-----\nkey-material\n"


class _Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None  # surface the 302 as an HTTPError


_no_redirects = urllib.request.build_opener(_Stay)


def _get(url: str) -> tuple[int, str]:
    try:
        with _no_redirects.open(url, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, ""


def test_manifest_content() -> None:
    manifest = github_app.build_manifest(
        name="openlakeforge-" + "x" * 40,
        callback_url="http://auth.olf.localhost/callback",
        redirect_url="http://127.0.0.1:1/done",
        homepage="http://olf.localhost",
    )
    assert len(manifest["name"]) == 34
    assert manifest["callback_urls"] == ["http://auth.olf.localhost/callback"]
    assert manifest["public"] is False and "hook_attributes" not in manifest
    assert manifest["default_permissions"] == {"members": "read", "emails": "read", "discussions": "write"}


def test_the_state_is_checked_and_the_code_returned() -> None:
    seen: dict[str, str] = {}
    threads: list[threading.Thread] = []

    def browser(url: str) -> None:
        def run() -> None:
            _, page = _get(url)
            seen["form"] = page
            state = re.search(r"state=([\w-]+)", page).group(1)  # type: ignore[union-attr]
            done = url + "done"
            seen["wrong"] = str(_get(f"{done}?code=evil&state=nope")[0])
            seen["redirect"] = _get(f"{done}?code=good&state={state}")[0]

        threads.append(threading.Thread(target=run))
        threads[-1].start()

    nxt = github_app.wait_for_code(
        host="github.com",
        organization="acme",
        open_url=browser,
        manifest_for=lambda redirect: github_app.build_manifest(
            name="n", callback_url="c", redirect_url=redirect, homepage="h"
        ),
        on_code=lambda code: "http://127.0.0.1:1/install" if code == "good" else "bad",
    )
    # wait_for_code returns once the server has answered; the browser thread
    # records that answer only after, so read `seen` once it has finished.
    threads[0].join(timeout=10)
    assert nxt == "http://127.0.0.1:1/install" and seen["wrong"] == "404"
    assert seen["redirect"] == 302
    assert "https://github.com/organizations/acme/settings/apps/new?state=" in seen["form"]
    assert "127.0.0.1" in html.unescape(seen["form"])


def test_a_timeout_writes_nothing() -> None:
    with pytest.raises(github_app.GitHubConnectError, match="nothing was written"):
        github_app.wait_for_code(
            host="github.com",
            organization="acme",
            manifest_for=lambda _r: {},
            open_url=lambda _u: None,
            on_code=lambda _c: "",
            timeout=0.2,
        )


def test_a_failed_conversion_shows_an_error_page_and_is_raised() -> None:
    seen: dict[str, Any] = {}

    def browser(url: str) -> None:
        def run() -> None:
            state = re.search(r"state=([\w-]+)", _get(url)[1]).group(1)  # type: ignore[union-attr]
            seen["got"] = _get(f"{url}done?code=c&state={state}")

        seen["thread"] = thread = threading.Thread(target=run)
        thread.start()

    def boom(_code: str) -> str:
        raise github_app.GitHubConnectError("GitHub rejected the manifest code")

    with pytest.raises(github_app.GitHubConnectError, match="rejected"):
        github_app.wait_for_code(
            host="github.com", organization="acme", manifest_for=lambda _r: {}, open_url=browser, on_code=boom
        )
    seen["thread"].join()
    assert seen["got"][0] == 500


def test_connect_stores_the_secret_on_stdin_and_prints_no_credential(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    applied: list[str] = []
    # No Dex yet: rollout_restart is absent, so calling it would fail the command.
    kubectl = SimpleNamespace(
        apply_from_manifest=lambda manifest, **kw: applied.append(manifest),
        get=lambda *a, **kw: SimpleNamespace(stdout=""),
    )
    github = GitHubSpec("acme", {}, GitHubOAuthRef(name="github-oauth-app"))
    topology = SimpleNamespace(
        profile_name="demo",
        access=AccessSpec(base_domain="olf.localhost", tls="none"),
        identity=IdentitySpec(issuer="github", github=github),
    )
    context = SimpleNamespace(
        topology=topology,
        provider=Provider.LOCAL,
        shared_namespace="olf-system",
        kube_context="kind-olf",
        paths=SimpleNamespace(kubeconfig_path=tmp_path / "kc"),
        command_env=lambda base: {},
    )
    seen: dict[str, Any] = {}

    def wait(**kw: Any) -> str:
        seen["manifest"] = kw["manifest_for"]("http://127.0.0.1:9/done")
        return str(kw["on_code"]("code123"))

    monkeypatch.setattr("olf.infra.commands.github.deployment_context", lambda *a, **k: context)
    monkeypatch.setattr("olf.common.tooling.toolkit.Toolkit.default", lambda **k: SimpleNamespace(kubectl=kubectl))
    monkeypatch.setattr("olf.infra.deployment.kube_ops.namespace_exists", lambda *a, **k: True)
    monkeypatch.setattr(github_app, "wait_for_code", wait)
    monkeypatch.setattr(
        github_app,
        "convert_code",
        lambda code, host: {
            "id": 42,
            "client_id": "Iv1.abc",
            "client_secret": CLIENT_SECRET,
            "pem": PEM,
            "slug": "olf-demo",
        },
    )
    result = CliRunner().invoke(app, ["infra", "github", "connect", "--no-browser"])

    assert result.exit_code == 0, result.output
    assert seen["manifest"]["callback_urls"] == ["http://auth.olf.localhost/callback"]
    (secret,) = applied
    data = {k: base64.b64decode(v).decode() for k, v in json.loads(secret)["data"].items()}
    assert data == {
        "client-id": "Iv1.abc",
        "client-secret": CLIENT_SECRET,
        "private-key": PEM,
        "app-id": "42",
        "app-slug": "olf-demo",
    }
    assert "https://github.com/apps/olf-demo/installations/new" in result.output
    everything = result.output + capsys.readouterr().out + caplog.text
    for value in ("Iv1.abc", CLIENT_SECRET, "key-material", "code123", "BEGIN RSA"):
        assert value not in everything


@dataclass
class _CloudContext:
    topology: Any
    paths: Any
    provider: Provider = Provider.SCALEWAY
    shared_namespace: str = "olf-system"
    kube_context: str = ""

    def command_env(self, base: Any = None) -> dict[str, str]:
        return {}


def _cloud_connect_setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    facts: Any,
    namespace_exists: bool = True,
    dex_running: bool = False,
) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def apply(*args: Any, **kw: Any) -> None:
        calls.append(("apply", args, kw))

    def exists(*args: Any, **kw: Any) -> bool:
        calls.append(("namespace_exists", args, kw))
        return namespace_exists

    kubectl = SimpleNamespace(
        apply_from_manifest=apply,
        get=lambda *a, **kw: SimpleNamespace(stdout="deployment.apps/dex\n" if dex_running else ""),
        rollout_restart=lambda *a, **kw: calls.append(("restart", a, kw)),
        rollout_status=lambda *a, **kw: calls.append(("status", a, kw)),
    )
    github = GitHubSpec("acme", {}, GitHubOAuthRef(name="github-oauth-app"))
    topology = SimpleNamespace(
        profile_name="demo",
        access=AccessSpec(base_domain="data.example.com", tls="acme"),
        identity=IdentitySpec(issuer="github", github=github),
    )
    context = _CloudContext(topology, SimpleNamespace(kubeconfig_path=tmp_path / "kc"))

    class _Provider:
        env = {"KUBE_CONTEXT": "k8s-demo"}

        @property
        def foundation_facts(self) -> Any:
            return facts()

    monkeypatch.setattr("olf.infra.commands.github.deployment_context", lambda *a, **k: context)
    monkeypatch.setattr("olf.infra.deployment.engine.build_provider", lambda ctx, **k: _Provider())
    monkeypatch.setattr(
        "olf.common.tooling.toolkit.Toolkit.default",
        lambda **k: SimpleNamespace(kubectl=kubectl),
    )
    monkeypatch.setattr("olf.infra.deployment.kube_ops.namespace_exists", exists)
    monkeypatch.setattr(github_app, "wait_for_code", lambda **kw: str(kw["on_code"]("code123")))
    monkeypatch.setattr(
        github_app,
        "convert_code",
        lambda code, host: {"id": 42, "client_id": "Iv1.abc", "client_secret": CLIENT_SECRET, "pem": PEM, "slug": "s"},
    )
    return calls


def test_connect_on_a_cloud_profile_stores_the_secret_in_the_foundation_cluster(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _cloud_connect_setup(
        monkeypatch, tmp_path, facts=lambda: SimpleNamespace(kube_context="k8s-demo"), namespace_exists=False
    )
    result = CliRunner().invoke(app, ["infra", "github", "connect", "--no-browser"])

    assert result.exit_code == 0, result.output
    namespace, secret = [(args, kw) for kind, args, kw in calls if kind == "apply"]
    assert json.loads(namespace[0][0])["metadata"]["labels"]["openlakeforge.io/scope"] == "shared"
    assert json.loads(secret[0][0])["kind"] == "Secret"
    for _args, kw in (namespace, secret):
        assert kw["context"] == "k8s-demo"
        assert kw["env"] == {"KUBE_CONTEXT": "k8s-demo"}
    assert "olf infra deploy --provider scaleway" in result.output
    assert CLIENT_SECRET not in result.output
    assert not [kind for kind, _args, _kw in calls if kind == "restart"]


def test_connect_restarts_a_running_dex_after_it_replaced_the_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _cloud_connect_setup(
        monkeypatch, tmp_path, facts=lambda: SimpleNamespace(kube_context="k8s-demo"), dex_running=True
    )
    result = CliRunner().invoke(app, ["infra", "github", "connect", "--no-browser"])

    assert result.exit_code == 0, result.output
    assert [kind for kind, _args, _kw in calls if kind != "namespace_exists"] == ["apply", "restart", "status"]
    (restart,) = [(args, kw) for kind, args, kw in calls if kind == "restart"]
    assert restart[0] == ("deployment/dex",)
    assert (restart[1]["namespace"], restart[1]["context"]) == ("olf-system", "k8s-demo")


def test_connect_on_a_cloud_profile_refuses_without_a_foundation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from olf.common.deployment.errors import DeploymentPreconditionError

    def no_foundation() -> Any:
        raise DeploymentPreconditionError("scaleway foundation Terraform state is missing.")

    calls = _cloud_connect_setup(monkeypatch, tmp_path, facts=no_foundation)
    result = CliRunner().invoke(app, ["infra", "github", "connect", "--no-browser"])

    assert result.exit_code != 0
    assert "Run olf infra deploy first" in result.output
    assert calls == []


def _rsa_pem() -> tuple[str, Any]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    )
    return pem.decode(), key.public_key()


def test_app_jwt_is_an_rs256_token_issued_by_the_app_and_valid_for_ten_minutes() -> None:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    pem, public = _rsa_pem()
    head, claims, signature = github_app.app_jwt(42, pem, now=1_000_000).split(".")
    pad = lambda part: part + "=" * (-len(part) % 4)  # noqa: E731
    assert json.loads(base64.urlsafe_b64decode(pad(head))) == {"alg": "RS256", "typ": "JWT"}
    payload = json.loads(base64.urlsafe_b64decode(pad(claims)))
    assert payload["iss"] == "42" and payload["exp"] - payload["iat"] == 600
    signed = f"{head}.{claims}".encode()
    public.verify(base64.urlsafe_b64decode(pad(signature)), signed, padding.PKCS1v15(), hashes.SHA256())


@pytest.mark.parametrize(("status", "expected"), [(200, True), (404, False), (401, None), (500, None)])
def test_app_installed_maps_the_installation_lookup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: int, expected: bool | None
) -> None:
    pem, _ = _rsa_pem()
    seen: dict[str, Any] = {}

    def urlopen(request: urllib.request.Request, timeout: float) -> Any:
        seen["url"], seen["auth"] = request.full_url, request.get_header("Authorization")
        if status != 200:
            raise urllib.error.HTTPError(request.full_url, status, "x", {}, None)  # type: ignore[arg-type]
        return contextlib.nullcontext()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert github_app.app_installed(host="github.com", organization="acme", app_id=42, pem=pem) is expected
    assert seen["url"] == "https://api.github.com/orgs/acme/installation"
    out = capsys.readouterr()
    assert seen["auth"].removeprefix("Bearer ") not in out.out + out.err


def test_an_unreadable_key_or_network_failure_is_unknown_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    assert github_app.app_installed(host="github.com", organization="acme", app_id=1, pem="not a key") is None
    pem, _ = _rsa_pem()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert github_app.app_installed(host="github.com", organization="acme", app_id=1, pem=pem) is None


@pytest.mark.parametrize(
    ("release", "explorer", "expected"),
    [
        ("5.15.0-microsoft-standard-WSL2", "/mnt/c/Windows/explorer.exe", "explorer"),
        ("5.15.0-microsoft-standard-WSL2", None, "nothing"),
        ("6.1.0-generic", "/mnt/c/Windows/explorer.exe", "webbrowser"),
    ],
)
def test_open_browser_uses_explorer_on_wsl_and_webbrowser_elsewhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, release: str, explorer: str | None, expected: str
) -> None:
    opened: list[str] = []
    record = tmp_path / "explorer-args"
    fixture = tmp_path / "explorer.exe"
    fixture.write_text(f'#!/bin/sh\necho "$1" >> {record}; echo noise; echo noise >&2\n')
    fixture.chmod(0o755)
    monkeypatch.setattr(github_app.platform, "release", lambda: release)
    monkeypatch.setattr(github_app.shutil, "which", lambda _name: str(fixture) if explorer else None)
    monkeypatch.setattr(github_app.webbrowser, "open", lambda url: opened.append(f"webbrowser {url}"))

    github_app.open_browser("http://127.0.0.1:1/")

    if expected == "explorer":
        deadline = time.monotonic() + 5
        # The shell creates the file before `echo` writes to it, so existence alone can read an empty file.
        while not (record.exists() and record.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert record.read_text().strip() == "http://127.0.0.1:1/"
    else:
        assert not record.exists()
    assert opened == (["webbrowser http://127.0.0.1:1/"] if expected == "webbrowser" else [])
    opened.clear()
    github_app.open_browser("http://127.0.0.1:1/", no_browser=True)
    assert opened == []


def test_install_url_uses_the_enterprise_path_on_a_custom_host() -> None:
    assert github_app.install_url("github.com", "olf") == "https://github.com/apps/olf/installations/new"
    assert github_app.install_url("ghe.acme.io", "olf") == "https://ghe.acme.io/github-apps/olf/installations/new"
