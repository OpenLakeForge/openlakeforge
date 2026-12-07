"""The Scaleway keys Job mints one API key per identity only when its Secret is missing, and never prints one."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from test_postgresql_credentials_job import FAKE_KUBECTL

MODULE = Path(__file__).resolve().parents[4] / "infra/terraform/modules/storage/scaleway-object-storage"
TEMPLATE = MODULE / "templates/keys.sh.tftpl"
KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
OPERATOR_KEY = "operator-secret-key-value"
PROJECT = "33333333-3333-4333-8333-333333333333"
IDENTITIES = [
    {
        "name": "openlakeforge-platform",
        "application_id": "app-platform",
        "secret": "platform-s3-creds",
        "namespaces": ["olf-system", "olf-extra"],
    },
    {"name": "openlakeforge-dev", "application_id": "app-dev", "secret": "dev-s3-creds", "namespaces": ["olf-dev"]},
    {"name": "openlakeforge-prod", "application_id": "app-prod", "secret": "prod-s3-creds", "namespaces": ["olf-prod"]},
]

# Scaleway's IAM API as the Job meets it through curl: `-K -` carries the token on stdin, `-o` names the file
# the answer goes to and `-w` asks for the status. A POST returns a fresh key pair; a GET lists the keys in
# the file EXISTING holds, as `application_id=key,key` lines; STATUS makes every call fail with that status.
FAKE_CURL = """\
import json, os, sys
a = sys.argv[1:]
base = os.environ["FAKE"]
opt = lambda flag: a[a.index(flag) + 1] if flag in a else None
stdin = sys.stdin.read() if opt("-K") == "-" else ""
call = {"method": opt("-X"), "url": a[-1], "argv": a, "stdin": stdin, "body": opt("-d")}
with open(base + ".calls", "a") as log:
    log.write(json.dumps(call) + "\\n")
status, answer = "200", {}
if os.environ.get("STATUS"):
    status, answer = os.environ["STATUS"], {"message": "insufficient permissions"}
elif call["method"] == "GET":
    app = call["url"].split("application_id=")[1].split("&")[0]
    existing = dict(line.split("=") for line in open(os.environ.get("EXISTING", os.devnull)).read().split())
    answer = {"api_keys": [{"access_key": key} for key in existing.get(app, "").split(",") if key]}
elif call["method"] == "DELETE":
    status = "204"
elif os.environ.get("EMPTY_ANSWER"):
    answer = {}
else:
    n = sum('"method": "POST"' in line for line in open(base + ".calls"))
    answer = {"access_key": f"SCWMINTED{n:02d}", "secret_key": f"minted-secret-{n:02d}-" + "x" * 20}
with open(opt("-o"), "w") as out:
    json.dump(answer, out)
sys.stdout.write(status)
"""


def _run_job(
    tmp_path: Path, identities: list[dict[str, object]] = IDENTITIES, **env: str
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, source in (("kubectl", FAKE_KUBECTL), ("curl", FAKE_CURL)):
        fake = bin_dir / name
        fake.write_text(f"#!{sys.executable}\n{source}")
        fake.chmod(0o755)
    # What templatefile renders: the variables and the `$${` and `%%{` escapes.
    script = (
        TEMPLATE.read_text()
        .replace("${project_id}", PROJECT)
        .replace("${identities}", json.dumps(identities, separators=(",", ":")))
        .replace("$${", "${")
        .replace("%%{", "%{")
    )
    environment = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE": str(tmp_path / "secrets"),
        "SCW_SECRET_KEY": OPERATOR_KEY,
    } | env
    return subprocess.run(["sh", "-ec", script], env=environment, capture_output=True, text=True)


def _calls(tmp_path: Path) -> list[dict[str, object]]:
    log = tmp_path / "secrets.calls"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _values(secrets: Path) -> dict[Path, str]:
    return {path: path.read_text() for path in secrets.rglob("*") if path.is_file()}


def test_a_fresh_install_mints_one_key_per_identity_and_writes_it_in_each_namespace(tmp_path: Path) -> None:
    result = _run_job(tmp_path)

    secrets = tmp_path / "secrets"
    assert result.returncode == 0, result.stderr
    posts = [json.loads(str(call["body"])) for call in _calls(tmp_path) if call["method"] == "POST"]
    assert posts == [
        {
            "application_id": i["application_id"],
            "default_project_id": PROJECT,
            "description": f"openlakeforge {i['name']}",
        }
        for i in IDENTITIES
    ]
    for key in KEYS:
        assert (secrets / "olf-system/platform-s3-creds" / key).read_text() == (
            secrets / "olf-extra/platform-s3-creds" / key
        ).read_text()
    assert (secrets / "olf-dev/dev-s3-creds/AWS_ACCESS_KEY_ID").read_text() == "SCWMINTED02"
    assert (secrets / "olf-prod/prod-s3-creds/AWS_SECRET_ACCESS_KEY").read_text().startswith("minted-secret-03-")


def test_a_rerun_keeps_every_secret_and_does_not_call_scaleway(tmp_path: Path) -> None:
    first = _run_job(tmp_path)
    values = _values(tmp_path / "secrets")
    calls = len(_calls(tmp_path))

    second = _run_job(tmp_path)

    assert (first.returncode, second.returncode) == (0, 0), first.stderr + second.stderr
    assert _values(tmp_path / "secrets") == values
    assert len(_calls(tmp_path)) == calls
    assert "Secret dev-s3-creds exists in olf-dev; keeping it" in second.stdout


def test_a_missing_secret_is_minted_again_and_the_old_key_of_its_application_is_revoked(tmp_path: Path) -> None:
    _run_job(tmp_path)
    secrets = tmp_path / "secrets"
    kept = _values(secrets / "olf-prod") | _values(secrets / "olf-system")
    for key in KEYS:
        (secrets / "olf-dev/dev-s3-creds" / key).unlink()
    (secrets / "olf-dev/dev-s3-creds").rmdir()
    (tmp_path / "existing").write_text("app-dev=SCWMINTED02 app-prod=SCWMINTED03\n")
    before = len(_calls(tmp_path))

    result = _run_job(tmp_path, EXISTING=str(tmp_path / "existing"))

    assert result.returncode == 0, result.stderr
    assert _values(secrets / "olf-prod") | _values(secrets / "olf-system") == kept
    calls = [(call["method"], str(call["url"]).rsplit("/", 1)[-1]) for call in _calls(tmp_path)[before:]]
    assert calls == [
        ("GET", "api-keys?application_id=app-dev&page_size=100"),
        ("DELETE", "SCWMINTED02"),
        ("POST", "api-keys"),
    ]
    assert (secrets / "olf-dev/dev-s3-creds/AWS_ACCESS_KEY_ID").read_text() == "SCWMINTED04"


def test_a_namespace_copy_missing_after_the_first_run_gets_the_existing_key(tmp_path: Path) -> None:
    _run_job(tmp_path)
    copy = tmp_path / "secrets/olf-extra/platform-s3-creds"
    key = (copy / "AWS_ACCESS_KEY_ID").read_text()
    for name in KEYS:
        (copy / name).unlink()
    copy.rmdir()
    before = len(_calls(tmp_path))

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (copy / "AWS_ACCESS_KEY_ID").read_text() == key
    assert len(_calls(tmp_path)) == before


def test_no_secret_is_printed_and_the_operator_key_stays_out_of_every_command_line(tmp_path: Path) -> None:
    result = _run_job(tmp_path)
    _run_job(tmp_path)

    minted = {value for value in _values(tmp_path / "secrets").values() if value.startswith("minted-secret-")}
    assert result.returncode == 0, result.stderr
    assert len(minted) == len(IDENTITIES)
    assert not any(value in result.stdout + result.stderr for value in minted)
    assert OPERATOR_KEY not in result.stdout + result.stderr
    for call in _calls(tmp_path):
        assert OPERATOR_KEY not in json.dumps(call["argv"])
        assert call["stdin"] == f'header = "X-Auth-Token: {OPERATOR_KEY}"\n'


def test_a_refused_call_stops_the_job_with_the_api_message_and_writes_nothing(tmp_path: Path) -> None:
    result = _run_job(tmp_path, STATUS="403")

    assert result.returncode != 0
    assert "HTTP 403" in result.stderr and "insufficient permissions" in result.stderr
    assert not (tmp_path / "secrets").exists()


def test_an_answer_without_a_key_stops_the_job_and_writes_nothing(tmp_path: Path) -> None:
    result = _run_job(tmp_path, EMPTY_ANSWER="1")

    assert result.returncode != 0
    assert "held no key" in result.stderr
    assert not (tmp_path / "secrets").exists()


def test_no_terraform_file_of_the_module_can_hold_a_key_value() -> None:
    text = "".join(path.read_text() for path in MODULE.glob("*.tf"))

    assert "scaleway_iam_api_key" not in text
    assert "random_" not in text
    assert "secret_key_ref" in text
