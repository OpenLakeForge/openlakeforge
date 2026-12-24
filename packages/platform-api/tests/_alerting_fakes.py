"""An in-memory ops bucket, a fake Dagster and a fake notifier for the alert evaluator's tests."""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError, EndpointConnectionError
from openlakeforge_core.project_activation import ProjectActivation, activation_key, active_key, pointer_document
from openlakeforge_core.project_revision import ComponentEntries, aggregate_components, revision_prefix, sidecar_key
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.dagster import DagsterClient, DagsterJob, DagsterRun, DagsterSchedule
from openlakeforge_services.notify import DeliveryResult

from openlakeforge_platform_api.alerting.run import run_once
from openlakeforge_platform_api.alerting.settings import EvaluatorSettings, ReceiverSetting
from openlakeforge_platform_api.alerting.store import AlertStore


class FakeBucket:
    """get_object and put_object over a dict, as boto3 answers them; `down` raises like an unreachable store."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.down = False
        # Key prefixes whose writes fail, to stand for a store that fails part-way through a run.
        self.failing_writes: tuple[str, ...] = ()

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self._check()
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "x"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        self._check()
        if Key.startswith(self.failing_writes) and self.failing_writes:
            raise EndpointConnectionError(endpoint_url="http://store.invalid")
        self.objects[Key] = Body

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str = "", Delimiter: str = "", ContinuationToken: str = ""
    ) -> dict[str, Any]:
        raise NotImplementedError

    def _check(self) -> None:
        if self.down:
            raise EndpointConnectionError(endpoint_url="http://store.invalid")

    def under(self, prefix: str) -> dict[str, dict[str, Any]]:
        return {key: json.loads(body) for key, body in sorted(self.objects.items()) if key.startswith(prefix)}


def settings_mapping() -> dict[str, Any]:
    return {
        "stages": ["dev"],
        "dagster_graphql_urls": {"dev": "http://dagster-dev/graphql"},
        "state_base_uri": "s3://ops/alerts/",
        "receivers": [{"name": "ops", "url_env": "OPS_URL"}],
    }


GOVERNANCE = "domains:\n  - name: sales\n    products:\n      - id: order_revenue\n"
POLICY = """\
apiVersion: openlakeforge.io/v1beta1
kind: AlertPolicy
routes:
  on-call: ops
defaults:
  notify: [on-call]
rules:
  - match: {domain: "*", product: "*"}
    when:
      run_failed: {}
"""


def everything(receivers: Sequence[str] = ("ops",)) -> str:
    """A policy that turns every product condition on and notifies every named receiver, route name = receiver name."""
    routes = "".join(f"  {name}: {name}\n" for name in receivers)
    return f"""\
apiVersion: openlakeforge.io/v1beta1
kind: AlertPolicy
routes:
{routes}defaults:
  notify: [{", ".join(receivers)}]
rules:
  - match: {{domain: "*", product: "*"}}
    when:
      run_failed: {{}}
      missed_run: {{}}
      freshness: {{}}
      quality: {{}}
      schedule_mismatch: {{}}
      sla: {{}}
"""


def _bytes(content: str | bytes) -> bytes:
    return content if isinstance(content, bytes) else content.encode()


def _sha(content: str | bytes) -> str:
    return hashlib.sha256(_bytes(content)).hexdigest()


def publish(
    bucket: FakeBucket,
    *,
    stage: str = "dev",
    alerts: str | bytes | None = POLICY,
    governance: str = GOVERNANCE,
    seed: str = "a",
    activate: bool = True,
) -> ProjectActivation:
    """A published revision and, unless `activate` is false, the stage's ACTIVE.json naming its activation."""
    files: dict[str, str | bytes] = {"lakehouse_code/governance.yml": governance}
    if alerts is not None:
        files["lakehouse_code/alerts.yml"] = alerts
    components = [
        ComponentEntries("descriptors", {name: _sha(content) for name, content in files.items()}),
        ComponentEntries("image", {"project-code": f"x@sha256:{seed * 64}"}),
    ]
    revision = aggregate_components(components)
    sidecar = {
        "apiVersion": "openlakeforge.io/v1alpha1",
        "kind": "ProjectRevision",
        "schema_version": 2,
        "components": [component.to_dict() for component in components],
        "revision": revision,
    }
    bucket.objects[sidecar_key(revision)] = json.dumps(sidecar).encode()
    for name, content in files.items():
        bucket.objects[f"{revision_prefix(revision)}/descriptors/{name}"] = _bytes(content)
    activation = ProjectActivation(
        deployment_profile="example",
        provider="local",
        stage=stage,  # type: ignore[arg-type]
        project_name="widgets",
        project_revision=revision,
        distribution_version="0.3.0",
        project_code_image=f"x@sha256:{seed * 64}",
        provider_binding_digest="sha256:" + "d" * 64,
        capabilities={"analytics": True},
    ).resolved()
    bucket.objects[activation_key(activation.activation_revision, stage=stage)] = activation.to_json().encode()
    if activate:
        bucket.objects[active_key(stage)] = pointer_document(activation.activation_revision)
    return activation


def declare_everything(bucket: FakeBucket, stages: tuple[str, ...], receivers: Sequence[str] = ("ops",)) -> None:
    """Give each stage that has no activation a policy that turns every product condition on. Alerts are silent
    unless declared, and most evaluator tests are about incidents, not the policy."""
    for stage in stages:
        if active_key(stage) not in bucket.objects:
            publish(bucket, stage=stage, alerts=everything(receivers))


NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
BASE = "s3://ops/alerts/"


class FakeDagster(DagsterClient):
    def __init__(self, runs: list[DagsterRun] | None = None) -> None:
        super().__init__("http://dagster.invalid/graphql")
        self.runs = runs or []
        self.unreadable = False
        # A Dagster that answers but has no code location loaded lists no job.
        self.unloaded = False

    def list_jobs(self) -> list[DagsterJob]:
        self._read()
        return [] if self.unloaded else [DagsterJob("loc", "repo", "orders_job", "")]

    def list_schedules(self) -> list[DagsterSchedule]:
        return []

    def list_runs_by_job(self, job_names: Sequence[str], *, limit: int) -> dict[str, list[DagsterRun]]:
        return {name: self.runs for name in job_names}

    def _read(self) -> None:
        if self.unreadable:
            raise ServiceClientError("boom")

    def finish(self, run_id: str, status: str, at: datetime) -> None:
        stamp = at.timestamp()
        self.runs = [DagsterRun(run_id, "orders_job", status, stamp - 60, stamp - 59, stamp), *self.runs]


@dataclass
class FakeNotifier:
    up: bool = True
    rejecting: bool = False
    sent: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    # Raised by `send` after it is recorded, to stand for the process dying mid-delivery.
    crash: Callable[[], Exception] | None = None

    def send(self, payload: Mapping[str, Any], *, delivery_id: str) -> DeliveryResult:
        self.sent.append((delivery_id, dict(payload)))
        if self.crash:
            raise self.crash()
        if self.rejecting:
            return DeliveryResult("rejected", 404, 1)
        return DeliveryResult("delivered", 200, 1) if self.up else DeliveryResult("retryable", 503, 3)

    @property
    def keys(self) -> list[str]:
        return [key for key, _ in self.sent]


def _settings(*receivers: ReceiverSetting, stages: tuple[str, ...] = ("dev",), **links: Any) -> EvaluatorSettings:
    return EvaluatorSettings.from_mapping(
        {
            "stages": list(stages),
            "dagster_graphql_urls": {stage: f"http://dagster-{stage}/graphql" for stage in stages},
            "state_base_uri": BASE,
            "receivers": [
                {"name": r.name, "url_env": r.url_env, "stages": list(r.stages), "platform": r.platform}
                for r in receivers
            ],
            "links": {"dagster_scheme": "http", "dagster_host_template": "dagster-{stage}.example.test", **links},
        }
    )


def _failed(run_id: str = "run-1") -> DagsterRun:
    stamp = (NOW - timedelta(minutes=30)).timestamp()
    return DagsterRun(run_id, "orders_job", "FAILURE", stamp - 60, stamp - 59, stamp)


def _evaluate(
    settings: EvaluatorSettings,
    bucket: FakeBucket,
    dagster: Mapping[str, DagsterClient],
    notifiers: Mapping[str, FakeNotifier],
    now: datetime = NOW,
) -> Any:
    declare_everything(bucket, settings.stages, [r.name for r in settings.receivers])
    return run_once(
        settings=settings,
        store=AlertStore(bucket, BASE),
        dagster=dagster,
        notifiers=notifiers,
        now=now,
    )


A = ReceiverSetting("ops", "OPS_URL")


def _told(notifier: FakeNotifier) -> list[tuple[str, str, str]]:
    """(stage, condition, event) of everything sent, in order."""
    return [(p["stage"], p["condition"], p["event"]) for _, p in notifier.sent]
