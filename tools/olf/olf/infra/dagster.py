"""How to reach a stage's Dagster webserver: its service name and the GraphQL transport."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

import requests
from openlakeforge_services.dagster import DagsterHTTPError, DagsterTransientError
from urllib3.exceptions import NewConnectionError

from olf.infra import access, k8s

# No root overrides modules/orchestration/dagster's `release_name`: each stage
# runs its own "dagster" release, and its namespace is what tells them apart.
# The contract carries no service name, and reading one from Terraform output
# would tie a caller to platform state a contract-file run does not have.
DAGSTER_RELEASE_NAME = "dagster"
DAGSTER_WEBSERVER_SERVICE_NAME = f"{DAGSTER_RELEASE_NAME}-dagster-webserver"


def _never_reached_server(exc: BaseException) -> bool:
    """Whether `exc` is a connection-establishment failure, found anywhere in its cause/args chain."""
    pending: list[Any] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, NewConnectionError | ConnectionRefusedError):
            return True
        if isinstance(current, BaseException):
            pending += [current.__cause__, current.__context__, *current.args]
            pending.append(getattr(current, "reason", None))
    return False


_READ_DOCUMENT = re.compile(r"\s*(?:#[^\n]*\n\s*)*(?:query\b|\{)")


def _is_query(document: str) -> bool:
    """Whether the GraphQL document only reads: a `query`, or the anonymous `{ ... }` shorthand for one.

    Anything else, a `mutation` or a form this does not recognise, is not replayed.
    """
    return _READ_DOCUMENT.match(document) is not None


def graphql_over(route: access.Route) -> Callable[[str, Mapping[str, Any] | None], Mapping[str, Any]]:
    """DagsterClient's GraphQL transport, sent through the route's proxy exemption and CA."""
    session = route.session()

    def post(query: str, variables: Mapping[str, Any] | None) -> requests.Response:
        return session.post(
            f"{route.url}/graphql",
            json={"query": query, "variables": variables or {}},
            headers={"Accept": "application/json"},
            timeout=30,
        )

    def send(query: str, variables: Mapping[str, Any] | None) -> requests.Response:
        try:
            return post(query, variables)
        except (requests.ConnectionError, requests.Timeout) as exc:
            # The webserver pod is Ready but the kubectl forward in front of it can die mid-suite, or keep listening
            # while carrying nothing ("error creating error stream ... Timeout occurred"). A refusal, a reset and a
            # timeout all make the forward suspect, so it is relaunched even if its port still accepts TCP. Then
            # only a request that never reached the server, or a read, is sent again: after a reset or a timeout
            # Dagster may already have acted on a mutation, and replaying `launchPipelineExecution` would start
            # the run twice.
            refused = _never_reached_server(exc)
            read = _is_query(query)
            # The webserver closes an idle keep-alive connection after 5 s and the forward does not say so, so
            # the first request on a pooled connection that sat through a slow check fails with
            # RemoteDisconnected before it reaches Dagster. A read is safe to send again, once, on a new one,
            # before the forward is blamed.
            plain = isinstance(exc, requests.ConnectionError) and read and (not refused or route.revive is None)
            if plain:
                try:
                    return post(query, variables)
                except (requests.ConnectionError, requests.Timeout):
                    pass
            if route.revive is None:
                raise
            route.revive()
            if refused or (read and not plain):
                return post(query, variables)
            raise

    def request_json(query: str, variables: Mapping[str, Any] | None) -> Mapping[str, Any]:
        try:
            response = send(query, variables)
            response.raise_for_status()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and 500 <= status < 600:
                raise DagsterTransientError(f"Dagster GraphQL HTTP {status}: {exc}") from exc
            raise DagsterHTTPError(f"Dagster GraphQL HTTP {status}: {exc}") from exc
        except (requests.ConnectionError, requests.Timeout, k8s.PortForwardRelaunchError) as exc:
            raise DagsterTransientError(f"Dagster GraphQL request failed: {exc}") from exc
        return response.json()

    return request_json
