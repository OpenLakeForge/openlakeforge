"""An in-memory OpenMetadata for the reconciler tests."""

from __future__ import annotations

import copy
import urllib.parse
from collections.abc import Mapping
from typing import Any

from openlakeforge_services.openmetadata import OpenMetadataError, fqn_part

_CREATE_FIELDS = {
    "glossaryTerms": {
        "glossary",
        "parent",
        "name",
        "displayName",
        "description",
        "style",
        "synonyms",
        "relatedTerms",
        "references",
        "conceptMappings",
        "reviewers",
        "owners",
        "tags",
        "provider",
        "mutuallyExclusive",
        "extension",
        "domains",
    },  # fmt: skip
    "glossaries": {
        "name",
        "displayName",
        "description",
        "reviewers",
        "owners",
        "tags",
        "provider",
        "mutuallyExclusive",
        "domains",
        "extension",
    },  # fmt: skip
}


_ENTITY_STATUSES = {"Draft", "In Review", "Approved", "Archived", "Deprecated", "Rejected", "Unprocessed"}


class FakeOpenMetadata:
    """An in-memory OpenMetadata 1.13.6 holding what its REST API returns for the endpoints the reconciler uses.

    Shapes follow what 1.13.6 answers: entities carry `id` and `fullyQualifiedName`, a missing name is a 404 with
    an error body, a create returns the entity, and JSON Patch is applied to the stored entity.
    """

    def __init__(self) -> None:
        self.entities: dict[str, dict[str, dict]] = {}
        self.types = {
            name: {"id": f"type-{name}", "name": name, "customProperties": []}
            for name in (
                "domain",
                "dataProduct",
                "databaseSchema",
                "table",
                "container",
                "glossary",
                "glossaryTerm",
                "string",
            )
        }
        self.calls: list[tuple[str, str]] = []
        # Paths the server answers 200 to and then does not keep, as 1.13.6 does for `lifecycleStage`.
        self.ignored_paths: set[str] = set()
        # 2.x: while the approval workflow runs, only it may change a term's status.
        self.approval_workflow_suspended = False
        # Who is signed in; the server records it on every tag label and lineage edge that account adds.
        self.user = {"name": "olf-automation", "isBot": True}
        self._ids = 0

    def _stamp(self, entity: dict) -> None:
        for label in entity.get("tags") or []:
            label.setdefault("appliedBy", self.user["name"])

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] != "GET"]

    def seed(self, collection: str, fqn: str, entity: dict) -> dict:
        self._ids += 1
        entity_id = f"id-{self._ids}"
        stored = {
            "id": entity_id,
            "name": fqn.rpartition(".")[2],
            "fullyQualifiedName": fqn,
            "version": 0.1,
            "updatedBy": "admin",
            "href": f"http://localhost:8585/api/v1/{collection}/{entity_id}",
            **copy.deepcopy(entity),
        }
        self.entities.setdefault(collection, {})[fqn] = stored
        return stored

    def _fqn_of(self, collection: str, body: dict) -> str:
        if collection == "tables":
            return f"{body['databaseSchema']}.{body['name']}"
        if collection == "tags":
            return f"{body['classification']}.{body['name']}"
        if collection == "databaseSchemas":
            return f"{body['database']}.{body['name']}"
        if collection == "containers":
            parent = body.get("parent")
            parent_fqn = (
                next(c["fullyQualifiedName"] for c in self.entities["containers"].values() if c["id"] == parent["id"])
                if parent
                else fqn_part(body["service"])
            )
            # 1.13.6 quotes a name that contains a dot.
            return f"{parent_fqn}.{fqn_part(body['name'])}"
        if collection == "glossaryTerms":
            return f"{body.get('parent') or body['glossary']}.{body['name']}"
        return body["name"]

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        params: Mapping[str, Any] | None = None,
        ok_statuses: tuple[int, ...] = (200,),
        content_type: str = "application/json",
    ) -> Mapping[str, Any]:
        self.calls.append((method, path))
        route = path.partition("?")[0]
        if route == "/api/v1/system/config/jwks":
            return {}
        if route == "/api/v1/users/loggedInUser":
            return dict(self.user)
        if route == "/api/v1/governance/workflowDefinitions/name/GlossaryTermApprovalWorkflow":
            return {"name": "GlossaryTermApprovalWorkflow", "suspended": self.approval_workflow_suspended}
        if route == "/api/v1/governance/workflowDefinitions/name/GlossaryTermApprovalWorkflow/suspend":
            assert method == "PUT"
            self.approval_workflow_suspended = True
            return {"status": "suspended"}
        if route.startswith("/api/v1/metadata/types/name/"):
            return self.types[route.rsplit("/", 1)[1]]
        if route.startswith("/api/v1/metadata/types/"):
            entity_type = next(t for t in self.types.values() if t["id"] == route.rsplit("/", 1)[1])
            string = self.types["string"]
            entity_type["customProperties"].append(
                {**json_body, "propertyType": {**json_body["propertyType"], "name": string["name"]}}
            )
            return entity_type
        if route == "/api/v1/tables" and method == "GET" and "databaseSchema=" in path:
            schema = urllib.parse.parse_qs(path.partition("?")[2])["databaseSchema"][0]
            tables = [t for fqn, t in self.entities.get("tables", {}).items() if fqn.rpartition(".")[0] == schema]
            return {"data": tables, "paging": {}}
        collection = route.removeprefix("/api/v1/")
        if route == "/api/v1/glossaryTerms" and method == "GET":
            query = {**{k: v[0] for k, v in urllib.parse.parse_qs(path.partition("?")[2]).items()}, **(params or {})}
            glossary_id = query["glossary"]  # an id, as on 1.13.6
            name = next(g["name"] for g in self.entities["glossaries"].values() if g["id"] == glossary_id)
            terms = [t for fqn, t in self.entities.get("glossaryTerms", {}).items() if fqn.startswith(f"{name}.")]
            return {"data": terms, "paging": {}}
        if method == "GET" and "/" not in collection and "limit" in (params or {}):
            parents = [v for k, v in params.items() if k in ("database", "databaseSchema")]
            found = [
                e
                for e in self.entities.get(collection, {}).values()
                if all(e["fullyQualifiedName"].rpartition(".")[0] == parent for parent in parents)
            ]
            return {"data": found, "paging": {}}
        if method == "GET" and collection.startswith("dataProducts/name/") and collection.endswith("/assets"):
            product = self.entities["dataProducts"][urllib.parse.unquote(collection.split("/")[2])]
            held = product.get("assets", [])
            offset, limit = params["offset"], min(params["limit"], 1000)
            # 1.13.6 lists every kind of asset (test cases too) with a name and an FQN, and pages with `total`.
            items = [{**ref, "name": ref["id"], "fullyQualifiedName": ref["id"], "deleted": False} for ref in held]
            return {"data": items[offset : offset + limit], "paging": {"total": len(held)}}
        if "/name/" in collection:
            collection, _, fqn = collection.partition("/name/")
            found = self.entities.get(collection, {}).get(urllib.parse.unquote(fqn))
            return dict(found) if found else {"code": 404, "message": "not found"}
        if collection.endswith("/assets/add"):
            product = self.entities["dataProducts"][urllib.parse.unquote(collection.split("/")[1])]
            held = product.setdefault("assets", [])
            held += [ref for ref in json_body["assets"] if ref["id"] not in {asset["id"] for asset in held}]
            return {}
        if method == "POST":
            unknown = set(json_body) - _CREATE_FIELDS.get(collection, set(json_body))
            if unknown:  # the 1.13.6 create requests set additionalProperties: false
                return {"code": 400, "message": "Invalid request format"}
            fqn = self._fqn_of(collection, json_body)
            if fqn in self.entities.get(collection, {}):
                return {"code": 409, "message": "already exists"}
            domains = [self.entities["domains"][name] for name in json_body.get("domains", [])]
            refs = [{"id": d["id"], "type": "domain", "fullyQualifiedName": d["fullyQualifiedName"]} for d in domains]
            created = self.seed(collection, fqn, {**json_body, **({"domains": refs} if refs else {})})
            self._stamp(created)
            return created
        if method == "PATCH":
            entity = next(
                e
                for e in self.entities[collection.rpartition("/")[0]].values()
                if e["id"] == collection.rpartition("/")[2]
            )
            for op in json_body:
                if op["path"] in self.ignored_paths:
                    continue
                if (
                    op["path"].startswith("/relatedTerms") and "value" in op
                ):  # TermRelation: `id` is an unknown field there (HTTP 500)
                    relations = op["value"] if isinstance(op["value"], list) else [op["value"]]
                    assert all(set(r) == {"term", "relationType"} for r in relations), "bad TermRelation"
                if op["path"] == "/entityStatus":  # type/status.json, 1.13.6
                    assert op["value"] in _ENTITY_STATUSES, f"bad entityStatus {op['value']!r}"
                    if not self.approval_workflow_suspended:
                        raise OpenMetadataError("HTTP 403: managed by the workflow", status=403)
                if "/tags" in op["path"] and "value" in op:
                    labels = op["value"] if isinstance(op["value"], list) else [op["value"]]
                    assert all(set(t) == {"tagFQN", "source", "labelType", "state"} for t in labels), "bad tag label"
                    op = copy.deepcopy(op)
                    for label in op["value"] if isinstance(op["value"], list) else [op["value"]]:
                        label["appliedBy"] = self.user["name"]  # only the labels this patch writes
                *parents, leaf = op["path"].strip("/").split("/")
                node: Any = entity
                for key in parents:
                    # RFC 6902: only the last member of an `add` is created; a missing parent is an error.
                    node = node[int(key) if isinstance(node, list) else key]
                if isinstance(node, list):
                    if op["op"] == "remove":
                        node.pop(int(leaf))
                    elif leaf == "-":
                        node.append(copy.deepcopy(op["value"]))
                    else:
                        node[int(leaf)] = copy.deepcopy(op["value"])
                elif op["op"] == "remove":
                    node.pop(leaf)
                elif leaf == "-":
                    node.append(copy.deepcopy(op["value"]))
                else:
                    node[leaf] = copy.deepcopy(op["value"])
            for constraint in entity.get("tableConstraints") or []:
                # As 2.1.2 does on update: by column, each referred column moving with its own.
                referred = constraint.get("referredColumns")
                if referred and len(referred) == len(constraint["columns"]):
                    pairs = sorted(zip(constraint["columns"], referred, strict=True))
                    constraint["columns"], constraint["referredColumns"] = map(list, zip(*pairs, strict=True))
                else:
                    constraint["columns"] = sorted(constraint["columns"])
            by_id = {e["id"]: e for e in self.entities.get("glossaryTerms", {}).values()}
            for relation in entity.get("relatedTerms") or []:
                # 1.13.6 keeps a relation on both terms and returns the related term's FQN in the reference.
                other = by_id[relation["term"]["id"]]
                relation["term"].setdefault("fullyQualifiedName", other["fullyQualifiedName"])
                if entity["id"] not in {r["term"]["id"] for r in other.get("relatedTerms") or []}:
                    reverse = {
                        "term": {
                            "id": entity["id"],
                            "type": "glossaryTerm",
                            "fullyQualifiedName": entity["fullyQualifiedName"],
                        },
                        "relationType": "relatedTo",
                    }
                    other.setdefault("relatedTerms", []).append(reverse)
            return entity
        raise AssertionError(f"unhandled request {method} {path}")
