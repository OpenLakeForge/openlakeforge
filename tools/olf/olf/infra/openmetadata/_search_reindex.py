"""Reindex OpenMetadata search when OpenSearch has come back empty.

OpenSearch runs without a volume, so a pod restart, an upgrade or a restore empties the index
while the entities survive in the OpenMetadata database. The hourly crawl writes the database
entities back by itself, so they prove nothing about a full index; data products only return with
a reindex. The bootstrap therefore asks REST whether data products exist and, when search holds
none of them, runs the SearchIndexingApplication. With no data product yet (a first deploy) it
probes search for a database it knows exists instead.

The endpoints, the trigger keys and the run statuses match OpenMetadata 1.13.6's source
(`AppResource` `/trigger/{name}` and `/name/{name}/runs/latest`, `searchIndexingAppConfig.json`,
`appRunRecord.json`, `SearchResource` `/query`) and were exercised against a live 1.13.6 stack:
the trigger works, the run status goes from running to success, and `runs/latest` answers 204
when the application has never run. They live in the constants below.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from openlakeforge_services.openmetadata import OpenMetadataClient, OpenMetadataError, OpenMetadataTransientError

from olf.common import log
from olf.infra.openmetadata._catalog_seed import CatalogSeed

SEARCH_PATH = "/api/v1/search/query"
SEARCH_INDEX = "database_search_index"
PRODUCT_INDEX = "data_product_search_index"
PRODUCTS_PATH = "/api/v1/dataProducts"
TRIGGER_PATH = "/api/v1/apps/trigger/SearchIndexingApplication"
LATEST_RUN_PATH = "/api/v1/apps/name/SearchIndexingApplication/runs/latest"
TRIGGER_BODY = {"recreateIndex": True, "entities": ["all"]}
_RUNNING = frozenset({"pending", "started", "running", "active", "stopinprogress"})
_FAILED = frozenset({"failed", "activeerror", "stopped"})
TIMEOUT_SECONDS = 600.0
POLL_SECONDS = 5.0


def _hits(client: OpenMetadataClient, query: str, index: str) -> int:
    try:
        result = client.request("GET", SEARCH_PATH, params={"q": query, "index": index, "size": 1})
    except (OpenMetadataError, OpenMetadataTransientError) as exc:
        # A wiped OpenSearch has no index to query, which OpenMetadata reports as an error status
        # (a 5xx reaches us as the client's transient error, after its retries).
        # An authentication or authorization failure is not an empty index: let it surface.
        if exc.status is not None and exc.status >= 400 and exc.status not in (401, 403):
            return 0
        raise
    return int(result.get("hits", {}).get("total", {}).get("value", 0))


def _latest_run(client: OpenMetadataClient) -> Mapping[str, Any]:
    try:
        return client.request("GET", LATEST_RUN_PATH)
    except OpenMetadataError as exc:
        if exc.status in (404, 204):  # the application has never run
            return {}
        raise


def _indexed(client: OpenMetadataClient, fqn: str) -> bool:
    """Whether search holds the data products REST knows; on a first deploy, the first database."""
    if client.request("GET", PRODUCTS_PATH, params={"limit": 1}).get("paging", {}).get("total", 0):
        return _hits(client, "*", PRODUCT_INDEX) > 0
    return _hits(client, f'fullyQualifiedName:"{fqn}"', SEARCH_INDEX) > 0


def ensure_search_indexed(
    client: OpenMetadataClient,
    seed: CatalogSeed,
    *,
    timeout: float = TIMEOUT_SECONDS,
    poll: float = POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Do nothing when search holds the data products (or the first database); otherwise reindex and wait."""
    if not seed.databases:
        return
    fqn = f"{seed.service}.{seed.databases[0]}"
    if _indexed(client, fqn):
        return
    log.step("OpenMetadata search is empty (OpenSearch has no volume); reindexing...")
    before = _latest_run(client).get("timestamp")
    client.request("POST", TRIGGER_PATH, json_body=TRIGGER_BODY, ok_statuses=(200, 202))
    deadline = clock() + timeout
    while clock() < deadline:
        sleep(poll)
        run = _latest_run(client)
        status = str(run.get("status", "")).lower()
        # The previous run still being "latest" means the new one has not registered yet.
        if run.get("timestamp") == before or status in _RUNNING or not status:
            continue
        if status in _FAILED:
            raise OpenMetadataError(f"OpenMetadata search reindex ended as {status!r}; see the openmetadata pod logs.")
        if _indexed(client, fqn):
            log.info("OpenMetadata search reindexed.")
            return
    raise OpenMetadataError(
        f"OpenMetadata search is still empty {timeout:.0f}s after triggering a reindex. Run the "
        "SearchIndexingApplication from OpenMetadata Settings > Applications, then rerun `olf infra deploy`."
    )
