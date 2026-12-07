"""A Polaris management API and a Kubernetes namespace store for olf's bootstrap.

`FakePolaris` answers as Polaris does: 409 on a repeated create, 500 on a repeated assignment or grant, one-time
credentials on a principal create or rotate. `Cluster` keeps Secrets and ConfigMaps in a JSON file and answers
olf's kubectl calls from it.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

ROOT = ("root", "root-secret-value")
STAGES = ("dev", "prod")
# What release/identity-roles.yaml grants each role on DEV's and PROD's catalogs.
ASSIGNED = {
    "olf-signed-in": {},
    "olf-platform-admin": {"lakehouse_dev": "olf-write", "lakehouse_prod": "olf-write"},
    "olf-data-engineer": {"lakehouse_dev": "olf-write", "lakehouse_prod": "olf-read"},
    "olf-analyst": {"lakehouse_dev": "olf-gold-read", "lakehouse_prod": "olf-gold-read"},
    "olf-viewer": {"lakehouse_prod": "olf-gold-read"},
}
STS = {
    "role_arn": "arn:aws:iam::000000000000:role/polaris-vending",
    "region": "us-east-1",
    "endpoint": "http://seaweedfs-s3.olf-system:8333",
    "sts_endpoint": "http://seaweedfs-s3.olf-system:8333",
}


def conformance_plan(*, person_access: bool = True, sts: bool = True) -> Any:
    """The plan the local root's DEV and PROD stages give the bootstrap, with GitHub sign-in."""
    from olf.infra import polaris_bootstrap as pb

    def credential(principal: str, secret: str, keys: str, namespace: str, *, recreatable: bool = False) -> Any:
        return pb.Credential(principal, secret, f"{keys}_CLIENT_ID", f"{keys}_CLIENT_SECRET", namespace, recreatable)

    stages = tuple(
        pb.StageCatalog(
            stage,
            f"lakehouse_{stage}",
            f"olf-conformance-{stage}-bronze",
            f"olf-conformance-{stage}-silver",
            f"olf-conformance-{stage}-gold",
            processing=credential(
                f"olf-{stage}-processing",
                f"polaris-{stage}-processing-creds",
                "POLARIS_PROCESSING",
                f"olf-{stage}",
                recreatable=True,
            ),
            deployer=credential(
                f"deployer-{stage}",
                f"polaris-{stage}-deployer-creds",
                "POLARIS_DEPLOYER",
                f"olf-{stage}",
                recreatable=True,
            ),
            # Each stage runs its own Trino, which reads it through a namespace-local secretKeyRef.
            catalog=credential(
                f"trino-catalog-{stage}",
                f"polaris-{stage}-trino-catalog-creds",
                "POLARIS",
                f"olf-{stage}",
                recreatable=True,
            ),
            sts=pb.CatalogSts(**STS) if sts else None,
            legacy=(
                credential(f"trino-{stage}", f"polaris-{stage}-trino-creds", "POLARIS_TRINO", f"olf-{stage}"),
                credential(f"floe-{stage}", f"polaris-{stage}-floe-creds", "POLARIS_FLOE", f"olf-{stage}"),
                credential(f"trino-people-{stage}", f"polaris-{stage}-trino-people-creds", "POLARIS", f"olf-{stage}"),
            ),
        )
        for stage in STAGES
    )
    return pb.BootstrapPlan(
        shared_namespace="olf-system",
        stages=stages,
        openmetadata=credential("openmetadata", "polaris-om-creds", "POLARIS_OM", "olf-system"),
        person_access=pb.PersonAccess("github", ASSIGNED) if person_access else None,
    )


class FakePolaris:
    def __init__(self) -> None:
        self.catalogs: dict[str, dict[str, Any]] = {}
        self.principals: dict[str, dict[str, Any]] = {}
        self.principal_roles: dict[str, dict[str, list[str]]] = {}
        self.catalog_roles: dict[str, dict[str, list[str]]] = {}
        self.writes: list[str] = []
        self.issued = 0

    def _issue(self, name: str) -> dict[str, Any]:
        self.issued += 1
        principal = self.principals[name]
        principal.update(clientId=f"cid-{name}-{self.issued}", clientSecret=f"S3CRET-{name}-{self.issued}")
        public = {"name": name, "clientId": principal["clientId"]}
        return {"principal": public, "credentials": {k: principal[k] for k in ("clientId", "clientSecret")}}

    def handle(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if path == "/api/catalog/v1/oauth/tokens":
            return 200, {"access_token": "token", "token_type": "bearer"}
        parts = [unquote(part) for part in path.removeprefix("/api/management/v1/").split("/")]
        if method != "GET":
            self.writes.append(f"{method} {path}")
        match method, parts:
            case "POST", ["catalogs"]:
                if body["name"] in self.catalogs:
                    return 409, {}
                self.catalogs[body["name"]] = {**body, "entityVersion": 1}
                self.catalog_roles[body["name"]] = {}
                return 201, self.catalogs[body["name"]]
            case "GET", ["catalogs", name]:
                return (200, self.catalogs[name]) if name in self.catalogs else (404, {})
            case "PUT", ["catalogs", name]:
                catalog = self.catalogs[name]
                if body.get("currentEntityVersion") != catalog["entityVersion"]:
                    return 409, {"error": "entity version mismatch"}
                catalog["properties"] = body["properties"]
                catalog["entityVersion"] += 1
                return 200, catalog
            case "GET", ["principals"]:
                return 200, {"principals": [{"name": name} for name in self.principals]}
            case "DELETE", ["principal-roles", role]:
                if self.principal_roles.pop(role, None) is None:
                    return 404, {}
                # Polaris drops the role's assignments with it.
                for principal in self.principals.values():
                    principal["roles"] = [held for held in principal["roles"] if held != role]
                return 204, {}
            case "DELETE", ["catalogs", catalog, "catalog-roles", role]:
                return (204, {}) if self.catalog_roles[catalog].pop(role, None) is not None else (404, {})
            case "POST", ["principals"]:
                name = body["principal"]["name"] if "principal" in body else body["name"]
                if name in self.principals:
                    return 409, {}
                self.principals[name] = {"roles": []}
                return 201, self._issue(name)
            case "GET", ["principals", name]:
                return (200, {"name": name}) if name in self.principals else (404, {})
            case "DELETE", ["principals", name]:
                return (204, {}) if self.principals.pop(name, None) is not None else (404, {})
            case "POST", ["principals", name, "rotate"]:
                # Polaris authorises `rotate` only for the principal itself; the fake is always called as root.
                return 403, {"error": {"message": "Principal 'root' is not authorized for op ROTATE_CREDENTIALS"}}
            case "POST", ["principals", name, "reset"]:
                return (200, self._issue(name)) if name in self.principals else (404, {})
            case "GET", ["principals", name, "principal-roles"]:
                if name not in self.principals:
                    return 404, {}
                return 200, {"roles": [{"name": role} for role in self.principals[name]["roles"]]}
            case "PUT", ["principals", name, "principal-roles"]:
                return self._add(self.principals[name]["roles"], body["principalRole"]["name"])
            case "POST", ["principal-roles"]:
                return self._create(self.principal_roles, body["principalRole"]["name"], {})
            case "POST", ["catalogs", catalog, "catalog-roles"]:
                return self._create(self.catalog_roles[catalog], body["catalogRole"]["name"], [])
            case "GET", ["catalogs", catalog, "catalog-roles", role, "grants"]:
                if role not in self.catalog_roles.get(catalog, {}):
                    return 404, {}
                grants = self.catalog_roles[catalog][role]
                return 200, {"grants": [{"type": "catalog", "privilege": privilege} for privilege in grants]}
            case "PUT", ["catalogs", catalog, "catalog-roles", role, "grants"]:
                return self._add(self.catalog_roles[catalog][role], body["grant"]["privilege"])
            case "POST", ["catalogs", catalog, "catalog-roles", role, "grants"]:
                self.catalog_roles[catalog][role].remove(body["grant"]["privilege"])
                return 201, {}
            case "GET", ["principal-roles", role, "catalog-roles", catalog]:
                if role not in self.principal_roles:
                    return 404, {}
                return 200, {"roles": [{"name": name} for name in self.principal_roles[role].get(catalog, [])]}
            case "PUT", ["principal-roles", role, "catalog-roles", catalog]:
                return self._add(self.principal_roles[role].setdefault(catalog, []), body["catalogRole"]["name"])
            case "DELETE", ["principal-roles", role, "catalog-roles", catalog, name]:
                self.principal_roles[role][catalog].remove(name)
                return 204, {}
        return 400, {"error": f"unexpected {method} {path}"}

    @staticmethod
    def _create(collection: dict[str, Any], name: str, empty: object) -> tuple[int, dict[str, Any]]:
        if name in collection:
            return 409, {}
        collection[name] = empty
        return 201, {}

    @staticmethod
    def _add(values: list[str], value: str) -> tuple[int, dict[str, Any]]:
        if value in values:
            return 500, {"error": "duplicate key value violates unique constraint grant_records_pkey"}
        values.append(value)
        return 201, {}

    def state(self) -> dict[str, Any]:
        """Everything a client can observe, less entity versions and the credentials themselves."""
        return {
            "catalogs": {
                name: {k: v for k, v in c.items() if k != "entityVersion"} for name, c in self.catalogs.items()
            },
            "principals": {name: sorted(p["roles"]) for name, p in self.principals.items()},
            "principal_roles": {
                role: {catalog: sorted(names) for catalog, names in catalogs.items() if names}
                for role, catalogs in self.principal_roles.items()
            },
            "catalog_roles": {
                catalog: {role: sorted(grants) for role, grants in roles.items()}
                for catalog, roles in self.catalog_roles.items()
            },
        }

    def owner(self, value: str) -> str:
        """Which principal's current credential `value` is, or `stale`."""
        for name, principal in self.principals.items():
            if value == principal.get("clientId"):
                return f"id of {name}"
            if value == principal.get("clientSecret"):
                return f"secret of {name}"
        return "stale"


@contextmanager
def serve(fake: FakePolaris) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) or b"{}"
            body = json.loads(raw) if self.path.startswith("/api/management") else {}
            status, payload = fake.handle(self.command, self.path, body)
            data = json.dumps(payload, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _serve

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


class Cluster:
    """Secrets and ConfigMaps, `kind/namespace/name` -> plaintext data, persisted to `path`."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.argv: list[list[str]] = []
        # Deployments, as `deployment/<namespace>/<name>`, whose pods are still starting: no available replica.
        self.starting: set[str] = set()
        self.save({})

    def load(self) -> dict[str, dict[str, str]]:
        return json.loads(self.path.read_text())

    def save(self, objects: dict[str, dict[str, str]]) -> None:
        self.path.write_text(json.dumps(objects, sort_keys=True))

    def put(self, kind: str, namespace: str, name: str, data: dict[str, str]) -> None:
        self.save({**self.load(), f"{kind}/{namespace}/{name}": data})

    def state(self, polaris: FakePolaris) -> dict[str, dict[str, str]]:
        """Every object, with each Secret value named by the principal credential it is."""
        return {
            key: {k: polaris.owner(v) for k, v in data.items()} if key.startswith("secret/") else data
            for key, data in self.load().items()
        }

    def run(self, command: Any, *, check: bool = True, input_text: str | None = None, **_: Any) -> Any:
        """olf's kubectl calls, after `kubectl --context <context>`."""
        from olf.common.deployment.errors import CommandExecutionError
        from olf.common.tooling.process import CommandResult

        argv = [str(part) for part in command][3:]
        self.argv.append(argv)
        objects = self.load()
        stdout, returncode = "", 0
        if argv[:2] == ["get", "deployment"]:  # by label selector: every Deployment in the namespace
            prefix = f"deployment/{argv[5]}/"
            items = [
                {
                    "metadata": {"name": key.removeprefix(prefix)},
                    "spec": {"template": {"metadata": {"annotations": data}}},
                }
                for key, data in objects.items()
                if key.startswith(prefix)
            ]
            stdout = json.dumps({"items": items})
        elif argv[:2] == ["get", "pods"]:  # one pod per Deployment, waiting on its image while it is starting
            prefix = f"deployment/{argv[5]}/"
            pods = [
                {
                    "metadata": {"ownerReferences": [{"name": f"{key.removeprefix(prefix)}-5d8f7c9b6"}]},
                    "status": {
                        "containerStatuses": [
                            {"state": {"waiting": {"reason": "ContainerCreating"}}}
                            if key in self.starting
                            else {"state": {"running": {}}, "ready": False}
                        ]
                    },
                }
                for key in objects
                if key.startswith(prefix)
            ]
            stdout = json.dumps({"items": pods})
        elif argv[0] == "get":
            data = objects.get(f"{argv[1]}/{argv[4]}/{argv[2]}")
            stdout = "" if data is None else json.dumps({"data": data}) if "json" in argv else "found\n"
        elif argv[0] == "patch":  # a Deployment's pod-template annotations
            key = f"deployment/{argv[3]}/{argv[1].removeprefix('deployment/')}"
            objects[key] = {**objects[key], **json.loads(argv[-1])["spec"]["template"]["metadata"]["annotations"]}
        elif argv[0] == "delete":
            objects.pop(f"{argv[1]}/{argv[4]}/{argv[2]}", None)
        elif argv[0] in {"create", "apply"}:
            manifest = json.loads(input_text if argv[-1] == "-" else Path(argv[-1]).read_text())
            meta = manifest["metadata"]
            key = f"{manifest['kind'].lower()}/{meta['namespace']}/{meta['name']}"
            if argv[0] == "create" and key in objects:
                returncode = 1
            else:
                objects[key] = dict(manifest.get("stringData") or manifest.get("data") or {})
        elif argv[0] != "rollout":  # a rollout is only recorded in `argv`
            raise AssertionError(f"unexpected kubectl call: {argv}")
        self.save(objects)
        if check and returncode:
            raise CommandExecutionError(command, returncode, stderr="AlreadyExists")
        return CommandResult(tuple(argv), returncode, stdout, "", 0.0)
