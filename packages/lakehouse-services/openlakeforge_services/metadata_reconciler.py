"""`MetadataReconciler`: idempotent OpenMetadata upserts for one deployment, described by `MetadataConfig`."""

from __future__ import annotations

import time
import urllib.parse
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from openlakeforge_core.governance import EntityRef

from .governance_payloads import (
    OLF_CLASSIFICATIONS,
    PRODUCT_PROPERTIES,
    _is_sla_path,
    olf_tag_differences,
)
from .openmetadata import OpenMetadataClient, OpenMetadataError, OpenMetadataTransientError, fqn_part
from .ownership import (
    MARKED_ENTITY_TYPES,
    MARKER_DESCRIPTION,
    MARKER_PROPERTY,
    marker_value,
    patch_operations,
    tag_operations,
)
from .progress import SILENT, Progress


@dataclass
class MetadataConfig:
    """Where one stage's metadata goes: the catalog root and the storage it describes."""

    base_url: str
    admin_email: str
    admin_password: str
    allow_missing_assets: bool
    catalog_service: str
    catalog_database: str
    catalog_database_fqn: str
    catalog_silver_schema_fqns: dict
    catalog_gold_schema_fqns: dict
    storage_service: str
    storage_display_name: str
    storage_endpoint: str
    storage_region: str
    storage_bronze_bucket: str
    storage_silver_bucket: str
    storage_gold_bucket: str


class MetadataReconciler:
    """Idempotent create/update primitives for one OpenMetadata deployment."""

    def __init__(
        self, config: MetadataConfig, client: OpenMetadataClient, *, revision: str = "", progress: Progress = SILENT
    ):
        self.config = config
        self.client = client
        self.progress = progress
        self._marker = {MARKER_PROPERTY: marker_value(revision)}
        self._ensured_schema_fqns: set[str] = set()
        self._string_type_id = ""

    def login(self) -> None:
        if self.client.token:  # the automation bot's, set by the caller (SSO: basic login is off)
            return
        self.client.login(self.config.admin_email, self.config.admin_password)

    def wait_for_openmetadata(self) -> None:
        last_error = None
        for _ in range(120):
            try:
                self.client.request("GET", "/api/v1/system/config/jwks")
                return
            except OpenMetadataError as exc:
                last_error = exc
                time.sleep(2)
        raise OpenMetadataError(f"OpenMetadata did not become reachable: {last_error}")

    def require_stage_scoped(self, fqn: str, entity: str) -> None:
        """Reject an entity FQN that lies outside this stage's database root.

        One OpenMetadata deployment represents every governed stage, and the
        only thing separating their catalog entities is the
        `<service>.lakehouse_<stage>` database root. The schemas and
        tables a deploy seeds arrive on their own environment channel
        (OPENLAKEFORGE_CATALOG_{SILVER,GOLD}_SCHEMA_FQNS_JSON), which
        `build_contract_env` leaves alone once it is set; one left behind by
        an earlier stage would otherwise seed that stage's catalog while this
        deploy reports the stage it was asked for. Check them against the
        root the config derives from the selected catalog database,
        so reconciling one stage never writes over another stage's entities.
        """
        root = self.config.catalog_database_fqn
        if fqn == root or fqn.startswith(f"{root}."):
            return
        raise OpenMetadataError(
            f"Refusing to reconcile {entity} {fqn!r}: it belongs to another stage. This deploy is scoped to the "
            f"database root {root!r}; check that OPENMETADATA_CATALOG_DATABASE and "
            "OPENLAKEFORGE_CATALOG_{SILVER,GOLD}_SCHEMA_FQNS_JSON come from the same stage's contract "
            "environment."
        )

    def list_schema_tables(self, schema_fqn: str) -> list[dict]:
        """Asset references for the tables a schema holds so far."""
        self.require_stage_scoped(schema_fqn, "database schema")
        query = f"databaseSchema={urllib.parse.quote(schema_fqn, safe='')}&limit=1000"
        refs: list[dict] = []
        after = None
        while True:
            suffix = f"&after={urllib.parse.quote(after, safe='')}" if after else ""
            page = self.client.request("GET", f"/api/v1/tables?{query}{suffix}")
            refs += [{"id": table["id"], "type": "table"} for table in page.get("data", [])]
            after = (page.get("paging") or {}).get("after")
            if not after:
                return refs

    def lookup(self, collection: str, fqn: str, fields: str = "extension") -> Mapping[str, Any] | None:
        """The entity at `fqn`, or None when OpenMetadata does not hold it. A read: never writes."""
        path = f"/api/v1/{collection}/name/{urllib.parse.quote(fqn, safe='')}"
        entity = self.client.request("GET", path, params={"fields": fields}, ok_statuses=(200, 404))
        return entity if entity.get("id") else None

    def _ensure_property(self, entity_type: str, name: str, description: str) -> None:
        definition = self.client.request(
            "GET", f"/api/v1/metadata/types/name/{entity_type}", params={"fields": "customProperties"}
        )
        if any(prop.get("name") == name for prop in definition.get("customProperties") or []):
            return
        if not self._string_type_id:
            self._string_type_id = self.client.request("GET", "/api/v1/metadata/types/name/string")["id"]
        self.client.request(
            "PUT",
            f"/api/v1/metadata/types/{definition['id']}",
            json_body={
                "name": name,
                "description": description,
                "propertyType": {"id": self._string_type_id, "type": "type"},
            },
            ok_statuses=(200, 201),
        )
        self.progress.info(f"Defined the {name} custom property on {entity_type}")

    def verify_tags(self, expected: Sequence[tuple[str, str, Sequence[str]]]) -> None:
        """Read each `(collection, fqn, tags)` back and fail naming every tag OpenMetadata does not hold.

        `reconcile` checks a write it made; this runs after the whole deploy, so a tag that a later write (glossary
        tags, asset attach) or the server dropped fails the deploy rather than showing up as drift next run.
        """
        problems = []
        for collection, fqn, wanted in expected:
            if not wanted:
                continue
            entity = self.lookup(collection, fqn, "tags")
            if entity is None:
                problems.append(f"{collection} {fqn!r}: not found")
                continue
            missing, _ = olf_tag_differences(entity, wanted)
            if missing:
                problems.append(f"{collection} {fqn!r}: missing {', '.join(missing)}")
        if problems:
            raise OpenMetadataError(
                "OpenMetadata does not hold the classification tags this deploy wrote:\n"
                + "\n".join(f"  - {problem}" for problem in problems)
            )

    def ensure_marker_properties(self) -> None:
        """Define the `olfManaged` custom property on each entity type OLF stamps; writes only what is missing."""
        for entity_type in MARKED_ENTITY_TYPES:
            self._ensure_property(entity_type, MARKER_PROPERTY, MARKER_DESCRIPTION)

    def ensure_product_properties(self) -> None:
        """Define the lifecycle and terms-of-use custom properties on data products."""
        for name, description in PRODUCT_PROPERTIES:
            self._ensure_property("dataProduct", name, description)

    def ensure_tags(self, tag_fqns: Collection[str]) -> None:
        """Check the tags a deploy will write exist. `Tier` ships with OpenMetadata; the classifications in
        `OLF_CLASSIFICATIONS` are OLF's own and are provisioned here, so any other missing tag is an error."""
        for fqn in sorted(tag_fqns):
            if self.lookup("tags", fqn, "") is not None:
                continue
            classification, _, name = fqn.partition(".")
            if classification not in OLF_CLASSIFICATIONS:
                raise OpenMetadataError(
                    f"OpenMetadata has no tag {fqn!r}. The Tier classification ships with OpenMetadata "
                    "(Tier1 to Tier5); check that it was not deleted."
                )
            if self.lookup("classifications", classification, "") is None:
                self.client.request(
                    "POST",
                    "/api/v1/classifications",
                    json_body={
                        "name": classification,
                        "description": OLF_CLASSIFICATIONS[classification],
                        "mutuallyExclusive": True,
                    },
                    ok_statuses=(200, 201, 409),
                )
            self.client.request(
                "POST",
                "/api/v1/tags",
                json_body={
                    "name": name,
                    "description": f"{name}: {OLF_CLASSIFICATIONS[classification]}",
                    "classification": classification,
                },
                ok_statuses=(200, 201, 409),
            )
            self.progress.info(f"Provisioned OpenMetadata tag {fqn}")

    def resolve_reference(self, ref: EntityRef, *, where: str, owner: bool = False) -> dict[str, str]:
        """The OpenMetadata user or team a descriptor reference names. Never creates one."""
        kind, name = ref.type, ref.ref
        entity = self.lookup("teams" if kind == "team" else "users", name, "")
        if entity is None:
            raise OpenMetadataError(
                f"{where}: {kind} {name!r} does not exist in OpenMetadata, and OpenLakeForge never creates users or "
                "teams. Create it in OpenMetadata (Settings, Teams & Users) or correct the reference in governance.yml."
            )
        if owner and kind == "team" and entity.get("teamType") != "Group":
            raise OpenMetadataError(
                f"{where}: team {name!r} has teamType {entity.get('teamType')!r}, and OpenMetadata only lets a team "
                "of type Group own entities (the Organization team is refused). Reference a Group team."
            )
        return {"id": entity["id"], "type": kind}

    def reconcile(
        self,
        collection: str,
        fqn: str,
        create: Mapping[str, Any],
        owned: Mapping[str, Any],
        *,
        fields: str = "extension",
        extension: Mapping[str, Any] | None = None,
        tags: Sequence[str] = (),
    ) -> Mapping[str, Any]:
        """Create the entity with its marker, then PATCH what differs; nothing when equal.

        `create` is the full creation body; `owned` is what OLF keeps in step afterwards, in the shape a read
        returns, `extension` the custom properties beside the marker, and `tags` the tag FQNs the entity must
        hold (tags of other classifications stay). A 409 on create means the crawler or a concurrent deploy got
        there first, so it is patched. After a write the entity is read back: OpenMetadata answers 200 to a
        field it ignores (`lifecycleStage`), so a 200 alone is not taken as success.
        """
        current = self.lookup(collection, fqn, fields)
        existed = current is not None
        if current is None:
            self.client.request(
                "POST",
                f"/api/v1/{collection}",
                json_body={**create, "extension": self._marker},
                ok_statuses=(200, 201, 409),
            )
            current = self.lookup(collection, fqn, fields)
            if current is None:
                raise OpenMetadataError(f"OpenMetadata refused to create {collection} {fqn!r} and does not hold it.")
        desired = {**owned, "extension": {**self._marker, **(extension or {})}}
        operations = patch_operations(current, desired) + tag_operations(current, tags)
        if not operations:
            return current
        sla_only = all(_is_sla_path(op["path"]) for op in operations)
        self.client.request(
            "PATCH",
            f"/api/v1/{collection}/{current['id']}",
            json_body=operations,
            content_type="application/json-patch+json",
        )
        stored = self.lookup(collection, fqn, fields) or {}
        ignored = sorted({op["path"] for op in patch_operations(stored, desired) + tag_operations(stored, tags)})
        if existed and sla_only and ignored and all(_is_sla_path(path) for path in ignored):
            # 1.13.6's data product updater records no change for `sla`, so a patch that changes only it can be
            # dropped. Only an entity that already existed, whose differences before the write were all under `/sla`
            # (the policy extension, which moves with every declared edit, already matched), is a hand edit of the
            # native field that a person repairs: it must not block the deploy. A just-created entity, or a write that
            # also changed something else and still lost `sla`, is a failed write and falls through to the error.
            self.progress.warn(
                f"{collection} {fqn!r}: OpenMetadata 1.13.6 does not record an sla-only change, so the native "
                "sla still differs from governance.yml; see `olf infra openmetadata drift`."
            )
            return current
        if ignored:
            raise OpenMetadataError(
                f"OpenMetadata accepted the update of {collection} {fqn!r} but reads back without {ignored}; "
                "the server ignored it."
            )
        return current

    def ensure_storage_service(self) -> None:
        aws_config = {"awsRegion": self.config.storage_region}
        if self.config.storage_endpoint:
            aws_config["endPointURL"] = self.config.storage_endpoint
        name = self.config.storage_service
        current = self.lookup("services/storageServices", name, "")
        if current is None:
            payload = {
                "name": name,
                "displayName": self.config.storage_display_name,
                "serviceType": "S3",
                "connection": {"config": {"type": "S3", "awsConfig": aws_config}},
            }
            self.client.request(
                "POST", "/api/v1/services/storageServices", json_body=payload, ok_statuses=(200, 201, 409)
            )
            self.progress.info(f"Created OpenMetadata storage service: {name}")
            return
        operations = patch_operations(
            {"displayName": current.get("displayName")}, {"displayName": self.config.storage_display_name}
        )
        operations += self._storage_connection_operations(current, aws_config)
        if operations:
            self.client.request(
                "PATCH",
                f"/api/v1/services/storageServices/{current['id']}",
                json_body=operations,
                content_type="application/json-patch+json",
            )

    @staticmethod
    def _storage_connection_operations(current: Mapping[str, Any], aws_config: Mapping[str, str]) -> list[dict]:
        """JSON Patch for the S3 connection: leaf by leaf where the structure exists, so unrelated connection
        fields survive, and the missing parent object added whole where it does not (a service can have no
        connection, and JSON Patch cannot add below an absent object)."""
        connection = current.get("connection") or {}
        config = connection.get("config") or {}
        have = config.get("awsConfig") or {}
        if not connection:
            return [{"op": "add", "path": "/connection", "value": {"config": {"type": "S3", "awsConfig": aws_config}}}]
        if not config:
            return [{"op": "add", "path": "/connection/config", "value": {"type": "S3", "awsConfig": aws_config}}]
        if not have:
            return [{"op": "add", "path": "/connection/config/awsConfig", "value": dict(aws_config)}]
        operations: list[dict] = [
            {
                "op": "add" if key not in have else "replace",
                "path": f"/connection/config/awsConfig/{key}",
                "value": value,
            }
            for key, value in aws_config.items()
            if have.get(key) != value
        ]
        # An empty endpoint means native AWS S3, so a leftover custom endpoint is removed, as the old PUT did.
        if "endPointURL" in have and "endPointURL" not in aws_config:
            operations.append({"op": "remove", "path": "/connection/config/awsConfig/endPointURL"})
        return operations

    def ensure_container(self, name, parent_fqn, full_path, description) -> None:
        fqn = f"{parent_fqn or fqn_part(self.config.storage_service)}.{fqn_part(name)}"
        payload: dict = {
            "name": name,
            "service": self.config.storage_service,
            "fullPath": full_path,
            "description": description,
        }
        if parent_fqn and self.lookup("containers", fqn) is None:
            parent = self.client.request("GET", f"/api/v1/containers/name/{urllib.parse.quote(parent_fqn, safe='')}")
            if not parent.get("id"):
                raise OpenMetadataError(
                    f"OpenMetadata container lookup for '{parent_fqn}' did not return an id: {parent}"
                )
            payload["parent"] = {"id": parent["id"], "type": "container"}
        self.reconcile("containers", fqn, payload, {"description": description})

    def ensure_database_schema(self, schema_fqn: str, domain: Mapping[str, Any] | None = None) -> None:
        """Create the databaseSchema and set its domain ahead of the Trino ingestion.

        The schema is where ownership lives: tables the ingestion discovers
        under it inherit the domain. The ingestion adopts this entity by FQN.
        `domain` is the reconciled domain entity.
        """
        database_fqn, _, name = schema_fqn.rpartition(".")
        if not database_fqn or not name:
            raise OpenMetadataError(f"Malformed schema FQN {schema_fqn!r}: expected '<service>.<database>.<schema>'")
        self.require_stage_scoped(schema_fqn, "database schema")
        if schema_fqn in self._ensured_schema_fqns:
            return
        payload: dict = {"name": name, "database": database_fqn}
        owned: dict = {}
        if domain:
            payload["domains"] = [domain["fullyQualifiedName"]]
            owned["domains"] = [{"id": domain["id"], "type": "domain"}]
        self.reconcile("databaseSchemas", schema_fqn, payload, owned, fields="domains,extension")
        self._ensured_schema_fqns.add(schema_fqn)

    def ensure_table(self, schema_fqn: str, name: str, tags: Sequence[str] = ()) -> None:
        """Register a table the stage's pipelines write, before their lineage arrives.

        OpenMetadata 2.1 creates the tables an OpenLineage edge names, but not
        a table on no edge (a model that reads no table), and the tags and
        asset links this deploy writes need the table before its pipeline runs
        (a live run without registration lost both, ADR 0007 History). The
        crawl adopts the entity by FQN and fills in its columns. POST, not
        PUT: an upsert with no columns would delete the ones the ingestion
        found, so an existing table (409) is left alone, and is only read first
        so a deploy that changes nothing writes nothing. The marker and the
        product's `tags` are the only fields patched onto a table this deploy
        did not create. The schema is scoped to the current stage, so the tags
        never reach another stage's tables.
        """
        self.require_stage_scoped(schema_fqn, "table")
        self.reconcile(
            "tables",
            f"{schema_fqn}.{name}",
            {"name": name, "databaseSchema": schema_fqn, "columns": []},
            {},
            fields="extension,tags" if tags else "extension",
            tags=tags,
        )

    def held_asset_ids(self, product_name: str) -> set[str] | None:
        """The ids of the assets a data product holds, or None when OpenMetadata does not answer with a list
        (an error answer included).

        `GET /dataProducts/name/{name}?fields=assets` returns no assets on 1.13.6 (a live run re-sent every
        attach), so the by-name assets listing (`getDataProductAssetsByName`, a ResultList paged by limit and
        offset, at most 1000 a page) is read instead.
        """
        held: set[str] = set()
        offset = 0
        while True:
            try:
                page = self.client.request(
                    "GET",
                    f"/api/v1/dataProducts/name/{urllib.parse.quote(product_name, safe='')}/assets",
                    params={"limit": 1000, "offset": offset},
                    ok_statuses=(200, 404),
                )
            # The attach below is the call that must succeed; it raises on its own. A 5xx or timeout is the
            # transient type, which is not an OpenMetadataError.
            except (OpenMetadataError, OpenMetadataTransientError):
                return None
            if "data" not in page:
                return None
            held |= {asset["id"] for asset in page["data"]}
            offset += len(page["data"])
            if not page["data"] or offset >= (page.get("paging") or {}).get("total", offset):
                return held

    def attach_assets(self, product_name: str, refs: list[dict]) -> int:
        """Add the tables the product does not hold yet; returns how many were added.

        When the held assets cannot be read, every table is sent: the attach is an idempotent upsert, so this
        costs one write and never loses an asset.
        """
        held = self.held_asset_ids(product_name)
        if held is None:
            self.progress.warn(f"Could not read the assets of data product {product_name}; attaching every table.")
            held = set()
        missing = [ref for ref in refs if ref["id"] not in held]
        if missing:
            self.client.request(
                "PUT",
                f"/api/v1/dataProducts/{urllib.parse.quote(product_name, safe='')}/assets/add",
                json_body={"assets": missing, "dryRun": False},
                ok_statuses=(200, 201),
            )
        return len(missing)
