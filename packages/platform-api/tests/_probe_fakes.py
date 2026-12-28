"""Service probes wired to a fake cluster, HTTP answers and object store, all healthy unless told otherwise."""

from __future__ import annotations

import io
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError
from openlakeforge_core import SpoolObservation
from openlakeforge_core.quality_sync import SyncSummary

from openlakeforge_platform_api.service_probes import ProbeError, ServiceProbes

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
TTL = timedelta(seconds=60)
DAGSTER = {"app.kubernetes.io/name": "dagster"}
TRINO = {"app.kubernetes.io/name": "trino"}


SUMMARY_KEY = "activations/dev/quality-sync/summary.json"
REPOSITORIES = {"repositoriesOrError": {"__typename": "RepositoryConnection", "nodes": [{"name": "r"}]}}


def controller(labels: Mapping[str, str], *, replicas: int = 1, ready: int | None = None) -> dict[str, Any]:
    return {
        "spec": {"replicas": replicas, "selector": {"matchLabels": dict(labels)}},
        "status": {"readyReplicas": replicas if ready is None else ready},
    }


def pod(
    labels: Mapping[str, str],
    *,
    restarts: int = 0,
    last_died: timedelta = timedelta(minutes=1),
    waiting: str | None = None,
    unschedulable: bool = False,
) -> dict[str, Any]:
    status: dict[str, Any] = {"containerStatuses": [{"restartCount": restarts, "state": {}}]}
    if restarts:
        finished = (NOW - last_died).isoformat().replace("+00:00", "Z")
        status["containerStatuses"][0]["lastState"] = {"terminated": {"finishedAt": finished}}
    if waiting:
        status["containerStatuses"][0]["state"] = {"waiting": {"reason": waiting}}
    if unschedulable:
        status["phase"] = "Pending"
        status["conditions"] = [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}]
    return {"metadata": {"labels": dict(labels)}, "status": status}


class Cluster:
    """A namespace's controllers and pods, answering the list calls the adapter makes."""

    def __init__(
        self,
        controllers: list[dict[str, Any]],
        pods: list[dict[str, Any]],
        statefulsets: list[dict[str, Any]] | None = None,
    ) -> None:
        self.controllers = controllers
        self.statefulsets = statefulsets or []
        self.pods = pods
        self.denied = False
        self.collector_pods: int | None = None

    def __call__(self, path: str) -> Mapping[str, Any]:
        if self.denied:
            raise ProbeError("the Kubernetes API refused the read (HTTP 403)")
        if "/daemonsets/" in path:
            return {} if self.collector_pods is None else {"status": {"desiredNumberScheduled": self.collector_pods}}
        if "/pods" in path:
            return {"items": self.pods}
        if "/deployments" in path or "/statefulsets" in path:
            key, value = path.split("labelSelector=")[1].replace("%2F", "/").split("%3D")
            source = self.controllers if "/deployments" in path else self.statefulsets
            return {"items": [c for c in source if c["spec"]["selector"]["matchLabels"].get(key) == value]}
        return {"items": []}


class Store:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def list_objects_v2(self, **_: Any) -> Any:
        if self.error:
            raise self.error
        return {"KeyCount": 0}


class Archive:
    """The archive listing: objects by key, each with the time it was last modified."""

    def __init__(self, modified: dict[str, datetime] | None = None, error: Exception | None = None) -> None:
        self.modified = modified or {}
        self.error = error
        self.prefixes: list[str] = []

    def list_objects_v2(self, **kwargs: Any) -> Any:
        if self.error:
            raise self.error
        self.prefixes.append(kwargs["Prefix"])
        contents = [{"Key": k, "LastModified": t} for k, t in self.modified.items() if k.startswith(kwargs["Prefix"])]
        return {"Contents": contents, "IsTruncated": False}


ARCHIVE_PREFIX = "activations/dev/logs/v2/namespace=olf-dev/date=2026-11-16/"


def fresh_archive(age: timedelta = timedelta(minutes=2)) -> Archive:
    return Archive({ARCHIVE_PREFIX + "dev-1.ndjson.gz": NOW - age})


class Summaries:
    """The ops bucket's objects as the publication probe reads them; a key that is not there is S3's NoSuchKey."""

    def __init__(self, objects: dict[str, bytes] | None = None, error: Exception | None = None) -> None:
        self.objects = objects or {}
        self.error = error
        self.reads: list[tuple[str, str]] = []

    def get_object(self, **kwargs: Any) -> Any:
        if self.error:
            raise self.error
        self.reads.append((kwargs["Bucket"], kwargs["Key"]))
        if kwargs["Key"] not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[kwargs["Key"]])}


def summary(
    *,
    age: timedelta = timedelta(minutes=3),
    stage: str = "dev",
    pending: int = 0,
    lag: timedelta | None = None,
    failed: int = 0,
    rejected: int = 0,
    error: str | None = None,
    published: datetime | None = None,
) -> Summaries:
    """A bucket holding the reconciler's summary of a pass that ended `age` ago."""
    written = SyncSummary(
        stage=stage,
        observed_at=NOW - age,
        pending=pending,
        failed=failed,
        rejected_runs=rejected,
        oldest_pending_at=None if lag is None else NOW - lag,
        last_success_at=published,
        last_error=error,
    )
    return Summaries({SUMMARY_KEY: written.to_json().encode()})


def spool(
    *,
    age: timedelta | None = None,
    size: int = 0,
    stage: str = "dev",
    seen: datetime = NOW,
    unreadable: bool = False,
    fluent_bit_healthy: bool = True,
) -> SpoolObservation:
    return SpoolObservation(stage, seen, age, size, 512_000_000, unreadable, fluent_bit_healthy)


def healthy_cluster() -> Cluster:
    return Cluster([controller(DAGSTER), controller(TRINO)], [pod(DAGSTER), pod(TRINO)])


def probes(
    cluster: Callable[[str], Mapping[str, Any]] | None = None,
    *,
    info: Callable[[], Mapping[str, Any]] = lambda: {"starting": False},
    polaris: Callable[[str], Mapping[str, Any]] = lambda url: {"status": "UP", "checks": []},
    dagster: Callable[[], Mapping[str, Any]] = lambda: REPOSITORIES,
    store: Store | None = None,
    archive: Archive | None = None,
    spool_read: Callable[[str], tuple[list[SpoolObservation], int]] = lambda url: ([spool()], 0),
    summaries: Summaries | None = None,
    timeout: timedelta = timedelta(seconds=2),
) -> ServiceProbes:
    return ServiceProbes(
        kube_list=cluster or healthy_cluster(),
        http_get_json=lambda url, _timeout: polaris(url) if url.endswith("/q/health/ready") else info(),
        dagster_query=lambda url, query: dagster(),
        store=store or Store(),
        archive_store=archive or fresh_archive(),
        spool_read=spool_read,
        summary_store=summaries or summary(),
        timeout=timeout,
        ttl=TTL,
        clock=lambda: NOW,
    )
