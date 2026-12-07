"""The Full e2e's check that OpenMetadata shows the owners, experts and reviewers `governance.yml` declares."""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from openlakeforge_core.governance import EntityRef
from openlakeforge_services.openmetadata import OpenMetadataClient, OpenMetadataError

from olf.common import log
from olf.infra.e2e._assertions import _admin_login, _openmetadata_e2e_login, _project, openmetadata_client
from olf.infra.e2e._shell import ENVIRONMENTS, E2EConfig, E2EError


def _names(refs: Iterable[Mapping[str, Any]] | None) -> set[tuple[str, str]]:
    return {(str(ref["type"]), str(ref["name"])) for ref in refs or []}


def _declared(*refs: EntityRef | None) -> set[tuple[str, str]]:
    return {(ref.type, ref.ref) for ref in refs if ref}


def _read(client: OpenMetadataClient, collection: str, name: str, fields: str) -> Mapping[str, Any]:
    entity = client.request(
        "GET",
        f"/api/v1/{collection}/name/{urllib.parse.quote(name, safe='')}",
        params={"fields": fields},
        ok_statuses=(200, 404),
    )
    if not entity.get("id"):
        raise E2EError(f"OpenMetadata holds no {collection} {name!r}")
    return entity


def owner_problems(
    client: OpenMetadataClient,
    *,
    domains: Sequence[tuple[str, set[tuple[str, str]], set[tuple[str, str]]]],
    products: Sequence[tuple[str, set[tuple[str, str]], set[tuple[str, str]], set[tuple[str, str]]]],
) -> tuple[list[str], list[str]]:
    """What differs from the declared people, and one line per entity naming who OpenMetadata shows.

    Only a declared field is compared; the deploy writes none for an undeclared one.
    """
    problems: list[str] = []
    found: list[str] = []

    def compare(label: str, entity: Mapping[str, Any], expected: Mapping[str, set[tuple[str, str]]]) -> None:
        shown = []
        for field, want in expected.items():
            have = _names(entity.get(field))
            shown.append(f"{field}={sorted(n for _, n in have)}")
            # Undeclared: the deploy leaves a person's assignment alone, so any value is right.
            if want and have != want:
                problems.append(f"{label}: {field} are {sorted(have)}, declared {sorted(want)}")
        found.append(f"{label}: " + " ".join(shown))

    for name, owners, experts in domains:
        entity = _read(client, "domains", name, "owners,experts")
        compare(f"domain {name}", entity, {"owners": owners, "experts": experts})
    for name, owners, experts, reviewers in products:
        entity = _read(client, "dataProducts", name, "owners,experts,reviewers")
        compare(f"data product {name}", entity, {"owners": owners, "experts": experts, "reviewers": reviewers})
    return problems, found


def declares_people(
    domains: Sequence[tuple[str, set[tuple[str, str]], set[tuple[str, str]]]],
    products: Sequence[tuple[str, set[tuple[str, str]], set[tuple[str, str]], set[tuple[str, str]]]],
) -> bool:
    """Whether any domain or product declares an owner, an expert or a reviewer; each is valid on its own."""
    return any(people for entry in [*domains, *products] for people in entry[1:])


def check_openmetadata_owners(cfg: E2EConfig) -> None:
    """Domains and data products show their declared owners, experts and reviewers, and the demo seeding repeats
    with no write."""
    inventory = cfg.inventory
    domains = [(d.name, _declared(d.owner), _declared(*d.experts)) for d in inventory.domains]
    products = [(p.id, _declared(p.owner), _declared(*p.experts), _declared(*p.reviewers)) for p in inventory.products]
    if not declares_people(domains, products):
        log.info("No domain or data product declares an owner, expert or reviewer; nothing to check.")
        return
    log.step("Checking owners, experts and reviewers in OpenMetadata...")
    with openmetadata_client(cfg) as (client, token):
        try:
            _openmetadata_e2e_login(client, _admin_login(cfg, token).get("admin_password", ""))
            problems, found = owner_problems(client, domains=domains, products=products)
            if ENVIRONMENTS[cfg.env].local_stack:
                from olf.infra.openmetadata._demo_seed import DEMO_FILE, load_demo_seed, seed_demo_teams

                path = _project(cfg).code_root / DEMO_FILE
                if path.is_file() and (writes := seed_demo_teams(client, load_demo_seed(path))):
                    problems.append(f"seeding the demo owners again made {writes} write(s)")
        except OpenMetadataError as exc:
            raise E2EError(str(exc)) from exc
    for line in found:
        log.info(line)
    if problems:
        raise E2EError("OpenMetadata owners differ from governance.yml:\n" + "\n".join(problems))
    log.info(f"{len(domains)} domain(s) and {len(products)} data product(s) show the declared owners.")
