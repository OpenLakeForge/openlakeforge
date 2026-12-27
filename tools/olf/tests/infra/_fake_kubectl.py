"""The `kubectl` stand-ins that the tests of the in-cluster Jobs write to PATH."""

# A stand-in for kubectl that keeps Secrets as directories of files, the application ID the Secret was minted for in
# `.app`. It reads and writes the Secrets as the Job does: `get -o json` and `create -f -` with a manifest on stdin.
FAKE_KEY_JOB_KUBECTL = """\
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


# A stand-in for kubectl that keeps Secrets as files, one directory per Secret.
FAKE_CREDENTIALS_JOB_KUBECTL = """\
import base64, json, os, re, sys
from pathlib import Path

root, a = Path(os.environ["FAKE"]), sys.argv[1:]
ns = a[a.index("-n") + 1]
d = root / ns / a[3 if a[0] == "create" else 2]

if a[:2] == ["get", "secret"]:
    if os.environ.get("FAIL_GET") == ns:
        sys.exit("error: the server is currently unable to handle the request")
    if not d.is_dir():
        sys.exit(0 if "--ignore-not-found" in a else 1)
    if "-o" in a and a[a.index("-o") + 1] == "name":
        sys.stdout.write("secret/" + d.name)
    elif "-o" in a:
        f = d / re.search(r'index \\.data "([^"]+)"', a[a.index("-o") + 1]).group(1)
        sys.stdout.write(base64.b64encode(f.read_bytes()).decode() if f.is_file() else "")
elif a[:3] == ["create", "secret", "generic"]:
    d.mkdir(parents=True)  # fails like the API server does when the Secret exists
    for x in (x for x in a if x.startswith("--from-literal=")):
        k, v = x[len("--from-literal="):].split("=", 1)
        (d / k).write_text(v)
elif a[:2] == ["patch", "secret"]:
    for k, v in json.loads(a[a.index("-p") + 1])["stringData"].items():
        (d / k).write_text(v)
else:
    sys.exit("unsupported: " + " ".join(a))
"""
