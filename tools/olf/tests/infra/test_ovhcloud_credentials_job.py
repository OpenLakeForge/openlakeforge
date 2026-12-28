"""The OVHcloud key Job makes a Public Cloud user, its policy and its key only when missing, policy first."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from _fake_kubectl import FAKE_KEY_JOB_KUBECTL

STORAGE = Path(__file__).resolve().parents[4] / "infra/terraform/modules/storage"
SHARED = STORAGE / "key-job/templates/keys.sh.tftpl"
FRAGMENT = STORAGE / "ovhcloud-object-storage/templates/ovhcloud.sh.tftpl"
KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
PREFIX = "openlakeforge:demo:"
POLICIES = {
    "openlakeforge-platform": '{"Statement":[{"Sid":"admin"}]}',
    "openlakeforge-dev": '{"Statement":[{"Sid":"dev"}]}',
}
_ABORT = {"ID": "abort", "Status": "Enabled", "Filter": {"Prefix": ""}}
LIFECYCLES = {"dev-bronze": {"Rules": [_ABORT]}, "ops": {"Rules": [_ABORT, {"ID": "expire-alerts/history/"}]}}
# What the module hands the shared Job: the owner is the user's description, which the Job swaps for the user's id.
IDENTITIES = [
    {
        "name": "openlakeforge-platform",
        "owner": f"{PREFIX}openlakeforge-platform",
        "secret": "ovhcloud-s3-creds",
        "namespaces": ["olf-system", "olf-extra"],
    },
    {
        "name": "openlakeforge-dev",
        "owner": f"{PREFIX}openlakeforge-dev",
        "secret": "ovh-dev-s3-creds",
        "namespaces": ["olf-dev"],
    },
]

# The shared fake, except that reading Secrets in the namespace FAIL_GET names fails.
KUBECTL = f"""\
import os, sys
args = sys.argv[1:]
if args[:2] == ["get", "secret"] and args[args.index("-n") + 1] == os.environ.get("FAIL_GET"):
    sys.exit(1)
{FAKE_KEY_JOB_KUBECTL}"""

# The API as the Job sees it: a token endpoint, then the project's users with their policies and S3 credentials. State
# lives in files under $API so a rerun finds what the last one made, and every call is logged in order.
FAKE_CURL = """\
#!{python}
import json, os, sys
from pathlib import Path

api = Path(os.environ["API"])
a = sys.argv[1:]
method = a[a.index("-X") + 1] if "-X" in a else "GET"
headers = [a[i + 1] for i, x in enumerate(a) if x == "-H"]
url = a[-1]
body = next((a[i + 1] for i, x in enumerate(a) if x in ("-d", "--data")), None)
if body == "@-":
    body = sys.stdin.read()

def log(line):
    with open(api / "calls.log", "a") as out:
        out.write(line + "\\n")

def load(name, default):
    path = api / name
    return json.loads(path.read_text()) if path.exists() else default

def save(name, value):
    (api / name).write_text(json.dumps(value))

if url.endswith("/oauth2/token"):
    log("token")
    assert "client_id=cid" in body and "client_secret=csecret" in body, body
    print(json.dumps({{"access_token": "tok"}}))
    sys.exit(0)

assert "Authorization: Bearer tok" in headers, headers
path = url.split("/cloud/project/proj", 1)[1]
users = load("users.json", [])
log(f"{{method}} {{path}}")
if path == "/user" and method == "GET":
    print(json.dumps(users))
elif path == "/user" and method == "POST":
    request = json.loads(body)
    assert request["roles"] == ["objectstore_operator"], request
    user = {{"id": 100 + len(users), "description": request["description"], "status": "ok"}}
    save("users.json", users + [user])
    print(json.dumps(user))
elif path.endswith("/policy") and method == "POST":
    if os.environ.get("FAIL_POLICY") == path.split("/")[2]:
        sys.stderr.write("curl: (22) The requested URL returned error: 400\\n")
        sys.exit(22)
    policies = load("policies.json", {{}})
    policies[path.split("/")[2]] = json.loads(body)["policy"]
    save("policies.json", policies)
    print("{{}}")
elif path.endswith("/s3Credentials") and method == "POST":
    uid = path.split("/")[2]
    assert uid in load("policies.json", {{}}), "a key was minted for a user with no policy"
    n = load("counter.json", 0)
    save("counter.json", n + 1)
    key = {{"uid": uid, "access": f"AK{{uid}}x{{n}}", "secret": f"SK{{uid}}x{{n}}"}}
    save("minted.json", load("minted.json", []) + [key])
    print(json.dumps({{"access": key["access"], "secret": key["secret"], "userId": uid}}))
elif method == "GET" and path.endswith("/s3Credentials"):
    uid = path.split("/")[2]
    if os.environ.get("FAIL_LIST") == uid:
        sys.stderr.write("curl: (22) The requested URL returned error: 503\\n")
        sys.exit(22)
    print(json.dumps([{{"access": k["access"]}} for k in load("minted.json", []) if k["uid"] == uid]))
elif method == "DELETE" and "/s3Credentials/" in path:
    access = path.rsplit("/", 1)[1]
    save("minted.json", [k for k in load("minted.json", []) if k["access"] != access])
    print("")
elif method == "GET" and path.startswith("/user/"):
    print(json.dumps(next(u for u in users if str(u["id"]) == path.split("/")[2])))
else:
    sys.exit("unsupported: " + method + " " + path)
"""

# S3 on the bucket side: head-bucket succeeds for a bucket a previous call made, and every call logs its signing key.
FAKE_AWS = """\
#!{python}
import os, sys
from pathlib import Path

api = Path(os.environ["API"])
a = sys.argv[1:]
verb = a[a.index("s3api") + 1]
bucket = a[a.index("--bucket") + 1]
with open(api / "calls.log", "a") as out:
    out.write(f"aws {{verb}} {{bucket}} as {{os.environ.get('AWS_ACCESS_KEY_ID')}}\\n")
made = api / "buckets"
made.mkdir(exist_ok=True)
if verb == "head-bucket":
    sys.exit(0 if (made / bucket).exists() else 255)
if verb == "put-bucket-lifecycle-configuration":
    if os.environ.get("FAIL_LIFECYCLE") == bucket:
        sys.exit("An error occurred (AccessDenied)")
    (api / f"lifecycle-{{bucket}}.json").write_text(a[a.index("--lifecycle-configuration") + 1])
    sys.exit(0)
(made / bucket).touch()
"""


def _run_job(
    tmp_path: Path,
    *,
    fail_policy_for: str = "",
    fail_get_in: str = "",
    fail_list_for: str = "",
    fail_lifecycle_of: str = "",
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (tmp_path / "api").mkdir(exist_ok=True)
    (bin_dir / "kubectl").write_text(f"#!{sys.executable}\n{KUBECTL}")
    (bin_dir / "curl").write_text(FAKE_CURL.format(python=sys.executable))
    (bin_dir / "aws").write_text(FAKE_AWS.format(python=sys.executable))
    (bin_dir / "sleep").write_text("#!/bin/sh\n")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    # What templatefile renders: OVHcloud's fragment first, then the shared template around it.
    fragment = (
        FRAGMENT.read_text()
        .replace("${token_url}", "https://auth.example/oauth2/token")
        .replace("${api_base}", "https://api.example/1.0")
        .replace("${service_name}", "proj")
        .replace("${region}", "gra")
        .replace("${endpoint}", "https://s3.gra.io.cloud.ovh.net")
        .replace("${buckets}", "dev-bronze ops")
        .replace("${policies}", json.dumps(POLICIES, separators=(",", ":")))
        .replace("${lifecycles}", json.dumps(LIFECYCLES, separators=(",", ":")))
    )
    script = (
        SHARED.read_text()
        .replace("${provider_script}", fragment)
        .replace("${identities}", json.dumps(IDENTITIES, separators=(",", ":")))
        .replace("$${", "${")
    )
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE": str(tmp_path / "secrets"),
        "API": str(tmp_path / "api"),
        "OVH_CLIENT_ID": "cid",
        "OVH_CLIENT_SECRET": "csecret",
        "FAIL_POLICY": fail_policy_for,
        "FAIL_GET": fail_get_in,
        "FAIL_LIST": fail_list_for,
        "FAIL_LIFECYCLE": fail_lifecycle_of,
    }
    return subprocess.run(["sh", "-ec", script], env=env, capture_output=True, text=True)


def _calls(tmp_path: Path) -> list[str]:
    log = tmp_path / "api/calls.log"
    return log.read_text().splitlines() if log.exists() else []


def _secret(tmp_path: Path, namespace: str, name: str) -> dict[str, str]:
    return {key: (tmp_path / "secrets" / namespace / name / key).read_text() for key in KEYS}


def test_each_identity_gets_a_user_then_its_policy_then_its_key_and_the_buckets_are_made_with_the_platform_key(
    tmp_path: Path,
) -> None:
    result = _run_job(tmp_path)

    calls = _calls(tmp_path)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "api/policies.json").read_text()) == {
        "100": POLICIES["openlakeforge-platform"],
        "101": POLICIES["openlakeforge-dev"],
    }
    assert (tmp_path / "secrets/olf-dev/ovh-dev-s3-creds/.app").read_text() == "101"
    for uid in ("100", "101"):
        assert calls.index(f"POST /user/{uid}/policy") < calls.index(f"POST /user/{uid}/s3Credentials")
    platform = _secret(tmp_path, "olf-system", "ovhcloud-s3-creds")
    assert platform == _secret(tmp_path, "olf-extra", "ovhcloud-s3-creds")
    assert _secret(tmp_path, "olf-dev", "ovh-dev-s3-creds") != platform
    assert [call for call in calls if call.startswith("aws")] == [
        f"aws head-bucket dev-bronze as {platform['AWS_ACCESS_KEY_ID']}",
        f"aws create-bucket dev-bronze as {platform['AWS_ACCESS_KEY_ID']}",
        f"aws put-bucket-lifecycle-configuration dev-bronze as {platform['AWS_ACCESS_KEY_ID']}",
        f"aws head-bucket ops as {platform['AWS_ACCESS_KEY_ID']}",
        f"aws create-bucket ops as {platform['AWS_ACCESS_KEY_ID']}",
        f"aws put-bucket-lifecycle-configuration ops as {platform['AWS_ACCESS_KEY_ID']}",
    ]


def test_a_rerun_finds_its_users_by_description_and_rotates_nothing(tmp_path: Path) -> None:
    first = _run_job(tmp_path)
    before = {path: path.read_text() for path in (tmp_path / "secrets").rglob("*") if path.is_file()}
    (tmp_path / "api/calls.log").unlink()

    second = _run_job(tmp_path)

    calls = _calls(tmp_path)
    assert (first.returncode, second.returncode) == (0, 0), first.stderr + second.stderr
    assert {path: path.read_text() for path in before} == before
    assert "POST /user" not in calls
    assert not any(call.startswith(("POST ", "DELETE ")) and "/s3Credentials" in call for call in calls)
    imports = sorted(call for call in calls if call.endswith("/policy"))
    assert imports == ["POST /user/100/policy", "POST /user/101/policy"]
    assert not any(call.startswith("aws create-bucket") for call in calls)
    assert "Bucket ops exists" in second.stdout


def _lifecycle(tmp_path: Path, bucket: str) -> dict:
    return json.loads((tmp_path / f"api/lifecycle-{bucket}.json").read_text())


def test_each_bucket_gets_its_own_lifecycle_rules_one_that_already_exists_included(tmp_path: Path) -> None:
    (tmp_path / "api/buckets").mkdir(parents=True)
    (tmp_path / "api/buckets/ops").touch()

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Bucket ops exists" in result.stdout
    assert {bucket: _lifecycle(tmp_path, bucket) for bucket in LIFECYCLES} == LIFECYCLES


def test_refused_lifecycle_rules_are_a_warning_and_the_other_buckets_still_get_theirs(tmp_path: Path) -> None:
    result = _run_job(tmp_path, fail_lifecycle_of="dev-bronze")

    assert result.returncode == 0, result.stderr
    assert "WARNING: no lifecycle rules on bucket dev-bronze" in result.stderr
    assert "Set the lifecycle rules of bucket dev-bronze" not in result.stdout
    assert _lifecycle(tmp_path, "ops") == LIFECYCLES["ops"]


def test_a_user_of_another_deployment_or_a_deleted_one_is_not_reused(tmp_path: Path) -> None:
    (tmp_path / "api").mkdir()
    (tmp_path / "api/users.json").write_text(
        json.dumps(
            [
                {"id": 7, "description": "openlakeforge:other:openlakeforge-platform", "status": "ok"},
                {"id": 8, "description": f"{PREFIX}openlakeforge-platform", "status": "deleted"},
            ]
        )
    )

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _calls(tmp_path).count("POST /user") == 2
    assert "POST /user/7/policy" not in _calls(tmp_path)
    assert "POST /user/8/policy" not in _calls(tmp_path)


def test_a_failed_policy_import_fails_the_job_before_any_key_is_minted_or_written_for_that_user(tmp_path: Path) -> None:
    result = _run_job(tmp_path, fail_policy_for="101")

    calls = _calls(tmp_path)
    assert result.returncode != 0
    assert not any(call.startswith("POST ") and call.endswith("/s3Credentials") for call in calls)
    assert not (tmp_path / "secrets").exists()


def test_a_namespace_missing_its_copy_gets_the_existing_key_and_none_is_minted(tmp_path: Path) -> None:
    _run_job(tmp_path)
    key = _secret(tmp_path, "olf-system", "ovhcloud-s3-creds")
    shutil.rmtree(tmp_path / "secrets/olf-extra/ovhcloud-s3-creds")
    (tmp_path / "api/calls.log").unlink()

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _secret(tmp_path, "olf-extra", "ovhcloud-s3-creds") == key
    assert not any(call.startswith("POST ") and call.endswith("/s3Credentials") for call in _calls(tmp_path))


def test_no_key_or_api_secret_is_printed(tmp_path: Path) -> None:
    result = _run_job(tmp_path)

    values = [path.read_text() for path in (tmp_path / "secrets").rglob("AWS_*") if path.is_file()]
    assert result.returncode == 0, result.stderr
    assert values
    assert not any(value in result.stdout + result.stderr for value in [*values, "csecret"])


def test_a_failed_secret_read_stops_the_job_instead_of_minting_a_key(tmp_path: Path) -> None:
    _run_job(tmp_path)
    (tmp_path / "api/calls.log").unlink()

    result = _run_job(tmp_path, fail_get_in="olf-dev")

    assert result.returncode != 0
    assert not any(call.startswith("POST ") and call.endswith("/s3Credentials") for call in _calls(tmp_path))


def test_a_secret_holding_a_deleted_users_key_is_replaced_by_a_key_of_the_new_user(tmp_path: Path) -> None:
    _run_job(tmp_path)
    old = _secret(tmp_path, "olf-dev", "ovh-dev-s3-creds")
    users = json.loads((tmp_path / "api/users.json").read_text())
    for user in users:
        if user["description"].endswith("openlakeforge-dev"):
            user["status"] = "deleted"
    (tmp_path / "api/users.json").write_text(json.dumps(users))

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _secret(tmp_path, "olf-dev", "ovh-dev-s3-creds") != old
    assert (tmp_path / "secrets/olf-dev/ovh-dev-s3-creds/.app").read_text() == "102"


def test_a_secret_from_before_the_owner_annotation_is_kept_when_the_user_holds_its_key(tmp_path: Path) -> None:
    _run_job(tmp_path)
    for annotation in (tmp_path / "secrets").glob("*/*/.app"):
        annotation.unlink()  # what a deployment from before the annotation holds
    before = {path: path.read_text() for path in (tmp_path / "secrets").rglob("*") if path.is_file()}
    (tmp_path / "api/calls.log").unlink()

    result = _run_job(tmp_path)

    calls = _calls(tmp_path)
    assert result.returncode == 0, result.stderr
    assert {path: path.read_text() for path in before} == before
    assert "GET /user/101/s3Credentials" in calls
    assert not any(call.startswith(("POST ", "DELETE ")) and "/s3Credentials" in call for call in calls)


def test_an_unannotated_secret_whose_key_the_user_does_not_hold_is_replaced(tmp_path: Path) -> None:
    _run_job(tmp_path)
    (tmp_path / "secrets/olf-dev/ovh-dev-s3-creds/.app").unlink()
    (tmp_path / "secrets/olf-dev/ovh-dev-s3-creds/AWS_ACCESS_KEY_ID").write_text("AKunknown")

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _secret(tmp_path, "olf-dev", "ovh-dev-s3-creds")["AWS_ACCESS_KEY_ID"] != "AKunknown"
    assert (tmp_path / "secrets/olf-dev/ovh-dev-s3-creds/.app").read_text() == "101"


def test_a_key_revoked_outside_the_job_is_replaced_not_copied(tmp_path: Path) -> None:
    _run_job(tmp_path)
    old = _secret(tmp_path, "olf-dev", "ovh-dev-s3-creds")
    minted = json.loads((tmp_path / "api/minted.json").read_text())
    (tmp_path / "api/minted.json").write_text(json.dumps([key for key in minted if key["uid"] != "101"]))

    result = _run_job(tmp_path)

    assert result.returncode == 0, result.stderr
    held = [key["access"] for key in json.loads((tmp_path / "api/minted.json").read_text()) if key["uid"] == "101"]
    assert _secret(tmp_path, "olf-dev", "ovh-dev-s3-creds") != old
    assert [_secret(tmp_path, "olf-dev", "ovh-dev-s3-creds")["AWS_ACCESS_KEY_ID"]] == held


def test_a_new_key_revokes_the_earlier_keys_of_its_user_first(tmp_path: Path) -> None:
    _run_job(tmp_path)
    shutil.rmtree(tmp_path / "secrets/olf-dev/ovh-dev-s3-creds")
    (tmp_path / "api/calls.log").unlink()

    result = _run_job(tmp_path)

    calls = _calls(tmp_path)
    assert result.returncode == 0, result.stderr
    revoke = calls.index("DELETE /user/101/s3Credentials/AK101x1")
    assert calls.index("GET /user/101/s3Credentials") < revoke < calls.index("POST /user/101/s3Credentials")
    assert [key["access"] for key in json.loads((tmp_path / "api/minted.json").read_text()) if key["uid"] == "101"] == [
        _secret(tmp_path, "olf-dev", "ovh-dev-s3-creds")["AWS_ACCESS_KEY_ID"]
    ]
    assert "Revoked key AK101x1 of user 101" in result.stdout


def test_a_failed_credential_lookup_stops_the_job_instead_of_minting_or_keeping(tmp_path: Path) -> None:
    _run_job(tmp_path)
    for annotation in (tmp_path / "secrets").glob("*/*/.app"):
        annotation.unlink()
    (tmp_path / "api/calls.log").unlink()

    result = _run_job(tmp_path, fail_list_for="101")

    assert result.returncode != 0
    assert not any(call.startswith(("POST ", "DELETE ")) and "/s3Credentials" in call for call in _calls(tmp_path))
