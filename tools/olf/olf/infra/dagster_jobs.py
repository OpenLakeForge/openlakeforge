"""A stage's Dagster as seen by `olf`: launching jobs, its code locations, and running a script in its user-code pod."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from openlakeforge_core import Product
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.dagster import DagsterClient

from olf.common import log
from olf.infra import access, k8s
from olf.infra.contracts import CONTRACT_STAGE_ENV
from olf.infra.dagster import DAGSTER_RELEASE_NAME, DAGSTER_WEBSERVER_SERVICE_NAME, graphql_over
from olf.infra.stage_run import StageConfig, StageError, cfg_environ, kubectl, load_provider_contracts_or_raise

DAGSTER_JOB_TIMEOUT_SECONDS = 1800
DIAGNOSTIC_LOG_LINES = 80


def launch_and_poll_dagster_jobs(
    cfg: StageConfig, *, products: Sequence[Product] | None = None, tags: Mapping[str, str] | None = None
) -> None:
    log.step("Launching and polling Dagster product jobs...")
    with dagster_client(cfg) as client:
        chosen = list(products or cfg.inventory.products)
        # A product that reads another's models fails its run until the other has built: producers go first.
        order = cfg.inventory.product_dependencies.launch_order([product.id for product in chosen])
        for product in sorted(chosen, key=lambda candidate: order.index(candidate.id)):
            launch_and_poll(cfg, client, product.job_name, tags=tags)


@contextmanager
def dagster_client(cfg: StageConfig) -> Iterator[DagsterClient]:
    """A client for this run's stage's Dagster webserver, reached through its service route."""
    assert cfg.dagster_local_port is not None
    log_path = f"/tmp/openlakeforge-{cfg.env}-dagster-port-forward.log"
    with access.service_route(
        f"stage/{cfg_environ(cfg).get(CONTRACT_STAGE_ENV, 'dev')}/orchestration",
        service=DAGSTER_WEBSERVER_SERVICE_NAME,
        remote_port=80,
        namespace=cfg.namespace,
        local_port=cfg.dagster_local_port,
        log_path=log_path,
        revivable=True,
        shared_namespace=cfg.platform_namespace,
        kube_context=cfg.kube_context,
        environ=cfg_environ(cfg),
    ) as route:
        if not k8s.http_wait(f"{route.url}/server_info", attempts=90, delay=2, session=route.session()):
            raise StageError("Dagster endpoint did not become reachable.")
        yield DagsterClient(
            f"{route.url}/graphql",
            expected_location_names=expected_repository_location_names(cfg),
            request_json=graphql_over(route),
        )


def launch_and_poll(
    cfg: StageConfig,
    client: DagsterClient,
    job: str,
    *,
    tags: Mapping[str, str] | None = None,
    run_config: Mapping[str, Any] | None = None,
    asset_selection: Sequence[Sequence[str]] | None = None,
) -> str:
    """Launch `job`, wait for it to succeed, and return its run id."""
    timeout_seconds = int(cfg_environ(cfg).get("DAGSTER_JOB_TIMEOUT_SECONDS", str(DAGSTER_JOB_TIMEOUT_SECONDS)))
    try:
        if asset_selection:
            run_id = client.launch(job, tags=tags, run_config=run_config, asset_selection=asset_selection)
        else:
            run_id = client.launch(job, tags=tags, run_config=run_config)
    except ServiceClientError as exc:
        diagnostics = pod_diagnostics(
            cfg,
            [DAGSTER_WEBSERVER_SERVICE_NAME, *expected_user_code_pods(cfg, client.expected_location_names)],
        )
        raise StageError(f"{exc}\nDagster diagnostics:\n{diagnostics}") from exc
    log.info(f"{job}: launched ({run_id})")
    try:
        client.poll(
            job,
            run_id,
            timeout_seconds=timeout_seconds,
            on_status=log.info,
            failure_details=lambda failed_run: run_pod_failure_details(cfg, failed_run),
            stage=cfg_environ(cfg).get(CONTRACT_STAGE_ENV),
        )
    except ServiceClientError as exc:
        raise StageError(str(exc)) from exc
    return run_id


def run_pod_failure_details(cfg: StageConfig, run_id: str) -> str:
    # Dagster's worker health event says only "K8s job failed"; the pod's
    # termination reason distinguishes an OOM from another worker failure.
    try:
        payload = json.loads(
            kubectl(
                cfg,
                ["get", "pods", "-n", cfg.namespace, "-l", f"dagster/run-id={run_id}", "-o", "json"],
                capture=True,
            )
        )
    except (StageError, json.JSONDecodeError):
        return ""
    lines = []
    for pod in payload.get("items", []):
        status = pod.get("status", {})
        for container in [*status.get("initContainerStatuses", []), *status.get("containerStatuses", [])]:
            for state in (container.get("state", {}), container.get("lastState", {})):
                terminated = state.get("terminated")
                if terminated and terminated.get("exitCode", 0) != 0:
                    lines.append(
                        f"\n  pod {pod['metadata']['name']}, container {container['name']}: "
                        f"{terminated.get('reason', 'terminated')} (exit code {terminated.get('exitCode')})"
                    )
    return "".join(lines)


def expected_user_code_pods(cfg: StageConfig, location_names: Sequence[str]) -> list[str]:
    """Discover configured user-code deployments for bounded failure diagnostics."""
    try:
        raw = kubectl(cfg, ["get", "pods", "-n", cfg.namespace, "-o", "json"], capture=True)
        payload = json.loads(raw)
    except (StageError, json.JSONDecodeError):
        return []
    from olf.infra.deployment.activation import _RELEASE as ACTIVATION_RELEASE

    # User code is the platform release's subchart under `olf infra deploy`, and its
    # own release once `olf infra project deploy` activates a revision.
    releases = {DAGSTER_RELEASE_NAME, ACTIVATION_RELEASE}
    return [
        str(item.get("metadata", {}).get("name"))
        for item in payload.get("items", [])
        if item.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == "dagster-user-deployments"
        and item.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/instance") in releases
        and item.get("metadata", {}).get("labels", {}).get("deployment") in location_names
    ]


def expected_repository_location_names(cfg: StageConfig) -> list[str]:
    """This run's stage's Dagster code locations, from its v3 contract entry.

    `applied_contract_environment` has already validated the contract and
    recorded the stage it served, so this reads the same document the
    contract file or Terraform output supplied.
    """
    stage = cfg_environ(cfg).get(CONTRACT_STAGE_ENV, "")
    stages = load_provider_contracts_or_raise(cfg).get("stages") or {}
    code_locations = (stages.get(stage) or {}).get("orchestration", {}).get("code_locations")
    if not code_locations:
        raise StageError(f"provider_contracts.stages.{stage}.orchestration.code_locations is required.")
    return [location["name"] for location in code_locations]


def in_user_code_pod(cfg: StageConfig, script: str, *args: str) -> tuple[str, str]:
    """(pod, stdout) of `script` run by the stage's own Dagster code server, which holds the catalog credentials."""
    pods = expected_user_code_pods(cfg, expected_repository_location_names(cfg))
    if not pods:
        raise StageError("no Dagster user-code pod to reach the catalog from.")
    command = ["exec", "-n", cfg.namespace, pods[0], "--", "python", "-c", script, *args]
    return pods[0], kubectl(cfg, command, capture=True)


def user_code_pod_json(cfg: StageConfig, script: str, *args: str, what: str) -> tuple[str, Any]:
    """(pod, the JSON `script` printed last) from the stage's user-code pod."""
    pod, output = in_user_code_pod(cfg, script, *args)
    lines = [line for line in output.splitlines() if line.strip()]
    try:
        return pod, json.loads(lines[-1])
    except (IndexError, ValueError) as error:
        raise StageError(f"the catalog read in {pod} printed no {what}: {lines[-3:]}") from error


def pod_diagnostics(cfg: StageConfig, names: list[str], namespaces: Mapping[str, str] | None = None) -> str:
    lines: list[str] = []
    for name in names[:10]:
        namespace = (namespaces or {}).get(name, cfg.namespace)
        try:
            output = kubectl(
                cfg,
                ["logs", "-n", namespace, f"pod/{name}", "--all-containers", f"--tail={DIAGNOSTIC_LOG_LINES}"],
                capture=True,
            )
        except StageError as exc:
            output = f"unable to collect logs: {exc}"
            try:
                description = kubectl(cfg, ["describe", "pod", "-n", namespace, name], capture=True)
            except StageError as describe_exc:
                output += f"\nunable to describe pod: {describe_exc}"
            else:
                output += f"\npod description:\n{description[-6000:]}"
        lines.append(f"{name}:\n{output[-6000:]}")
    return "\n".join(lines)
