"""Find, create, extend and wait for a person's agent-sandbox SandboxClaim."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

SUBJECT_LABEL = "openlakeforge.io/query-subject"
SUBJECT_ANNOTATION = "openlakeforge.io/query-subject"
CREATED_ANNOTATION = "openlakeforge.io/query-created"
TOKEN_ENV = "QUACK_TOKEN"

_SERVICE_ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_API_SERVER = "https://kubernetes.default.svc"
_GROUP_PATH = "/apis/extensions.agents.x-k8s.io/v1beta1"
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_EXPIRED_REMEMBERED = 1024
_KEY_LENGTH = 10  # the digest prefix in a claim name

# (method, path, query, body, content type) -> (HTTP status, parsed JSON body)
Transport = Callable[[str, str, Mapping[str, str], Mapping[str, Any] | None, str], tuple[int, Mapping[str, Any]]]


class ClaimError(Exception):
    """The claim could not be read, written or brought to Ready."""


@dataclass(frozen=True)
class Pod:
    """A person's DuckDB pod: its claim, its Quack token and its service name once the pod is ready."""

    name: str
    token: str
    fqdn: str | None


def in_cluster_transport(timeout: float = 10.0) -> Transport:
    """Call the API server as the pod's ServiceAccount, reading the rotated token on every call."""

    def call(
        method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None, content_type: str
    ) -> tuple[int, Mapping[str, Any]]:
        try:
            token = (_SERVICE_ACCOUNT / "token").read_text().strip()
            response = requests.request(
                method,
                f"{_API_SERVER}{path}",
                params=dict(query),
                data=json.dumps(body) if body is not None else None,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "Content-Type": content_type,
                },
                verify=str(_SERVICE_ACCOUNT / "ca.crt"),
                timeout=timeout,
            )
        except (OSError, requests.RequestException) as exc:
            raise ClaimError(f"the Kubernetes API is unreachable: {type(exc).__name__}") from exc
        try:
            parsed = response.json()
        except ValueError:
            parsed = {}
        return response.status_code, parsed if isinstance(parsed, dict) else {}

    return call


def subject_hash(subject: str) -> str:
    """A label-safe digest of a subject; the subject itself is never put in a name or label."""
    return hashlib.sha256(subject.encode()).hexdigest()[:32]


def _format(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_TIME_FORMAT)


def _parse(value: str) -> datetime:
    return datetime.strptime(value, _TIME_FORMAT).replace(tzinfo=UTC)


class ClaimManager:
    """One namespace, one warm pool: a person's claims, the only resource touched being sandboxclaims."""

    def __init__(
        self,
        namespace: str,
        pool: str = "duckdb-query",
        idle_ttl: timedelta = timedelta(minutes=15),
        max_age: timedelta = timedelta(hours=8),
        transport: Transport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base = f"{_GROUP_PATH}/namespaces/{namespace}/sandboxclaims"
        self._pool = pool
        self._idle_ttl = idle_ttl
        self._max_age = max_age
        self._transport = transport or in_cluster_transport()
        self._clock = clock
        self._sleep = sleep
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._expired: OrderedDict[str, None] = OrderedDict()

    def ensure(self, subject: str) -> Pod:
        """The person's live claim, extended; a new one when none is live."""
        with self._lock(subject_hash(subject)[:_KEY_LENGTH]):
            live = self._live_claim(subject)
            if live is None:
                return self._pod(self._create(subject))
            return self._pod(self._extend(live))

    def extend(self, pod: Pod) -> None:
        """Push the claim's shutdown time out by the idle TTL, never past its maximum age."""
        with self._lock(_pod_key(pod)):
            if pod.name in self._expired:
                return
            self._extend(self._request("GET", f"{self._base}/{pod.name}"))

    def expire(self, pod: Pod) -> None:
        """End the pod now: its shutdown time becomes the present, so the claim is gone and a new one is made next."""
        with self._lock(_pod_key(pod)):
            patch = {"spec": {"lifecycle": {"shutdownTime": _format(self._clock())}}}
            self._request("PATCH", f"{self._base}/{pod.name}", body=patch, content_type="application/merge-patch+json")
            # Remembered because the API's one-second timestamps leave the claim "live" until the next second.
            self._expired[pod.name] = None
            while len(self._expired) > _EXPIRED_REMEMBERED:
                self._expired.popitem(last=False)

    def _lock(self, key: str) -> threading.Lock:
        """One lock per person: no second claim from a concurrent ensure, no revived claim from a late extend."""
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def wait_ready(self, pod: Pod, timeout: float) -> Pod:
        """Poll the claim until it is Ready with a service name; ClaimError on timeout."""
        deadline = self._clock() + timedelta(seconds=timeout)
        while True:
            ready = self._pod(self._request("GET", f"{self._base}/{pod.name}"))
            if ready.fqdn:
                return ready
            if self._clock() >= deadline:
                raise ClaimError(f"claim {pod.name} was not Ready within {timeout:g} seconds")
            self._sleep(1.0)

    def _live_claim(self, subject: str) -> Mapping[str, Any] | None:
        listing = self._request("GET", self._base, {"labelSelector": f"{SUBJECT_LABEL}={subject_hash(subject)}"})
        now = self._clock()
        live: list[tuple[datetime, Mapping[str, Any]]] = []
        for claim in listing.get("items", []):
            meta = claim.get("metadata", {})
            annotations = meta.get("annotations") or {}
            if meta.get("deletionTimestamp") or annotations.get(SUBJECT_ANNOTATION) != subject:
                continue
            if meta.get("name") in self._expired:
                continue
            try:
                created = _parse(annotations[CREATED_ANNOTATION])
                _token(claim)
                due = _parse(claim["spec"]["lifecycle"]["shutdownTime"])
            except (KeyError, ValueError):
                continue
            if now < created + self._max_age and now < due:
                live.append((created, claim))
        return max(live, key=lambda item: item[0])[1] if live else None

    def _create(self, subject: str) -> Mapping[str, Any]:
        digest = subject_hash(subject)
        now = self._clock()
        body = {
            "apiVersion": "extensions.agents.x-k8s.io/v1beta1",
            "kind": "SandboxClaim",
            "metadata": {
                "name": f"duckdb-{digest[:10]}-{secrets.token_hex(4)}",
                "labels": {SUBJECT_LABEL: digest},
                "annotations": {SUBJECT_ANNOTATION: subject, CREATED_ANNOTATION: _format(now)},
            },
            "spec": {
                "warmPoolRef": {"name": self._pool},
                "env": [{"name": TOKEN_ENV, "value": secrets.token_urlsafe(32)}],
                "lifecycle": {"shutdownPolicy": "Delete", "shutdownTime": _format(self._shutdown(now, now))},
            },
        }
        return self._request("POST", self._base, body=body)

    def _extend(self, claim: Mapping[str, Any]) -> Mapping[str, Any]:
        created = _parse(claim["metadata"]["annotations"][CREATED_ANNOTATION])
        shutdown = self._shutdown(self._clock(), created)
        patch = {"spec": {"lifecycle": {"shutdownTime": _format(shutdown)}}}
        path = f"{self._base}/{claim['metadata']['name']}"
        return self._request("PATCH", path, body=patch, content_type="application/merge-patch+json")

    def _shutdown(self, now: datetime, created: datetime) -> datetime:
        return min(now + self._idle_ttl, created + self._max_age)

    def _pod(self, claim: Mapping[str, Any]) -> Pod:
        status = claim.get("status") or {}
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or [])
        fqdn = (status.get("sandbox") or {}).get("serviceFQDN")
        return Pod(claim["metadata"]["name"], _token(claim), fqdn if ready and fqdn else None)

    def _request(
        self,
        method: str,
        path: str,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
        content_type: str = "application/json",
    ) -> Mapping[str, Any]:
        status, parsed = self._transport(method, path, query or {}, body, content_type)
        if status >= 300:
            raise ClaimError(f"the Kubernetes API answered HTTP {status} for {method} sandboxclaims")
        return parsed


def _token(claim: Mapping[str, Any]) -> str:
    """The Quack token, read back from the claim's literal env (KeyError when it has none)."""
    for item in claim["spec"]["env"]:
        if item.get("name") == TOKEN_ENV and item.get("value"):
            return str(item["value"])
    raise KeyError(TOKEN_ENV)


def _pod_key(pod: Pod) -> str:
    """The person's lock key, read from the claim name `duckdb-<digest prefix>-<random>` that ensure() gave it."""
    parts = pod.name.split("-")
    return parts[1] if len(parts) == 3 else pod.name
