"""The ingestion-bot Secret's copies in the stage namespaces, kept by the platform phase.

A Secret cannot be read across namespaces, so each governed stage's Dagster needs its own copy of the
one the bootstrap keeps in the shared namespace.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from olf.common import log
from olf.common.profile import StageName
from olf.common.provider_contracts import ProviderContracts
from olf.infra import k8s, trino
from olf.infra.openmetadata._auth import INGESTION_BOT_SECRET
from olf.infra.openmetadata._ingestion import JOB_NAME, POLARIS_SECRET
from olf.infra.openmetadata._profiler import PROFILER_JOB_NAME


def revoke_trino_crawl(
    shared_namespace: str,
    revoked: Sequence[str],
    stale_stages: Sequence[str] = (),
    *,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Remove the Trino crawl and its Polaris credential from the stages in `revoked`.

    The crawl runs beside the stage's coordinator with a copy of the `openmetadata` principal's Secret,
    and that principal reads every stage's catalog (ADR 0019 D12). A stage that turns governance
    off keeps its namespace, where run pods execute project code, so the copy must not outlive the crawl.
    The shared namespace holds the source, which the governed stages still need. With one shared Trino every
    stage's CronJobs run there, so those of `stale_stages` (ungoverned, or moved to a Trino of their own) go by name.
    """
    for stage in stale_stages:
        for job_name in (JOB_NAME, PROFILER_JOB_NAME):
            k8s.delete_cronjob(f"{job_name}-lakehouse-{stage}", shared_namespace, environ=environ)
    for namespace in revoked:
        if namespace == shared_namespace:
            continue
        # The CronJob first: a crawl it starts after the Secret is gone would fail on a missing key.
        for job_name in (JOB_NAME, PROFILER_JOB_NAME):
            selector = f"openlakeforge.io/job={job_name}"
            k8s.delete_cronjobs(selector, namespace, environ=environ)
            k8s.delete_jobs(selector, namespace, environ=environ)
        if k8s.secret_data(POLARIS_SECRET, namespace, environ=environ) is not None:
            k8s.delete_secret(POLARIS_SECRET, namespace, environ=environ)
            # The name is spelled out: CodeQL treats any value named like a secret as one, and this is only a name.
            log.info(f"Revoked Secret 'polaris-om-creds', the Trino crawl and the profiler from '{namespace}'.")


def replication_namespaces(contracts: ProviderContracts) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The governed stages' namespaces, and the other enabled stages' ones, as the roots'
    `workload_namespaces` and `revoked_namespaces` compute them."""
    governed = tuple(stage.namespace for stage in contracts.governed_stages.values())
    revoked = tuple(stage.namespace for stage in contracts.stages.values() if stage.governance is None)
    return governed, revoked


def stages_without_shared_crawl(contracts: ProviderContracts, shared_namespace: str) -> list[str]:
    """The stages that run no crawl in the shared namespace: the ungoverned ones, and a governed one with its own
    Trino, where a deployment that had one shared Trino left the crawl behind."""
    beside_shared = {
        name
        for name, stage in contracts.governed_stages.items()
        if trino.service_namespace(
            {"OPENLAKEFORGE_QUERY_TRINO_HOST": urlsplit(stage.query["endpoint"]).hostname or ""}, shared_namespace
        )
        == shared_namespace
    }
    return [stage.value for stage in StageName if stage not in beside_shared]


def replicate_ingestion_bot(
    shared_namespace: str,
    governed: Sequence[str],
    revoked: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Copy the Secret, exactly its keys and nothing else, into `governed`; delete it from `revoked`.

    A namespace equal to the shared one is skipped either way: the single-namespace cloud roots
    run every stage there, and revoking would delete the source.
    """
    source = k8s.secret_data(INGESTION_BOT_SECRET, shared_namespace, environ=environ)
    if source is None:
        raise k8s.KubectlError(f"Source Secret '{INGESTION_BOT_SECRET}' is missing in '{shared_namespace}'.")
    for target in governed:
        if target == shared_namespace or k8s.secret_data(INGESTION_BOT_SECRET, target, environ=environ) == source:
            continue
        # Replaced rather than applied: an apply keeps a key the source no longer has, and the
        # Dagster pods mount every key as an environment variable.
        k8s.delete_secret(INGESTION_BOT_SECRET, target, environ=environ)
        values = {key: base64.b64decode(value).decode("utf-8") for key, value in source.items()}
        k8s.write_secret(INGESTION_BOT_SECRET, target, values, overwrite=False, environ=environ)
        # The name is spelled out: CodeQL treats any value named like a secret as one, and this is only a name.
        log.info(f"Replicated Secret 'openmetadata-ingestion-bot' into '{target}'.")
    # A stage that turns governance off keeps its namespace, and the copy there stays a valid
    # credential until the bootstrap next rotates the token, which a topology change does not do.
    revoke_ingestion_bot([namespace for namespace in revoked if namespace != shared_namespace], environ=environ)


def revoke_ingestion_bot(namespaces: Sequence[str], *, environ: Mapping[str, str] | None = None) -> None:
    """Delete the Secret, by its exact name, from each namespace that has it."""
    for namespace in dict.fromkeys(namespaces):
        if k8s.secret_data(INGESTION_BOT_SECRET, namespace, environ=environ) is not None:
            k8s.delete_secret(INGESTION_BOT_SECRET, namespace, environ=environ)
            log.info(f"Revoked Secret 'openmetadata-ingestion-bot' from '{namespace}'.")
