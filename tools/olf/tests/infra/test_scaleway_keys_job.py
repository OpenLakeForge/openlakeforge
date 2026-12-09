"""The Scaleway keys Job mints one API key per identity only when no Secret holds one, and never prints one."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

STORAGE = Path(__file__).resolve().parents[4] / "infra/terraform/modules/storage"
MODULE = STORAGE / "scaleway-object-storage"
KEY_JOB = STORAGE / "key-job"
SHARED = KEY_JOB / "templates/keys.sh.tftpl"
FRAGMENT = MODULE / "templates/scaleway.sh.tftpl"
KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
OPERATOR_KEY = "operator-secret-key-value"
PROJECT = "33333333-3333-4333-8333-333333333333"
ORGANIZATION = "44444444-4444-4444-8444-444444444444"
IDENTITIES = [
    {
        "name": "openlakeforge-platform",
        "owner": "app-platform",
        "secret": "platform-s3-creds",
        "namespaces": ["olf-system", "olf-extra"],
    },
    {"name": "openlakeforge-dev", "owner": "app-dev", "secret": "dev-s3-creds", "namespaces": ["olf-dev"]},
    {"name": "openlakeforge-prod", "owner": "app-prod", "secret": "prod-s3-creds", "namespaces": ["olf-prod"]},
]

# A stand-in for kubectl that keeps Secrets as directories of files, the application ID the Secret was minted for in
# `.app`. It reads and writes the Secrets as the Job does: `get -o json` and `create -f -` with a manifest on stdin.
FAKE_KUBECTL = """\
import base64, json, os, shutil, sys
from pathlib import Path

root, a = Path(os.environ["FAKE"]), sys.argv[1:]
ns = a[a.index("-n") + 1] if "-n" in a else None
note = "openlakeforge.io/key-owner"
if a[:2] == ["get", "secret"]:
    d = root / ns / a[2]
    if d.is_dir():
        files = [f for f in d.iterdir() if f.name not in (".app", ".legacy")]
        data = {f.name: base64.b64encode(f.read_bytes()).decode() for f in files}
        key = "openlakeforge.io/scaleway-application-id" if (d / ".legacy").is_file() else note
        meta = {"annotations": {key: (d / ".app").read_text()}} if (d / ".app").is_file() else {}
        print(json.dumps({"metadata": meta, "data": data}))
elif a[:2] == ["delete", "secret"]:
    shutil.rmtree(root / ns / a[2])
elif a == ["create", "-f", "-"]:
    doc = json.load(sys.stdin)
    d = root / doc["metadata"]["namespace"] / doc["metadata"]["name"]
    d.mkdir(parents=True)  # fails like the API server does when the Secret exists
    for key, value in doc["stringData"].items():
        (d / key).write_text(value)
    (d / ".app").write_text(doc["metadata"]["annotations"][note])
else:
    sys.exit("unsupported: " + " ".join(a))
"""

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
    # What templatefile renders: Scaleway's fragment first, then the shared template around it.
    fragment = (
        FRAGMENT.read_text()
        .replace("${project_id}", PROJECT)
        .replace("${organization_id}", ORGANIZATION)
        .replace("$${", "${")
        .replace("%%{", "%{")
    )
    script = (
        SHARED.read_text()
        .replace("${provider_script}", fragment)
        .replace("${identities}", json.dumps(identities, separators=(",", ":")))
        .replace("$${", "${")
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


def _summary(tmp_path: Path, since: int = 0) -> list[tuple[str, str]]:
    return [(str(call["method"]), str(call["url"]).rsplit("/", 1)[-1]) for call in _calls(tmp_path)[since:]]


def _values(secrets: Path) -> dict[Path, str]:
    return {path: path.read_text() for path in secrets.rglob("*") if path.is_file()}


def test_a_fresh_install_mints_one_key_per_identity_and_writes_it_in_each_namespace(tmp_path: Path) -> None:
    result = _run_job(tmp_path)

    secrets = tmp_path / "secrets"
    assert result.returncode == 0, result.stderr
    posts = [json.loads(str(call["body"])) for call in _calls(tmp_path) if call["method"] == "POST"]
    assert posts == [
        {
            "application_id": i["owner"],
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
    assert (secrets / "olf-dev/dev-s3-creds/.app").read_text() == "app-dev"


def test_a_rerun_keeps_every_secret_and_does_not_call_scaleway(tmp_path: Path) -> None:
    first = _run_job(tmp_path)
    values = _values(tmp_path / "secrets")
    calls = len(_calls(tmp_path))

    second = _run_job(tmp_path)

    assert (first.returncode, second.returncode) == (0, 0), first.stderr + second.stderr
    assert _values(tmp_path / "secrets") == values
    assert len(_calls(tmp_path)) == calls
    assert "Secret dev-s3-creds exists in olf-dev; keeping it" in second.stdout


def test_a_missing_secret_is_minted_again_and_the_old_keys_of_its_application_are_revoked(tmp_path: Path) -> None:
    _run_job(tmp_path)
    secrets = tmp_path / "secrets"
    kept = _values(secrets / "olf-prod") | _values(secrets / "olf-system")
    shutil.rmtree(secrets / "olf-dev/dev-s3-creds")
    (tmp_path / "existing").write_text("app-dev=SCWMINTED02 app-prod=SCWMINTED03\n")
    before = len(_calls(tmp_path))

    result = _run_job(tmp_path, EXISTING=str(tmp_path / "existing"))

    assert result.returncode == 0, result.stderr
    assert _values(secrets / "olf-prod") | _values(secrets / "olf-system") == kept
    assert _summary(tmp_path, before) == [
        ("GET", f"api-keys?organization_id={ORGANIZATION}&application_id=app-dev&page_size=100"),
        ("DELETE", "SCWMINTED02"),
        ("POST", "api-keys"),
    ]
    assert (secrets / "olf-dev/dev-s3-creds/AWS_ACCESS_KEY_ID").read_text() == "SCWMINTED04"


def test_a_copy_that_survives_in_any_namespace_is_copied_and_nothing_is_minted_or_revoked(tmp_path: Path) -> None:
    _run_job(tmp_path)
    secrets = tmp_path / "secrets"
    key = (secrets / "olf-extra/platform-s3-creds/AWS_ACCESS_KEY_ID").read_text()
    shutil.rmtree(secrets / "olf-system/platform-s3-creds")
    before = len(_calls(tmp_path))

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (secrets / "olf-system/platform-s3-creds/AWS_ACCESS_KEY_ID").read_text() == key
    assert len(_calls(tmp_path)) == before


def test_a_secret_minted_for_a_replaced_application_is_minted_again(tmp_path: Path) -> None:
    _run_job(tmp_path)
    secrets = tmp_path / "secrets"
    old = (secrets / "olf-dev/dev-s3-creds/AWS_ACCESS_KEY_ID").read_text()
    replaced = [{**i, "owner": "app-dev-2"} if i["name"] == "openlakeforge-dev" else i for i in IDENTITIES]
    before = len(_calls(tmp_path))

    result = _run_job(tmp_path, replaced)

    assert result.returncode == 0, result.stderr
    assert _summary(tmp_path, before)[-1] == ("POST", "api-keys")
    assert len(_calls(tmp_path)) == before + 2
    assert (secrets / "olf-dev/dev-s3-creds/AWS_ACCESS_KEY_ID").read_text() != old
    assert (secrets / "olf-dev/dev-s3-creds/.app").read_text() == "app-dev-2"


def test_a_stale_copy_beside_a_current_one_is_replaced_by_it_without_calling_scaleway(tmp_path: Path) -> None:
    _run_job(tmp_path)
    secrets = tmp_path / "secrets"
    key = (secrets / "olf-system/platform-s3-creds/AWS_ACCESS_KEY_ID").read_text()
    (secrets / "olf-extra/platform-s3-creds/.app").write_text("app-platform-old")
    before = len(_calls(tmp_path))

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (secrets / "olf-extra/platform-s3-creds/AWS_ACCESS_KEY_ID").read_text() == key
    assert (secrets / "olf-extra/platform-s3-creds/.app").read_text() == "app-platform"
    assert len(_calls(tmp_path)) == before


def test_a_secret_with_the_old_scaleway_annotation_is_reused_and_nothing_is_minted(tmp_path: Path) -> None:
    _run_job(tmp_path)
    secrets = tmp_path / "secrets"
    for secret in secrets.glob("*/*"):  # what a deployment from before the generic annotation holds
        (secret / ".legacy").write_text("")
    values = _values(secrets)
    before = len(_calls(tmp_path))

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert len(_calls(tmp_path)) == before
    assert _values(secrets) == values
    assert "Secret dev-s3-creds exists in olf-dev; keeping it" in result.stdout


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
    assert "secret_key_ref" in (KEY_JOB / "main.tf").read_text()
