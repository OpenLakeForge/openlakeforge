"""Dagster GraphQL client: list jobs and runs, launch, poll and inspect runs."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import requests
from openlakeforge_core.job_profiles import OOM_KILLED, out_of_memory_hint

from .base import ServiceClientError, TransientServiceError

DAGSTER_JOB_TIMEOUT_SECONDS = 1800
LAUNCH_RETRY_ATTEMPTS = 4
LAUNCH_RETRY_DELAY_SECONDS = 3
# The tag a launch is found by after an ambiguous response; the e2e's default.
E2E_KEY_TAG = "openlakeforge/e2e-key"


class DagsterTransientError(TransientServiceError):
    """Transient Dagster error (5xx, connection, timeout)."""

    pass


class DagsterHTTPError(ServiceClientError):
    """Non-transient Dagster HTTP response (normally a client error)."""

    pass


# The fields every run read selects, so `DagsterRun.from_graphql` sees one shape.
_RUN_FIELDS = "runId jobName status creationTime startTime endTime tags { key value }"

# What every run-list read selects from `runsOrError`, so `_parse_runs` sees one shape.
_RUNS_SELECTION = f"""
__typename
... on Runs {{ results {{ {_RUN_FIELDS} }} }}
... on InvalidPipelineRunsFilterError {{ message }}
... on PythonError {{ message }}
"""

# A run's failure events, read by CI diagnostics (`poll`) and served by the platform API, so the two cannot drift.
# `stack` is never selected: a stack trace can carry locals and paths, and what is not fetched cannot be served.
_ERROR = "message className cause { message className cause { message className cause { message className } } }"
_RUN_FAILURES = f"""
query RunFailures($runId: ID!) {{
  logsForRun(runId: $runId) {{
    __typename
    ... on EventConnection {{
      events {{
        ... on RunFailureEvent {{ message }}
        ... on ExecutionStepFailureEvent {{
          stepKey
          error {{ {_ERROR} }}
        }}
      }}
    }}
    ... on RunNotFoundError {{ message }}
    ... on PythonError {{ message }}
  }}
}}
"""


@dataclass(frozen=True)
class DagsterJob:
    location: str
    repository: str
    name: str
    description: str
    # The job definition's tags, not a run's: a job that has never run has them too.
    tags: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DagsterRun:
    run_id: str
    job_name: str
    status: str
    # Unix seconds, as Dagster reports them; a queued run has no start yet.
    created_at: float
    started_at: float | None
    ended_at: float | None
    tags: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_graphql(cls, run: Mapping[str, Any]) -> DagsterRun:
        return cls(
            run_id=str(run["runId"]),
            job_name=str(run["jobName"]),
            status=str(run["status"]),
            created_at=float(run["creationTime"]),
            started_at=run.get("startTime"),
            ended_at=run.get("endTime"),
            tags={tag["key"]: tag["value"] for tag in run.get("tags") or []},
        )


@dataclass(frozen=True)
class DagsterError:
    message: str
    # The exception's Python class name; Dagster reports none for some errors.
    class_name: str | None


@dataclass(frozen=True)
class DagsterFailure:
    """One failure event of a run: a failed step, or the run's own failure (`step_key` None), such as a run pod the
    kernel killed with no step failed."""

    step_key: str | None
    # A step's error, then each cause in turn: Dagster wraps the step's exception, so the reason is the last one. The
    # run's own failure has its message alone.
    errors: tuple[DagsterError, ...]


@dataclass(frozen=True)
class DagsterSchedule:
    name: str
    job_name: str
    # Dagster's own: RUNNING or STOPPED.
    status: str
    # Dagster's `cronSchedule` is a single cron string, or the repr of a list when a schedule has several.
    cron_schedule: str
    # IANA name; Dagster reports UTC for a schedule that sets none.
    timezone: str
    # Unix seconds the schedule was switched on. None for a schedule that is on by default in code and was never
    # toggled: Dagster stores no start time for it.
    started_at: float | None
    # Unix seconds of the latest tick that requested or tried to request a run; None before the first. Evidence that
    # the scheduler ran, never when a run is due.
    last_tick_at: float | None
    # What the code location declares, as opposed to `status`, which the UI toggle or an earlier toggle may have
    # overridden: RUNNING or STOPPED. Defaulted so a caller that does not read it sees a schedule declared off.
    default_status: str = "STOPPED"


def _parse_runs(result: Mapping[str, Any]) -> list[DagsterRun]:
    if result.get("__typename") != "Runs":
        raise ServiceClientError(f"Dagster could not list runs: {result.get('message', result)}")
    return [DagsterRun.from_graphql(run) for run in result.get("results", [])]


class DagsterClient:
    def __init__(
        self,
        graphql_url: str,
        *,
        expected_location_names: Sequence[str] = (),
        request_json: Callable[[str, Mapping[str, Any] | None], Mapping[str, Any]] | None = None,
    ) -> None:
        self.graphql_url = graphql_url
        self.expected_location_names = tuple(expected_location_names)
        self._request_json = request_json or self._requests_graphql

    def launch(
        self,
        job_name: str,
        *,
        tags: Mapping[str, str] | None = None,
        repository: tuple[str, str] | None = None,
        launch_key: str | None = None,
        key_tag: str = E2E_KEY_TAG,
        run_config: Mapping[str, Any] | None = None,
        asset_selection: Sequence[Sequence[str]] | None = None,
    ) -> str:
        """Launch `job_name` and return its run id.

        The run carries `key_tag` = `launch_key`, so a launch whose response was
        lost is found rather than launched twice. The defaults are the e2e's:
        wait for the job's code location, and a fresh key under E2E_KEY_TAG. A
        caller that must not block or reload code locations passes the
        `repository` it found itself. `run_config` is the run's config, as the
        launchpad takes it (`{"ops": {<op>: {"config": {...}}}}`).
        """
        location_name, repository_name = repository or self.wait_for_repository(job_name)
        launch_key = launch_key or f"openlakeforge-e2e-{job_name}-{uuid.uuid4().hex}"
        run_tags = {**(tags or {}), key_tag: launch_key}
        variables = {
            "executionParams": {
                "selector": {
                    "repositoryLocationName": location_name,
                    "repositoryName": repository_name,
                    "pipelineName": job_name,
                    # Only those asset keys (each a path) of an asset job.
                    **(
                        {"assetSelection": [{"path": list(path)} for path in asset_selection]}
                        if asset_selection
                        else {}
                    ),
                },
                "runConfigData": dict(run_config or {}),
                "mode": "default",
                "executionMetadata": {
                    "tags": [{"key": key, "value": value} for key, value in run_tags.items()],
                },
            }
        }
        last_error: DagsterTransientError | None = None
        for attempt in range(LAUNCH_RETRY_ATTEMPTS):
            try:
                result = self.graphql(
                    """
            mutation LaunchRun($executionParams: ExecutionParams!) {
              launchRun(executionParams: $executionParams) {
                __typename
                ... on LaunchRunSuccess { run { runId status } }
                ... on RunConfigValidationInvalid { errors { message } }
                ... on PythonError { message stack }
              }
            }
            """,
                    variables,
                )["launchRun"]
                break
            except DagsterTransientError as exc:
                last_error = exc
                try:
                    existing = self.find_run_by_tag(launch_key, key_tag=key_tag)
                except ServiceClientError as lookup:
                    # The launch may have been accepted. Only a lookup that answered can say it was not, so an
                    # unanswered one stops here: sending the launch again could start the job twice.
                    raise ServiceClientError(
                        f"Dagster launch for {job_name} is unconfirmed: its reply was lost ({exc}) and the run tagged"
                        f" {key_tag}={launch_key} could not be looked up: {lookup}"
                    ) from lookup
                if existing:
                    return existing
                if attempt + 1 == LAUNCH_RETRY_ATTEMPTS:
                    raise ServiceClientError(
                        f"Dagster launch for {job_name} failed after {LAUNCH_RETRY_ATTEMPTS} attempts: {exc}"
                    ) from exc
                time.sleep(LAUNCH_RETRY_DELAY_SECONDS)
        else:  # pragma: no cover - loop always breaks or raises
            raise ServiceClientError(f"Dagster launch failed: {last_error}")
        if result["__typename"] != "LaunchRunSuccess":
            raise ServiceClientError(f"failed to launch {job_name}: {json.dumps(result, indent=2)}")
        return result["run"]["runId"]

    def find_run_by_tag(self, launch_key: str, *, key_tag: str = E2E_KEY_TAG) -> str | None:
        """Find a run created before an ambiguous HTTP response; None only when Dagster answered that there is none.

        A lookup that fails raises ServiceClientError rather than answering None: read as "no run", it would have a
        launch sent again that may already have started.
        """
        result = self.graphql(
            """
            query ExistingRun($tag: String!, $key: String!) {
              runsOrError(filter: {tags: [{key: $tag, value: $key}]}, limit: 1) {
                __typename
                ... on Runs { results { runId } }
                ... on PythonError { message }
              }
            }
            """,
            {"tag": key_tag, "key": launch_key},
        )["runsOrError"]
        if result.get("__typename") != "Runs":
            raise ServiceClientError(f"Dagster could not list runs by tag: {result.get('message', result)}")
        runs = result.get("results")
        # Only a list says there is no such run; a missing or null one says nothing.
        if not isinstance(runs, list):
            raise ServiceClientError(f"Dagster listed runs by tag without their results: {result}")
        if not runs:
            return None
        run = runs[0]
        run_id = run.get("runId") if isinstance(run, Mapping) else None
        if not isinstance(run_id, str) or not run_id:
            raise ServiceClientError(f"Dagster listed a run by tag without a valid runId: {run}")
        return run_id

    def list_jobs(self) -> list[DagsterJob]:
        """Every job the loaded code locations define, without Dagster's implicit asset jobs."""
        result = self.graphql(
            """
            query Jobs {
              repositoriesOrError {
                __typename
                ... on RepositoryConnection {
                  nodes { name location { name } jobs { name description tags { key value } } }
                }
                ... on PythonError { message }
              }
            }
            """,
        )["repositoriesOrError"]
        if result.get("__typename") != "RepositoryConnection":
            raise ServiceClientError(f"Dagster could not list its repositories: {result.get('message', result)}")
        return [
            DagsterJob(
                location=repository["location"]["name"],
                repository=repository["name"],
                name=job["name"],
                description=job.get("description") or "",
                tags={tag["key"]: tag["value"] for tag in job.get("tags") or []},
            )
            for repository in result.get("nodes", [])
            for job in repository.get("jobs", [])
            # `__ASSET_JOB` and its partitioned variants are Dagster's own, not the project's.
            if not job["name"].startswith("__")
        ]

    def list_schedules(self) -> list[DagsterSchedule]:
        """Every schedule the loaded code locations define, with its on/off state and latest run-requesting tick."""
        result = self.graphql(
            """
            query Schedules {
              repositoriesOrError {
                __typename
                ... on RepositoryConnection {
                  nodes {
                    schedules {
                      name
                      pipelineName
                      cronSchedule
                      executionTimezone
                      defaultStatus
                      scheduleState {
                        status
                        typeSpecificData { __typename ... on ScheduleData { startTimestamp } }
                        ticks(limit: 1, statuses: [SUCCESS, FAILURE]) { timestamp }
                      }
                    }
                  }
                }
                ... on PythonError { message }
              }
            }
            """,
        )["repositoriesOrError"]
        if result.get("__typename") != "RepositoryConnection":
            raise ServiceClientError(f"Dagster could not list its schedules: {result.get('message', result)}")
        schedules = []
        for repository in result.get("nodes", []):
            for schedule in repository.get("schedules", []):
                state = schedule["scheduleState"]
                ticks = state.get("ticks") or []
                started_at = (state.get("typeSpecificData") or {}).get("startTimestamp")
                schedules.append(
                    DagsterSchedule(
                        name=schedule["name"],
                        job_name=schedule["pipelineName"],
                        status=str(state["status"]),
                        cron_schedule=str(schedule["cronSchedule"]),
                        timezone=str(schedule.get("executionTimezone") or "UTC"),
                        started_at=float(started_at) if started_at is not None else None,
                        last_tick_at=float(ticks[0]["timestamp"]) if ticks else None,
                        default_status=str(schedule["defaultStatus"]),
                    )
                )
        return schedules

    def list_runs(self, *, job_name: str = "", limit: int = 20) -> list[DagsterRun]:
        """The most recent runs, newest first, optionally of one job."""
        # Dagster's run filter still names the job `pipelineName`.
        return self._runs({"pipelineName": job_name} if job_name else {}, limit)

    def list_runs_created_after(self, created_after: float, *, limit: int) -> list[DagsterRun]:
        """Every job's runs created after `created_after` (Unix seconds), newest first, at most `limit` of them."""
        return self._runs({"createdAfter": created_after}, limit)

    def list_runs_by_job(self, job_names: Sequence[str], *, limit: int) -> dict[str, list[DagsterRun]]:
        """Each named job's most recent runs, newest first, at most `limit` per job, all read in one request."""
        if not job_names:
            return {}
        aliases = [f"job{index}" for index in range(len(job_names))]
        declared = "".join(f", ${alias}: RunsFilter" for alias in aliases)
        fields = " ".join(
            f"{alias}: runsOrError(filter: ${alias}, limit: $limit) {{ {_RUNS_SELECTION} }}" for alias in aliases
        )
        filters = {alias: {"pipelineName": name} for alias, name in zip(aliases, job_names, strict=True)}
        results = self.graphql(
            f"query LatestRunsByJob($limit: Int{declared}) {{ {fields} }}", {**filters, "limit": limit}
        )
        return {name: _parse_runs(results[alias]) for alias, name in zip(aliases, job_names, strict=True)}

    def _runs(self, run_filter: Mapping[str, Any], limit: int) -> list[DagsterRun]:
        result = self.graphql(
            f"""
            query Runs($filter: RunsFilter, $limit: Int) {{
              runsOrError(filter: $filter, limit: $limit) {{ {_RUNS_SELECTION} }}
            }}
            """,
            {"filter": dict(run_filter), "limit": limit},
        )["runsOrError"]
        return _parse_runs(result)

    def get_run(self, run_id: str) -> DagsterRun | None:
        """One run, or None if Dagster has no run with that id."""
        result = self.graphql(
            f"""
            query Run($runId: ID!) {{
              runOrError(runId: $runId) {{
                __typename
                ... on Run {{ {_RUN_FIELDS} }}
                ... on RunNotFoundError {{ message }}
                ... on PythonError {{ message }}
              }}
            }}
            """,
            {"runId": run_id},
        )["runOrError"]
        if result.get("__typename") == "RunNotFoundError":
            return None
        if result.get("__typename") != "Run":
            raise ServiceClientError(f"Dagster could not read run {run_id}: {result.get('message', result)}")
        return DagsterRun.from_graphql(result)

    def wait_for_repository(
        self,
        job_name: str,
        *,
        timeout_seconds: int = 90,
        delay: float = 2.0,
    ) -> tuple[str, str]:
        deadline = time.monotonic() + timeout_seconds
        last_error: ServiceClientError | None = None
        while time.monotonic() < deadline:
            try:
                return self.discover_repository(job_name)
            except ServiceClientError as exc:
                last_error = exc
                self.try_reload_repository_locations()
                time.sleep(delay)
        detail = f": {last_error}" if last_error else ""
        raise ServiceClientError(
            f"Dagster repository for {job_name} did not become ready "
            f"within {timeout_seconds} seconds{detail}. Required code location may be unavailable; "
            "inspect Dagster webserver and user-code logs."
        )

    def try_reload_repository_location(self, location_name: str) -> None:
        try:
            self.graphql(
                """
                mutation ReloadRepositoryLocation($repositoryLocationName: String!) {
                  reloadRepositoryLocation(repositoryLocationName: $repositoryLocationName) {
                    __typename
                    ... on WorkspaceLocationEntry { name }
                    ... on ReloadNotSupported { message }
                    ... on RepositoryLocationNotFound { message }
                    ... on PythonError { message }
                  }
                }
                """,
                {"repositoryLocationName": location_name},
            )
        except ServiceClientError:
            return

    def reload_location_image(self, location_name: str) -> str | None:
        """Reload one code location in this webserver and return the image it now reports.

        The webserver keeps the snapshot it loaded at startup until something
        reloads it, and a launched run takes its image and container context
        from that snapshot, not from whatever the code server serves now. The
        image is the code server's DAGSTER_CURRENT_IMAGE, which Dagster puts in
        the entry's display metadata; None when the server reports none.
        """
        result = self.graphql(
            """
            mutation ReloadLocation($repositoryLocationName: String!) {
              reloadRepositoryLocation(repositoryLocationName: $repositoryLocationName) {
                __typename
                ... on WorkspaceLocationEntry {
                  displayMetadata { key value }
                  locationOrLoadError { __typename ... on PythonError { message } }
                }
                ... on ReloadNotSupported { message }
                ... on RepositoryLocationNotFound { message }
                ... on UnauthorizedError { message }
                ... on PythonError { message }
              }
            }
            """,
            {"repositoryLocationName": location_name},
        )["reloadRepositoryLocation"]
        if result.get("__typename") != "WorkspaceLocationEntry":
            raise ServiceClientError(
                f"Dagster could not reload code location {location_name}: {result.get('message', result)}"
            )
        loaded = result.get("locationOrLoadError") or {}
        if loaded.get("__typename") == "PythonError":
            raise ServiceClientError(f"code location {location_name} failed to load: {loaded.get('message')}")
        metadata = {item["key"]: item["value"] for item in result.get("displayMetadata") or []}
        return metadata.get("image")

    def try_reload_repository_locations(self) -> None:
        for location_name in self.expected_location_names:
            self.try_reload_repository_location(location_name)

    def poll(
        self,
        job_name: str,
        run_id: str,
        *,
        timeout_seconds: int = DAGSTER_JOB_TIMEOUT_SECONDS,
        delay: float = 10.0,
        attempts: int | None = None,
        on_status: Callable[[str], None] | None = None,
        failure_details: Callable[[str], str] | None = None,
        stage: str | None = None,
    ) -> None:
        terminal = {"SUCCESS", "FAILURE", "CANCELED"}
        last_error: Exception | None = None
        last_status: str | None = None
        remaining_attempts = attempts
        deadline = time.monotonic() + timeout_seconds
        while remaining_attempts is None or remaining_attempts > 0:
            if remaining_attempts is None and time.monotonic() >= deadline:
                break
            if remaining_attempts is not None:
                remaining_attempts -= 1
            try:
                result = self.graphql(
                    """
                    query Run($runId: ID!) {
                      runOrError(runId: $runId) {
                        __typename
                        ... on Run { status }
                        ... on PythonError { message }
                      }
                    }
                    """,
                    {"runId": run_id},
                )["runOrError"]
            except DagsterTransientError as exc:
                last_error = exc
                time.sleep(delay)
                continue
            if result["__typename"] != "Run":
                raise ServiceClientError(f"could not read run {run_id}: {result}")
            status = result["status"]
            if status != last_status:
                if on_status is not None:
                    on_status(f"{job_name}: {status} ({run_id})")
                last_status = status
            if status in terminal:
                if status != "SUCCESS":
                    failures = self._step_failures(run_id)
                    if failure_details is not None:
                        failures += failure_details(run_id)
                    if OOM_KILLED in failures and "out of memory" not in failures:
                        # A step names its own pod (openlakeforge_runtime.oom_hint); what is left is the run pod.
                        failures += "\n  " + out_of_memory_hint(job_name, "run", stage=stage)
                    raise ServiceClientError(f"{job_name} run {run_id} ended with {status}{failures}")
                return
            time.sleep(delay)
        detail = f": {last_error}" if last_error else ""
        raise ServiceClientError(f"{job_name} run {run_id} did not finish within {timeout_seconds} seconds{detail}")

    def run_failures(self, run_id: str) -> list[DagsterFailure]:
        """The run's failed steps and its own failure, in event-log order."""
        logs = self.graphql(_RUN_FAILURES, {"runId": run_id})["logsForRun"]
        events = logs.get("events")
        if not isinstance(events, list):
            raise ServiceClientError(
                f"Dagster could not read the event log of run {run_id}: {logs.get('message', logs)}"
            )
        failures = []
        for event in events:
            if event.get("stepKey"):
                errors, error = [], event.get("error")
                while error:
                    errors.append(DagsterError(str(error.get("message") or ""), error.get("className")))
                    error = error.get("cause")
                failures.append(DagsterFailure(str(event["stepKey"]), tuple(errors)))
            elif event.get("message"):
                failures.append(DagsterFailure(None, (DagsterError(str(event["message"]), None),)))
        return failures

    def _step_failures(self, run_id: str) -> str:
        """The failed steps' own errors, which otherwise live only in the event
        log of a cluster CI has already torn down. Best effort: a failed lookup
        must not replace the run failure being reported."""
        try:
            failures = self.run_failures(run_id)
        except Exception:
            return ""
        lines = []
        for failure in failures:
            messages = [error.message.strip() for error in failure.errors]
            if failure.step_key is None:
                lines.append(f"\n  run: {messages[0]}")
            else:
                lines.append(f"\n  {failure.step_key}: " + "\n    caused by: ".join(messages))
        return "".join(lines)

    def discover_repository(self, job_name: str) -> tuple[str, str]:
        workspace = self.graphql(
            """
            query Workspace {
              workspaceOrError {
                __typename
                ... on Workspace {
                  locationEntries {
                    name
                    locationOrLoadError {
                      __typename
                      ... on RepositoryLocation {
                        repositories {
                          name
                          pipelines { name }
                          jobs { name }
                        }
                      }
                      ... on PythonError { message }
                    }
                  }
                }
              }
            }
            """,
        )["workspaceOrError"]
        if workspace.get("__typename") != "Workspace":
            raise ServiceClientError(f"Dagster workspace query failed: {workspace}")

        load_errors: list[str] = []
        for entry in workspace.get("locationEntries", []):
            location = entry.get("locationOrLoadError") or {}
            if location.get("__typename") != "RepositoryLocation":
                if location.get("__typename") == "PythonError":
                    message = location.get("message", "unknown Dagster workspace error").strip()
                    load_errors.append(f"{entry.get('name')}: {message}")
                continue
            for repo in location.get("repositories", []):
                job_names = {job["name"] for job in repo.get("jobs", [])}
                pipeline_names = {pipeline["name"] for pipeline in repo.get("pipelines", [])}
                if job_name in job_names or job_name in pipeline_names:
                    return entry["name"], repo["name"]
        detail = f" Workspace load errors: {'; '.join(load_errors)}" if load_errors else ""
        raise ServiceClientError(f"Dagster job {job_name} is not available yet.{detail}")

    def graphql(self, query: str, variables: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        data = self._request_json(query, variables)
        if data.get("errors"):
            raise ServiceClientError(json.dumps(data["errors"], indent=2))
        answer = data.get("data")
        if not isinstance(answer, Mapping) or not answer:
            # Dagster answers every query it ran with `data` or `errors`; a reply with neither came from something in
            # front of it, such as a proxy while the webserver restarts.
            raise DagsterTransientError("Dagster GraphQL answered something that is not a GraphQL response")
        return answer

    def _requests_graphql(self, query: str, variables: Mapping[str, Any] | None) -> Mapping[str, Any]:
        try:
            response = requests.post(
                self.graphql_url,
                json={"query": query, "variables": variables or {}},
                headers={"Accept": "application/json"},
                timeout=30,
            )
            response.raise_for_status()
            body = response.json()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status is not None and 500 <= status < 600:
                raise DagsterTransientError(f"Dagster GraphQL HTTP {status}: {exc}") from exc
            raise DagsterHTTPError(f"Dagster GraphQL HTTP {status}: {exc}") from exc
        except requests.RequestException as exc:
            # Besides a refused or timed-out connection, this is a body cut off mid-transfer or one that is not JSON
            # (requests' JSONDecodeError is a RequestException): a webserver that is restarting, or the proxy in front
            # of it, answers 200 with an HTML page. Every caller handles ServiceClientError and nothing else.
            raise DagsterTransientError(f"Dagster GraphQL request failed: {exc}") from exc
        if not isinstance(body, dict):
            raise DagsterTransientError("Dagster GraphQL answered something that is not a GraphQL response")
        return body
