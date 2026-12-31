"""What a Deployment Profile requests, and whether the nodes can hold it.

Requests only: `release/service-requests.yaml` and the size catalogues. A pipeline's own `jobs.yml` sizes are
checked against the live nodes by `olf.infra.deployment.activation`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from olf.common.job_sizing import load_job_sizing
from olf.common.node_sizes import NODE_SIZES_PATH, resolve_nodes
from olf.common.profile import DeploymentTopology, Provider, QueryEngine, ResolvedStage, Size
from olf.common.query_sizing import load_query_sizing
from olf.common.storage_sizes import quantity_bytes

SERVICE_REQUESTS_PATH = "release/service-requests.yaml"
STORAGE_SIZES_PATH = "release/storage-sizes.yaml"
KIND_CONFIG_PATH = "infra/kind/local/kind-cluster.yaml"
# The share of a pool's raw capacity from which a deploy warns: nodes reserve some of it, by an amount not measured.
CLOUD_WARNING_SHARE = 0.85
_LOCAL_LIKE = (Provider.LOCAL, Provider.ONPREM)
# The roots that deploy no access, log or metrics components, and serve every stage from one Trino.
_POC_CLOUDS = (Provider.AWS, Provider.AZURE)
_SIZE_FIELDS = "spec.preset, spec.query.size, spec.jobs.size or the enabled stages (spec.stages)"


@dataclass(frozen=True)
class Pods:
    """Identical pods: the requests of one, and how many."""

    name: str
    stage: str | None
    count: int
    cpu: int  # millicores
    memory: int  # bytes
    volume: int = 0  # bytes


@dataclass(frozen=True)
class Totals:
    cpu: int
    memory: int
    volume: int


def _sum(pods: tuple[Pods, ...]) -> Totals:
    return Totals(
        sum(p.cpu * p.count for p in pods),
        sum(p.memory * p.count for p in pods),
        sum(p.volume * p.count for p in pods),
    )


@dataclass(frozen=True)
class Capacity:
    services: tuple[Pods, ...]  # long-running, kube-system included
    jobs: tuple[Pods, ...]  # one run pod and one Floe Job per enabled stage

    @property
    def running(self) -> Totals:
        return _sum(self.services)

    @property
    def total(self) -> Totals:
        return _sum(self.services + self.jobs)

    @property
    def one_pipeline(self) -> Totals:
        """The services with one run pod and one Floe Job: the least that runs a pipeline."""
        # Every stage takes `spec.jobs.size`, so the first run pod and Floe Job stand for any.
        return _sum(self.services + self.jobs[:2])

    def largest(self, resource: str) -> Pods:
        """The pod that requests most of `cpu` or `memory`: no node smaller than it can run it."""
        pods = [p for p in self.services + self.jobs if p.name != "kube-system"]  # a sum of pods, not one
        return max(pods, key=lambda p: getattr(p, resource))


@dataclass(frozen=True)
class Pool:
    node_type: str
    count: int  # the most the pool may hold
    cpu: int  # millicores per node
    memory: int  # bytes per node


@dataclass(frozen=True)
class Verdict:
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def millicores(quantity: str) -> int:
    text = str(quantity).strip()
    return int(text[:-1]) if text.endswith("m") else int(float(text) * 1000)


def _yaml(root: Path, path: str) -> dict:
    return yaml.safe_load((root / path).read_text(encoding="utf-8"))


def _features(topology: DeploymentTopology, stage: ResolvedStage | None = None) -> set[str]:
    provider = topology.provider
    enabled = [s for s in topology.stages if s.enabled]
    features = {"always"}
    if provider is not Provider.AWS:  # AWS uses RDS and Glue
        features |= {"postgresql", "polaris"}
    if provider is Provider.AZURE or (provider in _LOCAL_LIKE and topology.storage_endpoint is None):
        features.add("local_store")
    if any(s.capabilities.governance for s in enabled):
        features.add("governance")
    if topology.trino_required:
        features.add("trino")
    if stage is not None and stage.capabilities.analytics:
        features.add("analytics")
    if topology.query_engine is QueryEngine.DUCKDB:
        features.add("duckdb")
    if provider in _POC_CLOUDS:
        return features
    features.add("collector")
    if topology.observability.metrics_enabled:
        features.add("metrics")
    if topology.access is not None:
        features |= {"access", "portal" if topology.access.portal_enabled else "static_pages"}
        if provider in _LOCAL_LIKE or topology.access.tls == "acme":
            features.add("certificates")
    if topology.identity is not None:
        features.add("identity")
        if topology.identity.issuer == "github":
            features.add("github")
    return features


def node_count(root: Path, topology: DeploymentTopology) -> int:
    """The nodes a DaemonSet runs on. An onprem cluster is the operator's, so it is counted as one."""
    if topology.provider is Provider.LOCAL:
        return len(_yaml(root, KIND_CONFIG_PATH)["nodes"])
    if topology.provider is Provider.ONPREM:
        return 1
    settings = resolve_nodes(root, topology)
    largest = settings.get("max")
    return int((largest if largest and largest.value else settings["count"]).value)


def node_pool(root: Path, topology: DeploymentTopology) -> Pool | None:
    """The cloud pool olf creates; None on local and onprem, and where neither olf nor the profile names a type."""
    if topology.provider in _LOCAL_LIKE:
        return None
    node_type = resolve_nodes(root, topology)["type"].value
    if node_type is None:
        return None
    entry = _yaml(root, NODE_SIZES_PATH)["types"][topology.provider.value][node_type]
    return Pool(str(node_type), node_count(root, topology), entry["cpu"] * 1000, entry["memory_gib"] * 2**30)


def compute_capacity(root: Path, topology: DeploymentTopology) -> Capacity:
    table = _yaml(root, SERVICE_REQUESTS_PATH)
    storage = _yaml(root, STORAGE_SIZES_PATH)["sizes"][topology.storage_size.value]
    nodes = node_count(root, topology)
    enabled = [s for s in topology.stages if s.enabled]
    services: list[Pods] = []
    for name, entry in table["workloads"].items():
        scope = entry["scope"]
        # AWS and Azure have one Trino for every stage.
        if name == "trino" and topology.provider in _POC_CLOUDS:
            scope = "platform"
        for stage in enabled if scope == "stage" else [None]:
            if entry["when"] not in _features(topology, stage):
                continue
            stage_name = stage.name.value if stage else None
            if entry.get("from") == "query_size":
                size: Size = stage.query_size if stage else topology.query_size
                sizing = load_query_sizing(root, size)
                node = sizing.coordinator
                services.append(
                    Pods(name, stage_name, 1, millicores(node.cpu_request), quantity_bytes(node.memory_request))
                )
                if sizing.worker and sizing.workers:
                    worker = sizing.worker
                    services.append(
                        Pods(
                            "trino-worker",
                            stage_name,
                            sizing.workers,
                            millicores(worker.cpu_request),
                            quantity_bytes(worker.memory_request),
                        )
                    )
                continue
            volume = entry.get("volume", "0")
            if "volume_from" in entry:
                group, key = entry["volume_from"].split(".")
                volume = storage[group][key]
            services.append(
                Pods(
                    name,
                    stage_name,
                    entry.get("replicas", 1) * (nodes if scope == "node" else 1),
                    millicores(entry["cpu"]),
                    quantity_bytes(entry["memory"]),
                    0 if volume == "0" else quantity_bytes(volume),
                )
            )
    if topology.provider is not Provider.ONPREM:
        kind = "local" if topology.provider is Provider.LOCAL else "managed"
        reserved = table["kube_system"][kind]
        services.append(
            Pods(
                "kube-system",
                None,
                1 if kind == "local" else nodes,
                millicores(reserved["cpu"]),
                quantity_bytes(reserved["memory"]),
            )
        )
    sizing = load_job_sizing(root, topology.jobs_size)
    jobs: list[Pods] = []
    for stage in enabled:
        jobs.append(
            Pods(
                "run pod",
                stage.name.value,
                1,
                millicores(sizing.run_pod.cpu_request),
                quantity_bytes(sizing.run_pod.memory_request),
            )
        )
        jobs.append(
            Pods(
                "Floe Job",
                stage.name.value,
                1,
                millicores(sizing.floe_job.cpu_request),
                sizing.floe_job.memory_request_mb * 2**20,
            )
        )
    return Capacity(tuple(services), tuple(jobs))


def gib(value: int) -> str:
    return f"{value / 2**30:.1f} GiB"


def cpus(value: int) -> str:
    return f"{value / 1000:g} CPU"


def check_local(capacity: Capacity, *, cpu: int, memory: int) -> Verdict:
    """Against Docker's host. Every kind node reports the whole host, so node capacity says nothing."""
    least, total = capacity.one_pipeline, capacity.total
    errors: list[str] = []
    warnings: list[str] = []
    if least.memory > memory:
        errors.append(
            f"memory: the services and one pipeline request {gib(least.memory)}, and Docker has {gib(memory)}. "
            f"Give Docker more memory, or lower {_SIZE_FIELDS}."
        )
    elif total.memory > memory:
        warnings.append(
            f"memory: with a pipeline running on every stage at once the deployment requests {gib(total.memory)}, "
            f"and Docker has {gib(memory)}."
        )
    if total.cpu > cpu:
        warnings.append(f"CPU: the deployment requests {cpus(total.cpu)}, and Docker has {cpus(cpu)}: it runs slower.")
    return Verdict(tuple(errors), tuple(warnings))


def check_cloud(capacity: Capacity, topology: DeploymentTopology, pool: Pool, *, disk_gb: int | None) -> Verdict:
    change = "max" if topology.provider is Provider.AWS else "count"
    remedy = f"Change spec.cluster.nodes.type or .{change}, or lower {_SIZE_FIELDS}."
    name = f"{pool.count} x {pool.node_type}"
    errors: list[str] = []
    warnings: list[str] = []
    for resource, label, show in (("memory", "memory", gib), ("cpu", "CPU", cpus)):
        requested, raw = getattr(capacity.total, resource), getattr(pool, resource) * pool.count
        if requested > raw:
            errors.append(
                f"{label}: the deployment requests {show(requested)}, and the pool ({name}) has {show(raw)}. {remedy}"
            )
        elif requested >= raw * CLOUD_WARNING_SHARE:
            warnings.append(
                f"{label}: the deployment requests {show(requested)} of the {show(raw)} of the pool ({name}); "
                "nodes reserve part of it, so pods may stay Pending."
            )
        pod = capacity.largest(resource)
        if getattr(pod, resource) > getattr(pool, resource):
            where = f" on {pod.stage}" if pod.stage else ""
            errors.append(
                f"{label}: {pod.name}{where} requests {show(getattr(pod, resource))}, and one {pool.node_type} has "
                f"{show(getattr(pool, resource))}. Change spec.cluster.nodes.type, or lower spec.query.size or "
                "spec.jobs.size."
            )
    if topology.provider is Provider.SCALEWAY and topology.jobs_size is Size.LARGE and disk_gb is None:
        warnings.append(
            "disk: spec.jobs.size is large and no spec.cluster.nodes.disk_gb is set, so the nodes keep Kapsule's "
            "default disk (20 GB on the large pool), which the files a Floe Job downloads can fill."
        )
    return Verdict(tuple(errors), tuple(warnings))


def report(root: Path, topology: DeploymentTopology) -> dict[str, object]:
    """The totals, the pool and the breakdown that `olf profile resolve` prints."""
    requested = compute_capacity(root, topology)
    pool = node_pool(root, topology)
    return {
        "services": vars(requested.running),
        "total": vars(requested.total),
        "largest_pod": vars(requested.largest("memory")),
        "pool": vars(pool) if pool else None,
        "breakdown": [vars(pods) for pods in (*requested.services, *requested.jobs)],
    }
