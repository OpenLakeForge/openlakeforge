"""OpenMetadata governance metadata: storage containers, domains, data products.

`MetadataDeployer` seeds one stage's entities from the governance and Bronze
source descriptors, through `MetadataReconciler`'s idempotent upserts. Callers
pass an `OpenMetadataClient` holding whatever credential they resolved; the
deployer logs in with `MetadataConfig`'s admin credentials only when the
client carries no token.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from openlakeforge_core import (
    LakehouseDescriptorError,
    gold_role_tag,
    load_lakehouse_inventory_from_descriptors,
    load_source_descriptor,
    scan_gold_roles,
)
from openlakeforge_core.governance import EntityRef

from .drift import DriftItem, detect_drift, detect_glossary_drift
from .glossary_publish import GlossaryPublisher, om_fqns
from .governance_payloads import (
    BronzeContainer,
    DomainSpec,
    ProductSpec,
    _gold_models,
    _people,
    _product_extension,
    domain_payload,
    product_payload,
    sla_payload,
    tag_fqns,
)
from .metadata_reconciler import MetadataConfig, MetadataReconciler
from .openmetadata import OpenMetadataClient, OpenMetadataError, fqn_part
from .product_graph import reconcile_consumes_from
from .progress import SILENT, Progress
from .semantic_publish import SemanticPublisher


class MetadataDeployer:
    """Seeds one stage's storage containers, domains and data products.

    `descriptor_paths` is the governance descriptor followed by every Bronze
    source descriptor it references; `domain_files()` returns them, and a
    caller that resolves them later overrides it. `rerun_hint` finishes the
    advice given when Gold schemas have no tables yet. `revision` is the Git
    revision stamped into every entity's ownership marker.
    """

    def __init__(
        self,
        config: MetadataConfig,
        client: OpenMetadataClient,
        *,
        descriptor_paths: Sequence[Path] = (),
        rerun_hint: str = "then rerun the metadata deployment.",
        revision: str = "",
        progress: Progress = SILENT,
    ):
        self.config = config
        self.client = client
        self.progress = progress
        self._descriptor_paths = list(descriptor_paths)
        self._rerun_hint = rerun_hint
        self._reconciler = MetadataReconciler(config, client, revision=revision, progress=progress)

    # --- reconciliation delegators -----------------------------------------

    def login(self) -> None:
        self._reconciler.login()

    def wait_for_openmetadata(self) -> None:
        self._reconciler.wait_for_openmetadata()

    def ensure_storage_service(self) -> None:
        self._reconciler.ensure_storage_service()

    def ensure_container(self, name, parent_fqn, full_path, description) -> None:
        self._reconciler.ensure_container(name, parent_fqn, full_path, description)

    def ensure_database_schema(self, schema_fqn: str, domain: Mapping[str, Any] | None = None) -> None:
        self._reconciler.ensure_database_schema(schema_fqn, domain)

    def ensure_table(self, schema_fqn: str, name: str, tags: Sequence[str] | None = None) -> None:
        self._reconciler.ensure_table(schema_fqn, name, tags)

    def list_schema_tables(self, schema_fqn: str) -> list[dict]:
        return self._reconciler.list_schema_tables(schema_fqn)

    # --- schema coverage ---------------------------------------------------

    def validate_deployment_inputs(self, domains: Sequence[DomainSpec]) -> None:
        """Check every schema FQN and its coverage before metadata writes."""
        for schema_fqn in (
            *self.config.catalog_silver_schema_fqns.values(),
            *self.config.catalog_gold_schema_fqns.values(),
        ):
            self._reconciler.require_stage_scoped(schema_fqn, "database schema")
        for domain in domains:
            if domain.name not in self.config.catalog_silver_schema_fqns:
                raise OpenMetadataError(
                    f"Domain {domain.name!r} Silver schema is not covered by the provider contract schema FQNs."
                )
            for product in domain.products:
                if product.id not in self.config.catalog_gold_schema_fqns:
                    raise OpenMetadataError(
                        f"Data product {product.id!r} Gold schema is not covered by the provider contract schema FQNs."
                    )

    def storage_bucket_specs(self):
        specs = [
            (self.config.storage_bronze_bucket, "Bronze landing bucket for raw immutable source files."),
            (
                self.config.storage_silver_bucket,
                "Silver bucket for Floe-validated Iceberg tables and validation reports.",
            ),
            (self.config.storage_gold_bucket, "Gold bucket for dbt-owned business marts."),
        ]
        seen = set()
        for name, description in specs:
            if not name or name in seen:
                continue
            seen.add(name)
            yield {"name": name, "path": f"s3://{name}", "description": description}

    def bronze_container_specs(self, domains: Sequence[DomainSpec]):
        """The Bronze container hierarchy: one container per source prefix, then one per resource under it."""
        bucket = self.config.storage_bronze_bucket
        root_fqn = f"{fqn_part(self.config.storage_service)}.{fqn_part(bucket)}"
        seen = set()

        for domain in domains:
            for container in domain.bronze:
                source_path = f"s3://{bucket}/{container.source}"
                if source_path not in seen:
                    seen.add(source_path)
                    yield {
                        "name": container.source,
                        "parent_fqn": root_fqn,
                        "path": source_path,
                        "description": f"Bronze source prefix for {source_path}.",
                    }
                resource_path = f"{source_path}/{container.resource}"
                if resource_path not in seen:
                    seen.add(resource_path)
                    yield {
                        "name": container.resource,
                        "parent_fqn": f"{root_fqn}.{fqn_part(container.source)}",
                        "path": resource_path,
                        "description": container.description,
                    }

    # --- source discovery -------------------------------------------------

    def domain_files(self) -> list[Path]:
        return self._descriptor_paths

    def _domain_specs(self) -> list[DomainSpec]:
        """The domains and products of the governance descriptor, with what they cover.

        `load_lakehouse_inventory_from_descriptors` runs first for its
        cross-descriptor validation: a Silver table naming a source or resource
        no Source descriptor declares fails here, before any write, instead of
        publishing a phantom Bronze container. The specs are built on the
        inventory's objects; only the source documents are read again, for the
        resource `description` text the inventory does not keep.
        """
        descriptor_paths = self.domain_files()
        if not descriptor_paths:
            raise OpenMetadataError("No OpenMetadata lakehouse descriptor to deploy.")
        lakehouse_path = descriptor_paths[0]
        source_paths = descriptor_paths[1:]
        try:
            inventory = load_lakehouse_inventory_from_descriptors(lakehouse_path, source_paths)
            entities = {domain.name: inventory.floe_entities(domain) for domain in inventory.domains}
        except LakehouseDescriptorError as exc:
            raise OpenMetadataError(str(exc)) from exc
        resource_descriptions: dict[tuple[str, str], str] = {}
        for source_path in source_paths:
            source_document = load_source_descriptor(source_path)
            for resource in source_document["resources"]:
                resource_descriptions[(source_document["name"], resource["name"])] = resource.get("description", "")
        root = inventory.lakehouse_root
        producers = inventory.product_dependencies.producers_by_consumer
        roles, role_problems = scan_gold_roles(root / "gold", [p.id for p in inventory.products])
        domains: list[DomainSpec] = []
        for domain in inventory.domains:
            domain_entities = entities[domain.name]
            bronze = {
                (entity.source, entity.resource): BronzeContainer(
                    entity.source, entity.resource, resource_descriptions.get((entity.source, entity.resource), "")
                )
                for entity in domain_entities
            }
            products = tuple(
                ProductSpec(
                    **vars(product),
                    gold_tables=tuple(_gold_models(root, product.id)),
                    consumes_from=producers.get(product.id, ()),
                    gold_roles=roles.get(product.id, {}),
                    role_problems=tuple(p for p in role_problems if p.startswith(f"{product.id}.")),
                )
                for product in domain.products
            )
            domains.append(
                DomainSpec(
                    **{**vars(domain), "products": products},
                    silver_tables=tuple(entity.name for entity in domain_entities),
                    bronze=tuple(bronze.values()),
                )
            )
        return domains

    def _semantic_publisher(self, domains: Sequence[DomainSpec]) -> SemanticPublisher:
        """The publisher for the Ossie models under `semantic/`; a model that breaks a rule stops the deploy."""
        lakehouse_path, *source_paths = self.domain_files()
        try:
            inventory = load_lakehouse_inventory_from_descriptors(lakehouse_path, source_paths)
            semantic = inventory.semantic_inventory
        except LakehouseDescriptorError as exc:
            raise OpenMetadataError(str(exc)) from exc
        errors = [d for d in semantic.diagnostics if d.severity == "error"]
        if errors:
            raise OpenMetadataError("Semantic models are invalid:\n" + "\n".join(f"  {d}" for d in errors))
        for diagnostic in semantic.diagnostics:
            self.progress.warn(str(diagnostic))
        domain_of = {product.id: domain.name for domain in domains for product in domain.products}
        # The FQN OpenMetadata gives a term (parent terms included), not the `<glossary>.<Term>` Git references.
        term_fqns = om_fqns(inventory.glossaries)
        return SemanticPublisher(
            self._reconciler,
            self.config,
            semantic.models,
            # Every product's tagged columns: a model may read a public table of a product it depends on.
            {
                column: tuple(term_fqns[term.fqn] for term in terms)
                for product in inventory.products
                for column, terms in inventory.column_terms(product.id).items()
            },
            domain_of,
            {product.id: product.gold_namespace for product in inventory.products},
            progress=self.progress,
        )

    def _resolve_people(self, domains: Sequence[DomainSpec]) -> dict[EntityRef, dict]:
        resolved: dict[EntityRef, dict] = {}
        for domain in domains:
            entities = [(f"domains[{domain.name}]", domain.owner, domain.experts, ())] + [
                (f"domains[{domain.name}].products[{p.id}]", p.owner, p.experts, p.reviewers) for p in domain.products
            ]
            for where, owner, experts, reviewers in entities:
                for field, refs in (
                    ("owner", [owner] if owner else []),
                    ("experts", experts),
                    ("reviewers", reviewers),
                ):
                    for ref in refs:
                        path = f"governance.yml {where}.{field}"
                        # OpenMetadata types `experts` as users, so a team would fail the PATCH after earlier writes.
                        if field == "experts" and ref.type != "user":
                            raise OpenMetadataError(
                                f"{path}: {ref.type} {ref.ref!r} is not allowed; OpenMetadata experts must be "
                                "users. Reference a user, or list the team under owner or reviewers."
                            )
                        resolved[ref] = self._reconciler.resolve_reference(ref, where=path, owner=field == "owner")
        return resolved

    def drift(self) -> list[DriftItem]:
        """What differs between Git and OpenMetadata for this stage; reads only (see `drift.detect_drift`)."""
        self.login()
        domains = self._domain_specs()
        self.validate_deployment_inputs(domains)
        containers = [{**c, "parent_fqn": None} for c in self.storage_bucket_specs()] + list(
            self.bronze_container_specs(domains)
        )
        items = detect_drift(self._reconciler, self.config, domains, containers)
        glossary = GlossaryPublisher.from_descriptors(self._reconciler, self.domain_files())
        items += detect_glossary_drift(self._reconciler, glossary.inventory, self.config)
        items += self._semantic_publisher(domains).drift()
        return sorted(items, key=lambda item: (item.stage, item.entity, item.fqn, item.kind))

    def deploy(self) -> None:
        self.wait_for_openmetadata()
        self.login()

        domains = self._domain_specs()
        self.validate_deployment_inputs(domains)
        for product in (p for domain in domains for p in domain.products):
            for problem in product.role_problems:
                self.progress.warn(f"Gold model without a role, deployed untagged: {problem}")
        # Resolved before the first write: an owner that does not exist must fail the deploy with nothing changed.
        people = self._resolve_people(domains)
        glossary = GlossaryPublisher.from_descriptors(self._reconciler, self.domain_files())
        glossary.resolve_owners()
        # Likewise the semantic models: an invalid or colliding one must fail the deploy with nothing changed.
        semantic = self._semantic_publisher(domains)
        semantic.validate()

        # Every write below reads first and changes only what differs, so a
        # second deploy of the same revision writes nothing. Nothing is deleted.
        self._reconciler.ensure_marker_properties()
        self._reconciler.ensure_product_properties()
        self._reconciler.ensure_tags(
            {
                fqn
                for domain in domains
                for fqn in (
                    *tag_fqns(None, domain.classification),
                    *(f for product in domain.products for f in tag_fqns(product.tier, product.classification)),
                    *(gold_role_tag(r) for product in domain.products for r in product.gold_roles.values()),
                )
            }
        )

        # Phase A+B: Object Store service and medallion bucket containers.
        self.ensure_storage_service()
        for container in self.storage_bucket_specs():
            self.ensure_container(container["name"], None, container["path"], container["description"])
        for container in self.bronze_container_specs(domains):
            self.ensure_container(
                container["name"],
                container["parent_fqn"],
                container["path"],
                container["description"],
            )

        # Glossaries and terms exist before anything is tagged with them.
        glossary.publish()

        # Phase C: Reconcile domains and data products from governance YAML. A
        # domain is set on the databaseSchema entity rather than on each table:
        # OpenMetadata resolves a table's domain from its schema when the table
        # has none of its own (TableRepository.setInheritedFields, 1.13.6), so
        # tables the Trino ingestion finds later need no per-table write.
        missing_assets = []
        expected_tags: list[tuple[str, str, Sequence[str]]] = []
        for domain in domains:
            domain_body = domain_payload(domain)
            domain_entity = self._reconciler.reconcile(
                "domains",
                domain_body["name"],
                domain_body,
                {
                    **{key: domain_body[key] for key in ("displayName", "description")},
                    **({"domainType": domain.domain_type} if domain.domain_type else {}),
                    **_people(people, domain.owner, domain.experts),
                },
                fields="owners,experts,tags,extension",
                tags=tag_fqns(None, domain.classification),
            )
            expected_tags.append(("domains", domain.name, tag_fqns(None, domain.classification)))
            self.progress.info(f"Reconciled OpenMetadata domain: {domain_body['name']}")
            glossary.tag_entity("domains", domain.name, glossary.domain_terms(domain.name))
            silver_fqn = self.config.catalog_silver_schema_fqns[domain.name]
            self.ensure_database_schema(silver_fqn, domain_entity)
            # Every table a pipeline writes is registered before it runs, so
            # its lineage resolves (ensure_table); the domain comes from the
            # schema.
            for table in domain.silver_tables:
                self.ensure_table(silver_fqn, table)

            for product in domain.products:
                product_body = product_payload(product)
                product_tags = tag_fqns(product.tier, product.classification)
                # A product's domain is set when it is created and not moved
                # afterwards: reassigning it is a human decision the drift
                # report surfaces, not a write a deploy makes.
                self._reconciler.reconcile(
                    "dataProducts",
                    product_body["name"],
                    product_body,
                    {
                        **{key: product_body[key] for key in ("displayName", "description")},
                        **({"dataProductType": product.type} if product.type else {}),
                        **_people(people, product.owner, product.experts, product.reviewers),
                        **sla_payload(product.sla),
                    },
                    fields="owners,experts,reviewers,tags,extension",
                    extension=_product_extension(product),
                    tags=product_tags,
                )
                self.progress.info(f"Reconciled OpenMetadata data product: {product_body['name']}")
                expected_tags.append(("dataProducts", product.id, product_tags))
                schema_fqn = self.config.catalog_gold_schema_fqns[product.id]
                self.ensure_database_schema(schema_fqn, domain_entity)
                for table in product.gold_tables:
                    role = product.gold_roles.get(table)
                    table_tags = (*product_tags, *([gold_role_tag(role)] if role else []))
                    self.ensure_table(schema_fqn, table, table_tags)
                    expected_tags.append(("tables", f"{schema_fqn}.{table}", table_tags))
                glossary.tag_entity("dataProducts", product.id, glossary.product_terms(product.id))
                glossary.tag_columns(product.id, schema_fqn)

                # A schema is a valid data-product asset, but a table does not
                # inherit `dataProducts` from its schema (no inheritDataProducts
                # call in TableRepository, 1.13.6), so attach the tables found
                # under the Gold schema. Silver inputs reach the product through
                # lineage, not membership.
                refs = self.list_schema_tables(schema_fqn)
                if not refs:
                    missing_assets.append(schema_fqn)
                    continue
                added = self._reconciler.attach_assets(product_body["name"], refs)
                self.progress.info(
                    f"OpenMetadata data product {product_body['name']} holds {len(refs)} asset(s); attached {added}"
                )

        # After every product exists: an edge needs the producer's id, and a producer may sit in a later domain.
        for domain in domains:
            for product in domain.products:
                if product.consumes_from:
                    added = reconcile_consumes_from(self._reconciler, product.id, product.consumes_from)
                    self.progress.info(
                        f"OpenMetadata data product {product.id} consumes from {', '.join(product.consumes_from)}; "
                        f"added {added}"
                    )

        glossary.log_report()
        # Metrics, their lineage and the key constraints need the products and Gold tables reconciled above.
        semantic.publish()
        glossary.publish_statuses()
        self._reconciler.verify_tags(expected_tags)

        if missing_assets:
            message = "\n".join(f"  - {fqn}" for fqn in sorted(set(missing_assets)))
            guidance = (
                "OpenMetadata Gold schemas have no tables yet:\n"
                f"{message}\n"
                "Run the product ETL jobs in Dagster, wait for the catalog metadata ingestion to crawl the catalog, "
                f"{self._rerun_hint}"
            )
            if self.config.allow_missing_assets:
                self.progress.warn(guidance)
            else:
                raise OpenMetadataError(guidance)
