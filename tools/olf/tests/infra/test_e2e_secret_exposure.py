from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from olf.infra import k8s
from olf.infra.e2e import _secret_exposure as exposure
from olf.infra.e2e._shell import E2EError

ADMIN = "A" * 32
CLIENT = "c1ientSecret0123456789abcdefXYZ"
CREDENTIALS = {"dex-admin-creds/password": ADMIN, "dex-client-perimeter/client-secret": CLIENT}


def test_clean_surfaces_pass_and_an_unreadable_one_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []
    monkeypatch.setattr(exposure.log, "info", messages.append)

    exposure.scan(CREDENTIALS, {"ConfigMaps in olf-system": "{}", "logs of pod/x": None})

    assert messages == ["Skipping the exposure scan of logs of pod/x: unavailable."]


@pytest.mark.parametrize("leak", [CLIENT, base64.b64encode(CLIENT.encode()).decode()])
def test_a_leaking_surface_fails_naming_surface_and_secret_but_not_the_value(leak: str) -> None:
    surfaces = {"Terraform state of local": f'{{"data": "{leak}"}}', "ConfigMaps in olf-system": "clean"}

    with pytest.raises(E2EError) as raised:
        exposure.scan(CREDENTIALS, surfaces)

    message = str(raised.value)
    assert "Terraform state of local contains the value of Secret dex-client-perimeter/client-secret" in message
    assert "ConfigMaps" not in message
    assert CLIENT not in message and leak not in message


def test_values_too_short_to_scan_for_are_rejected_without_printing_them() -> None:
    with pytest.raises(E2EError, match=r"dex-admin-creds/password: shorter than 16") as raised:
        exposure.scan({"dex-admin-creds/password": "hunter2"}, {"logs": "hunter2"})

    assert "hunter2" not in str(raised.value)


IDENTITY = {"clients": {"perimeter": {"secret_ref": {"name": "dex-client-perimeter", "key": "client-secret"}}}}


def _cfg() -> Any:
    return SimpleNamespace(platform_namespace="olf-system", kube_context="ctx", environ=None)


def test_credentials_come_from_the_secrets_the_contract_and_deployment_name(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        ("dex-client-perimeter", "client-secret"): CLIENT,
        ("oauth2-proxy-cookie", "cookie-secret"): "k" * 32,
    }

    def secret_value(name: str, key: str, _namespace: str, **_kwargs: Any) -> str:
        if (name, key) not in values:
            raise k8s.KubectlError("not found")
        return values[(name, key)]

    monkeypatch.setattr(exposure.k8s, "secret_value", secret_value)
    monkeypatch.setattr(exposure.log, "info", lambda _message: None)

    assert exposure._credentials(_cfg(), IDENTITY) == {
        "dex-client-perimeter/client-secret": CLIENT,
        "oauth2-proxy-cookie/cookie-secret": "k" * 32,
    }


def test_state_files_are_read_and_a_missing_one_is_unavailable(tmp_path: Path) -> None:
    platform, foundation = tmp_path / "local", tmp_path / "foundation"
    platform.mkdir()
    (platform / "terraform.tfstate").write_text('{"version": 4}')
    cfg = SimpleNamespace(contract_terraform_dir=platform, foundation_terraform_dir=foundation, environ=None)

    assert exposure._state_surfaces(cfg) == {
        "Terraform state of local": '{"version": 4}',
        "Terraform state of foundation": None,
    }


def test_a_json_escaped_value_is_a_leak() -> None:
    password = 'long"pass\\word12345'
    text = json.dumps({"data": password})

    assert password not in text
    assert exposure.find_exposures({"mail/pw": password}, {"ConfigMaps in olf-system": text})


def test_every_stage_namespace_is_scanned_not_only_the_selected_one() -> None:
    cfg = SimpleNamespace(platform_namespace="olf-system", namespace="olf-dev", shared_namespace="olf-system")
    contracts = {"stages": {"dev": {"namespace": "olf-dev"}, "prod": {"namespace": "olf-prod"}}}

    assert exposure.scan_namespaces(cfg, contracts) == ("olf-system", "olf-dev", "olf-prod")
    # Single-namespace roots carry no stage namespaces; the health namespaces are the whole set.
    assert exposure.scan_namespaces(cfg, {"stages": {"dev": {}}}) == ("olf-system", "olf-dev")


def test_failing_to_list_the_secrets_is_an_error_not_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exposure, "_kubectl_text", lambda _cfg, _args: None)

    with pytest.raises(E2EError, match="cannot list the Secrets in olf-dev"):
        exposure.migrated_credentials(_cfg(), ("olf-dev",))


def test_migrated_credentials_are_found_in_every_namespace_by_name_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        ("olf-system", "openmetadata-admin", "admin-password"): "o" * 28,
        ("olf-system", "postgresql-admin-creds", "postgres-password"): "p" * 32,
        ("olf-dev", "superset-credentials", "secret-key"): "s" * 64,
        ("olf-dev", "superset-credentials", "admin-password"): "short",
        ("olf-dev", "postgresql-dagster-dev-creds", "postgresql-password"): "d" * 32,
        ("olf-system", "seaweedfs-s3-creds", "AWS_SECRET_ACCESS_KEY"): "a" * 40,
        ("olf-dev", "seaweedfs-dev-s3-creds", "AWS_SECRET_ACCESS_KEY"): "b" * 40,
        ("olf-system", "external-s3-creds", "AWS_SECRET_ACCESS_KEY"): "e" * 40,
    }

    def secret_value(name: str, key: str, namespace: str, **_kwargs: Any) -> str:
        if (namespace, name, key) not in values:
            raise k8s.KubectlError("not found")
        return values[(namespace, name, key)]

    def listing(_cfg: Any, args: list[str]) -> str:
        names = {
            "olf-system": ["postgresql-admin-creds", "seaweedfs-s3-creds"],
            "olf-dev": ["postgresql-dagster-dev-creds", "dagster-x", "seaweedfs-dev-s3-creds"],
        }
        return "\n".join(f"secret/{name}" for name in names[args[3]])

    monkeypatch.setattr(exposure.k8s, "secret_value", secret_value)
    monkeypatch.setattr(exposure, "_kubectl_text", listing)

    assert exposure.migrated_credentials(_cfg(), ("olf-system", "olf-dev")) == {
        "olf-system/openmetadata-admin/admin-password": "o" * 28,
        "olf-system/postgresql-admin-creds/postgres-password": "p" * 32,
        "olf-dev/superset-credentials/secret-key": "s" * 64,
        "olf-dev/postgresql-dagster-dev-creds/postgresql-password": "d" * 32,
        "olf-system/seaweedfs-s3-creds/AWS_SECRET_ACCESS_KEY": "a" * 40,
        "olf-dev/seaweedfs-dev-s3-creds/AWS_SECRET_ACCESS_KEY": "b" * 40,
        "olf-system/external-s3-creds/AWS_SECRET_ACCESS_KEY": "e" * 40,
    }


def test_a_leaked_polaris_principal_credential_fails_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    processing, catalog, deployer, crawler = "p" * 32, "t" * 32, "d" * 32, "m" * 32
    secrets = {
        ("olf-dev", "polaris-dev-processing-creds"): {
            "POLARIS_PROCESSING_CLIENT_ID": "olf-dev-processing",
            "POLARIS_PROCESSING_CLIENT_SECRET": processing,
        },
        ("olf-dev", "polaris-dev-trino-catalog-creds"): {"POLARIS_CLIENT_ID": "id", "POLARIS_CLIENT_SECRET": catalog},
        ("olf-dev", "polaris-dev-deployer-creds"): {"POLARIS_DEPLOYER_CLIENT_SECRET": deployer},
        ("olf-system", "polaris-om-creds"): {"POLARIS_OM_CLIENT_SECRET": crawler},
        # Not a principal's Secret: the scan already covers the root credential by name.
        ("olf-system", "polaris-bootstrap-credentials"): {"ROOT_CLIENT_SECRET": "r" * 32},
    }

    def secret_value(name: str, key: str, namespace: str, **_kwargs: Any) -> str:
        if key not in secrets.get((namespace, name), {}):
            raise k8s.KubectlError("not found")
        return secrets[(namespace, name)][key]

    def kubectl_text(_cfg: Any, args: list[str]) -> str:
        if args[:2] == ["get", "secrets"]:
            return "\n".join(f"secret/{name}" for namespace, name in secrets if namespace == args[3])
        return json.dumps({"data": dict.fromkeys(secrets[(args[4], args[2])], "")})

    monkeypatch.setattr(exposure.k8s, "secret_value", secret_value)
    monkeypatch.setattr(exposure, "_kubectl_text", kubectl_text)

    credentials = exposure.migrated_credentials(_cfg(), ("olf-system", "olf-dev"))

    assert credentials == {
        "olf-system/polaris-bootstrap-credentials/ROOT_CLIENT_SECRET": "r" * 32,
        "olf-system/polaris-om-creds/POLARIS_OM_CLIENT_SECRET": crawler,
        "olf-dev/polaris-dev-deployer-creds/POLARIS_DEPLOYER_CLIENT_SECRET": deployer,
        "olf-dev/polaris-dev-processing-creds/POLARIS_PROCESSING_CLIENT_SECRET": processing,
        "olf-dev/polaris-dev-trino-catalog-creds/POLARIS_CLIENT_SECRET": catalog,
    }
    with pytest.raises(E2EError) as raised:
        exposure.scan(credentials, {"logs of pod/trino-0 in olf-dev": f"minting a token with {processing}"})
    message = str(raised.value)
    assert "olf-dev/polaris-dev-processing-creds/POLARIS_PROCESSING_CLIENT_SECRET" in message
    assert processing not in message


def _backup_directory(tmp_path: Path) -> Path:
    backup = tmp_path / "backup"
    (backup / "postgres").mkdir(parents=True)
    (backup / "objects" / "bronze").mkdir(parents=True)
    (backup / "postgres" / "polaris.dump").write_bytes(b"PGDMP\x00\xff\xfe" + CLIENT.encode() + b"\x00")
    (backup / "objects" / "bronze" / "orders.csv").write_text("id,total\n1,10\n")
    (backup / "secrets.enc").write_bytes(b"OLFSEC\x01" + ADMIN.encode())
    return backup


def test_a_secret_in_a_binary_backup_file_is_found_by_path_and_the_excluded_bundle_is_not_read(tmp_path: Path) -> None:
    backup = _backup_directory(tmp_path)

    with pytest.raises(E2EError) as raised:
        exposure.scan(CREDENTIALS, exposure.file_surfaces([backup], exclude={"secrets.enc"}))

    message = str(raised.value)
    dump = backup / "postgres" / "polaris.dump"
    assert f"{dump} contains the value of Secret dex-client-perimeter/client-secret" in message
    assert "secrets.enc" not in message and "dex-admin-creds" not in message
    assert CLIENT not in message and ADMIN not in message


def test_file_surfaces_walk_directories_and_take_single_files(tmp_path: Path) -> None:
    backup = _backup_directory(tmp_path)

    surfaces = exposure.file_surfaces([backup, backup / "objects" / "bronze" / "orders.csv"], exclude={"secrets.enc"})

    assert sorted(Path(path).name for path in surfaces) == ["orders.csv", "polaris.dump"]


def test_a_clean_directory_passes_and_an_environment_value_is_scanned_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "backup.log").write_text("Backed up 5 databases\n")
    monkeypatch.setattr(exposure, "secret_values", lambda _cfg: dict(CREDENTIALS))
    passphrase = "pass-phrase-0123456789abcdef"

    exposure.check_files_for_exposure(_cfg(), [logs], extra={"backup passphrase": passphrase})
    (logs / "restore.log").write_text(f"passphrase={passphrase}\n")
    with pytest.raises(E2EError) as raised:
        exposure.check_files_for_exposure(_cfg(), [logs], extra={"backup passphrase": passphrase})

    assert "restore.log contains the value of Secret backup passphrase" in str(raised.value)
    assert passphrase not in str(raised.value)


def test_a_path_that_does_not_exist_is_an_error_not_a_clean_scan(tmp_path: Path) -> None:
    with pytest.raises(E2EError, match="cannot scan .*missing: not found"):
        exposure.check_files_for_exposure(_cfg(), [tmp_path / "missing"])


@pytest.mark.parametrize(
    "form",
    [
        CLIENT,
        base64.b64encode(CLIENT.encode()).decode(),
        json.dumps(CLIENT)[1:-1],
        "c1ientSecret0123",  # a value cut short, as Playwright elides long text
        CLIENT[5:20],
    ],
)
def test_redact_replaces_any_form_or_part_of_a_value_with_its_label(form: str) -> None:
    redacted = exposure.redact(f"Expected 'ok', received 'token={form}' at https://x/", CREDENTIALS)
    assert redacted == "Expected 'ok', received 'token=<redacted:dex-client-perimeter/client-secret>' at https://x/"


def test_redact_keeps_ordinary_text_puts_it_on_one_line_and_cuts_it_after_redacting() -> None:
    assert exposure.redact("net::ERR_NAME_NOT_RESOLVED\nCall log:\n  - navigating", CREDENTIALS) == (
        "net::ERR_NAME_NOT_RESOLVED Call log: - navigating"
    )
    long = exposure.redact(f"{ADMIN} " + "x" * 1000, CREDENTIALS, limit=40)
    assert long == "<redacted:dex-admin-creds/password> xxx…" and len(long) == 40
    assert "AAAAAAAA" not in long


def test_redact_finds_a_value_percent_encoded_in_a_url() -> None:
    value = "a/b+c=d&e/f+g=h&i/j"
    redacted = exposure.redact("https://dex/callback?code=a%2Fb%2Bc%3Dd%26e%2Ff%2Bg%3Dh%26i%2Fj&state=1", {"k": value})
    assert redacted == "https://dex/callback?code=<redacted:k>&state=1"
