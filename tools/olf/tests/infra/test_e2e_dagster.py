import json
from http.client import RemoteDisconnected
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import requests
from conftest import E2E_INVENTORY, e2e_cfg
from openlakeforge_services import dagster as dagster_client_module
from openlakeforge_services.base import ServiceClientError
from openlakeforge_services.dagster import DagsterClient, DagsterTransientError
from urllib3.exceptions import ProtocolError

from olf.common.contract_state import PROVIDER_CONTRACTS_FILE_ENV
from olf.infra import dagster, dagster_jobs
from olf.infra.contracts import CONTRACT_STAGE_ENV
from olf.infra.e2e._shell import E2EConfig, E2EError


def test_dagster_repository_discovery_finds_all_pipeline_locations_in_merged_location() -> None:
    client = DagsterClient(
        "http://dagster/graphql",
        request_json=lambda _query, _variables=None: {
            "data": {
                "workspaceOrError": {
                    "__typename": "Workspace",
                    "locationEntries": [
                        {
                            "name": "openlakeforge-dagster",
                            "locationOrLoadError": {
                                "__typename": "RepositoryLocation",
                                "repositories": [
                                    {
                                        "name": "__repository__",
                                        "pipelines": [
                                            {"name": "sales_order_revenue_pipeline"},
                                            {"name": "sales_customer_health_pipeline"},
                                            {"name": "supply_chain_inventory_reliability_pipeline"},
                                        ],
                                    }
                                ],
                            },
                        }
                    ],
                }
            }
        },
    )

    assert client.discover_repository("sales_order_revenue_pipeline") == ("openlakeforge-dagster", "__repository__")
    assert client.discover_repository("sales_customer_health_pipeline") == ("openlakeforge-dagster", "__repository__")
    assert client.discover_repository("supply_chain_inventory_reliability_pipeline") == (
        "openlakeforge-dagster",
        "__repository__",
    )


def test_dagster_repository_discovery_finds_job_location() -> None:
    client = DagsterClient(
        "http://dagster/graphql",
        request_json=lambda _query, _variables=None: {
            "data": {
                "workspaceOrError": {
                    "__typename": "Workspace",
                    "locationEntries": [
                        {
                            "name": "openlakeforge-dagster",
                            "locationOrLoadError": {
                                "__typename": "RepositoryLocation",
                                "repositories": [
                                    {
                                        "name": "__repository__",
                                        "jobs": [{"name": "sales_order_revenue_pipeline"}],
                                    }
                                ],
                            },
                        }
                    ],
                }
            }
        },
    )

    assert client.discover_repository("sales_order_revenue_pipeline") == ("openlakeforge-dagster", "__repository__")


def test_dagster_repository_discovery_raises_on_workspace_error() -> None:
    client = DagsterClient(
        "http://dagster/graphql",
        request_json=lambda _query, _variables=None: {"errors": [{"message": "workspace unavailable"}]},
    )

    with pytest.raises(ServiceClientError, match="workspace unavailable"):
        client.discover_repository("supply_chain_inventory_reliability_pipeline")


def test_dagster_repository_discovery_reports_load_errors() -> None:
    client = DagsterClient(
        "http://dagster/graphql",
        request_json=lambda _query, _variables=None: {
            "data": {
                "workspaceOrError": {
                    "__typename": "Workspace",
                    "locationEntries": [
                        {
                            "name": "openlakeforge-dagster",
                            "locationOrLoadError": {
                                "__typename": "PythonError",
                                "message": "user code unreachable",
                            },
                        }
                    ],
                }
            }
        },
    )

    with pytest.raises(ServiceClientError, match="user code unreachable"):
        client.discover_repository("sales_order_revenue_pipeline")


def test_dagster_launch_uses_discovered_repository() -> None:
    calls: list[dict[str, Any]] = []

    def request_json(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append({"query": query, "variables": variables})
        if "query Workspace" in query:
            return {
                "data": {
                    "workspaceOrError": {
                        "__typename": "Workspace",
                        "locationEntries": [
                            {
                                "name": "openlakeforge-dagster",
                                "locationOrLoadError": {
                                    "__typename": "RepositoryLocation",
                                    "repositories": [
                                        {
                                            "name": "__repository__",
                                            "pipelines": [{"name": "sales_order_revenue_pipeline"}],
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                }
            }
        return {"data": {"launchRun": {"__typename": "LaunchRunSuccess", "run": {"runId": "run-1"}}}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    assert client.launch("sales_order_revenue_pipeline") == "run-1"
    selector = calls[-1]["variables"]["executionParams"]["selector"]
    assert selector == {
        "repositoryLocationName": "openlakeforge-dagster",
        "repositoryName": "__repository__",
        "pipelineName": "sales_order_revenue_pipeline",
    }


def test_dagster_wait_for_repository_retries_until_job_is_available() -> None:
    responses = [
        {
            "data": {
                "workspaceOrError": {
                    "__typename": "Workspace",
                    "locationEntries": [
                        {
                            "name": "openlakeforge-dagster",
                            "locationOrLoadError": {
                                "__typename": "PythonError",
                                "message": "user code unreachable",
                            },
                        }
                    ],
                }
            }
        },
        {
            "data": {
                "reloadRepositoryLocation": {
                    "__typename": "WorkspaceLocationEntry",
                    "name": "openlakeforge-dagster",
                }
            }
        },
        {
            "data": {
                "workspaceOrError": {
                    "__typename": "Workspace",
                    "locationEntries": [
                        {
                            "name": "openlakeforge-dagster",
                            "locationOrLoadError": {
                                "__typename": "RepositoryLocation",
                                "repositories": [
                                    {
                                        "name": "__repository__",
                                        "jobs": [{"name": "sales_order_revenue_pipeline"}],
                                    }
                                ],
                            },
                        }
                    ],
                }
            }
        },
    ]

    def request_json(_query: str, _variables: dict[str, Any] | None = None) -> dict[str, Any]:
        return responses.pop(0)

    client = DagsterClient(
        "http://dagster/graphql",
        expected_location_names=["openlakeforge-dagster"],
        request_json=request_json,
    )

    assert client.wait_for_repository("sales_order_revenue_pipeline", timeout_seconds=1, delay=0) == (
        "openlakeforge-dagster",
        "__repository__",
    )


def _contract_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stage: str) -> None:
    """Point e2e at an exported contract file only: no Terraform directory exists."""
    contract = json.loads((Path(__file__).parents[1] / "fixtures" / "local-provider-contracts-v3.json").read_text())
    contract["stages"]["prod"]["orchestration"]["code_locations"] = [
        {"name": "sales", "definitions_module": "lakehouse_code.sales"},
        {"name": "supply-chain", "definitions_module": "lakehouse_code.supply_chain"},
    ]
    path = tmp_path / "provider-contracts.json"
    path.write_text(json.dumps(contract))
    monkeypatch.setenv(PROVIDER_CONTRACTS_FILE_ENV, str(path))
    monkeypatch.setenv(CONTRACT_STAGE_ENV, stage)


@pytest.mark.parametrize(
    ("stage", "expected"), [("dev", ["openlakeforge-dagster"]), ("prod", ["sales", "supply-chain"])]
)
def test_expected_repository_location_names_reads_the_stage_from_the_contract_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stage: str, expected: list[str]
) -> None:
    _contract_file(tmp_path, monkeypatch, stage=stage)

    assert dagster_jobs.expected_repository_location_names(e2e_cfg(tmp_path)) == expected


def test_expected_repository_location_names_rejects_a_stage_the_contract_lacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _contract_file(tmp_path, monkeypatch, stage="uat")

    with pytest.raises(E2EError, match="stages.uat.orchestration.code_locations"):
        dagster_jobs.expected_repository_location_names(e2e_cfg(tmp_path))


def test_expected_user_code_pods_filters_to_configured_locations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        dagster_jobs,
        "kubectl",
        lambda *_args, **_kwargs: json.dumps(
            {
                "items": [
                    {
                        "metadata": {
                            "name": "dagster-dagster-user-deployments-openlakeforge-dagster-abc",
                            "labels": {
                                "app.kubernetes.io/name": "dagster-user-deployments",
                                "app.kubernetes.io/instance": "dagster",
                                "deployment": "openlakeforge-dagster",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "dagster-dagster-user-deployments-sales-dagster-def",
                            "labels": {
                                "app.kubernetes.io/name": "dagster-user-deployments",
                                "app.kubernetes.io/instance": "dagster",
                                "deployment": "sales-dagster",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "dagster-dagster-user-deployments-supply-chain-dagster-ghi",
                            "labels": {
                                "app.kubernetes.io/name": "dagster-user-deployments",
                                "app.kubernetes.io/instance": "dagster",
                                "deployment": "supply-chain-dagster",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "openlakeforge-project-dagster-user-deployments-openlakeforge-dagster-jkl",
                            "labels": {
                                "app.kubernetes.io/name": "dagster-user-deployments",
                                "app.kubernetes.io/instance": "openlakeforge-project",
                                "deployment": "openlakeforge-dagster",
                            },
                        }
                    },
                    {
                        "metadata": {
                            "name": "other-release-user-code",
                            "labels": {
                                "app.kubernetes.io/name": "dagster-user-deployments",
                                "app.kubernetes.io/instance": "other-dagster",
                                "deployment": "openlakeforge-dagster",
                            },
                        }
                    },
                    {"metadata": {"name": "unrelated"}},
                ]
            }
        ),
    )

    assert dagster_jobs.expected_user_code_pods(e2e_cfg(tmp_path), ["openlakeforge-dagster"]) == [
        "dagster-dagster-user-deployments-openlakeforge-dagster-abc",
        "openlakeforge-project-dagster-user-deployments-openlakeforge-dagster-jkl",
    ]
    assert dagster_jobs.expected_user_code_pods(e2e_cfg(tmp_path), ["sales-dagster", "supply-chain-dagster"]) == [
        "dagster-dagster-user-deployments-sales-dagster-def",
        "dagster-dagster-user-deployments-supply-chain-dagster-ghi",
    ]


def test_dagster_client_reloads_every_configured_location() -> None:
    reloaded: list[str] = []

    def request_json(_query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        assert variables is not None
        reloaded.append(variables["repositoryLocationName"])
        return {"data": {"reloadRepositoryLocation": {"__typename": "WorkspaceLocationEntry"}}}

    client = DagsterClient(
        "http://dagster/graphql",
        expected_location_names=["sales-dagster", "supply-chain-dagster"],
        request_json=request_json,
    )

    client.try_reload_repository_locations()

    assert reloaded == ["sales-dagster", "supply-chain-dagster"]


def test_dagster_poll_reports_failure() -> None:
    client = DagsterClient(
        "http://dagster/graphql",
        request_json=lambda _query, _variables=None: {
            "data": {"runOrError": {"__typename": "Run", "status": "FAILURE"}}
        },
    )

    with pytest.raises(ServiceClientError, match="ended with FAILURE"):
        client.poll("sales_order_revenue_pipeline", "run-1", attempts=1, delay=0)


def test_dagster_poll_reports_each_status_change_once() -> None:
    statuses = iter(["QUEUED", "STARTED", "STARTED", "SUCCESS"])
    reported: list[str] = []
    client = DagsterClient(
        "http://dagster/graphql",
        request_json=lambda _query, _variables=None: {
            "data": {"runOrError": {"__typename": "Run", "status": next(statuses)}}
        },
    )

    client.poll("sales_order_revenue_pipeline", "run-1", attempts=4, delay=0, on_status=reported.append)

    assert reported == [
        "sales_order_revenue_pipeline: QUEUED (run-1)",
        "sales_order_revenue_pipeline: STARTED (run-1)",
        "sales_order_revenue_pipeline: SUCCESS (run-1)",
    ]


def test_dagster_poll_failure_names_the_failed_steps_error() -> None:
    def request_json(query: str, _variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "logsForRun" in query:
            events = [
                {},
                {
                    "stepKey": "crm_bronze_resources",
                    "error": {
                        "message": 'Error occurred while executing op "crm_bronze_resources":\n',
                        "cause": {"message": "AccessDenied: PutObject\n", "cause": None},
                    },
                },
            ]
            return {"data": {"logsForRun": {"events": events}}}
        return {"data": {"runOrError": {"__typename": "Run", "status": "FAILURE"}}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    expected = (
        'ended with FAILURE\n  crm_bronze_resources: Error occurred while executing op "crm_bronze_resources":'
        "\n    caused by: AccessDenied: PutObject$"
    )
    with pytest.raises(ServiceClientError, match=expected):
        client.poll("sales_order_revenue_pipeline", "run-1", attempts=1, delay=0)


_STEP_HINT = "out of memory: the Floe Job of order_revenue_pipeline on dev was OOMKilled. Raise the Floe setting."


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {"message": "Marking run run-1 as failed.\nTerminated with exit code 137: OOMKilled"},
            "Raise pipelines.order_revenue_pipeline.stages.dev.run.memory_limit_mb in lakehouse_code/jobs.yml.",
        ),
        # The step already names its own pod, so the run pod is not blamed as well.
        ({"stepKey": "crm_floe", "error": {"message": _STEP_HINT, "cause": None}}, _STEP_HINT),
    ],
)
def test_dagster_poll_failure_says_once_which_pod_ran_out_of_memory(event: dict[str, Any], expected: str) -> None:
    def request_json(query: str, _variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "logsForRun" in query:
            return {"data": {"logsForRun": {"events": [event]}}}
        return {"data": {"runOrError": {"__typename": "Run", "status": "FAILURE"}}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    with pytest.raises(ServiceClientError) as error:
        client.poll("order_revenue_pipeline", "run-1", attempts=1, delay=0, stage="dev")

    assert str(error.value).endswith(expected)
    assert str(error.value).count("out of memory") == 1


@pytest.mark.parametrize("message", ["Terminated with exit code 137: Error", "K8s job failed"])
def test_dagster_poll_does_not_infer_oom_from_an_unexplained_kill(message: str) -> None:
    def request_json(query: str, _variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "logsForRun" in query:
            return {"data": {"logsForRun": {"events": [{"message": message}]}}}
        return {"data": {"runOrError": {"__typename": "Run", "status": "FAILURE"}}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    with pytest.raises(ServiceClientError) as error:
        client.poll("sales_order_revenue_pipeline", "run-1", attempts=1, delay=0)

    assert message in str(error.value)
    assert "out of memory" not in str(error.value)


def test_dagster_poll_retries_transient_graphql_errors() -> None:
    responses: list[Exception | dict[str, Any]] = [
        DagsterTransientError("read timeout"),
        {"data": {"runOrError": {"__typename": "Run", "status": "SUCCESS"}}},
    ]

    def request_json(_query: str, _variables: dict[str, Any] | None = None) -> dict[str, Any]:
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    client = DagsterClient("http://dagster/graphql", request_json=request_json)

    client.poll("sales_order_revenue_pipeline", "run-1", attempts=2, delay=0)
    assert responses == []


def test_dagster_launch_retries_transient_failure_and_keeps_launch_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: list[Exception | dict[str, Any]] = [
        DagsterTransientError("HTTP 503"),
        {"data": {"launchRun": {"__typename": "LaunchRunSuccess", "run": {"runId": "run-1"}}}},
    ]
    calls: list[dict[str, Any]] = []

    def request_json(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "query Workspace" in query:
            return {
                "data": {
                    "workspaceOrError": {
                        "__typename": "Workspace",
                        "locationEntries": [
                            {
                                "name": "openlakeforge-dagster",
                                "locationOrLoadError": {
                                    "__typename": "RepositoryLocation",
                                    "repositories": [
                                        {
                                            "name": "__repository__",
                                            "jobs": [{"name": "sales_order_revenue_pipeline"}],
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                }
            }
        if "ExistingRun" in query:
            return {"data": {"runsOrError": {"__typename": "Runs", "results": []}}}
        calls.append(variables or {})
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(dagster_client_module, "LAUNCH_RETRY_DELAY_SECONDS", 0)
    run_id = DagsterClient("http://dagster/graphql", request_json=request_json).launch("sales_order_revenue_pipeline")
    assert run_id == "run-1"
    assert calls[0]["executionParams"]["executionMetadata"] == calls[1]["executionParams"]["executionMetadata"]
    assert calls[0]["executionParams"]["executionMetadata"]["tags"][0]["key"] == "openlakeforge/e2e-key"
    assert calls[0]["executionParams"].get("tags") is None


def test_dagster_poll_times_out_quickly_for_non_terminal_runs() -> None:
    client = DagsterClient(
        "http://dagster/graphql",
        request_json=lambda _query, _variables=None: {
            "data": {"runOrError": {"__typename": "Run", "status": "STARTED"}}
        },
    )

    with pytest.raises(ServiceClientError, match="did not finish within 1800 seconds"):
        client.poll("sales_order_revenue_pipeline", "run-1", attempts=1, delay=0)


def test_launch_and_poll_dagster_jobs_defaults_to_previous_shell_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    timeouts: list[int] = []
    received_location_names: list[str] = []

    class Client:
        def __init__(self, _url: str, *, expected_location_names: list[str], **_kwargs: object) -> None:
            self.expected_location_names = expected_location_names
            received_location_names.extend(expected_location_names)

        def launch(self, _job: str, *, tags=None, run_config=None) -> str:
            return "run-1"

        def poll(
            self, _job: str, _run_id: str, *, timeout_seconds: int, on_status=None, stage=None, failure_details=None
        ) -> None:
            timeouts.append(timeout_seconds)

    monkeypatch.delenv("DAGSTER_JOB_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(dagster_jobs, "DagsterClient", Client)
    monkeypatch.setattr(dagster_jobs, "expected_repository_location_names", lambda _cfg: ["openlakeforge-dagster"])
    monkeypatch.setattr(dagster_jobs.k8s, "http_wait", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        dagster_jobs.k8s,
        "supervised_port_forward",
        lambda *_args, **_kwargs: __import__("contextlib").nullcontext(
            SimpleNamespace(port=13000, revive=lambda: None)
        ),
    )

    local_cfg = E2EConfig(
        env="local",
        suite="full",
        namespace="lakehouse",
        kube_context="kind-openlakeforge-local",
        repo_root=tmp_path,
        distribution_root=tmp_path,
        foundation_terraform_dir=tmp_path / "foundation",
        contract_terraform_dir=tmp_path / "contract",
        inventory=E2E_INVENTORY,
        dagster_local_port=13000,
    )

    dagster_jobs.launch_and_poll_dagster_jobs(local_cfg)

    assert timeouts == [dagster_jobs.DAGSTER_JOB_TIMEOUT_SECONDS] * len(E2E_INVENTORY.job_names)
    assert received_location_names == ["openlakeforge-dagster"]


def test_dagster_launch_puts_the_requested_tags_on_the_run() -> None:
    calls: list[dict[str, Any]] = []

    def request_json(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append({"query": query, "variables": variables})
        if "query Workspace" in query:
            location = {
                "name": "openlakeforge-dagster",
                "locationOrLoadError": {
                    "__typename": "RepositoryLocation",
                    "repositories": [{"name": "__repository__", "pipelines": [{"name": "order_revenue_pipeline"}]}],
                },
            }
            return {"data": {"workspaceOrError": {"__typename": "Workspace", "locationEntries": [location]}}}
        return {"data": {"launchRun": {"__typename": "LaunchRunSuccess", "run": {"runId": "run-1"}}}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)
    client.launch("order_revenue_pipeline", tags={"openlakeforge/full_refresh": "bronze"})

    tags = calls[-1]["variables"]["executionParams"]["executionMetadata"]["tags"]
    assert {"key": "openlakeforge/full_refresh", "value": "bronze"} in tags
    assert any(tag["key"] == "openlakeforge/e2e-key" for tag in tags)


@pytest.mark.parametrize("previous", [False, True])
def test_dagster_poll_reports_kubernetes_oom_when_worker_event_is_generic(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    previous: bool,
) -> None:
    cfg = e2e_cfg(tmp_path)
    termination = {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}
    pod = {
        "metadata": {"name": "run-pod"},
        "status": {
            "containerStatuses": [
                {
                    "name": "dagster",
                    "state": {} if previous else termination,
                    "lastState": termination if previous else {},
                }
            ]
        },
    }

    def kubectl(_cfg, args, *, capture):
        assert args == ["get", "pods", "-n", cfg.namespace, "-l", "dagster/run-id=run-1", "-o", "json"]
        return json.dumps({"items": [pod]})

    monkeypatch.setattr(dagster_jobs, "kubectl", kubectl)

    def request_json(query: str, _variables=None):
        if "logsForRun" in query:
            return {"data": {"logsForRun": {"events": [{"message": "K8s job failed"}]}}}
        return {"data": {"runOrError": {"__typename": "Run", "status": "FAILURE"}}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)
    with pytest.raises(ServiceClientError, match=r"(?s)run-pod.*OOMKilled.*out of memory.*the run pod of job was"):
        client.poll(
            "job", "run-1", attempts=1, failure_details=lambda run: dagster_jobs.run_pod_failure_details(cfg, run)
        )


@pytest.mark.parametrize("error", [E2EError("forbidden"), None])
def test_run_pod_diagnostics_preserve_failure_if_pods_are_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error: E2EError | None,
) -> None:
    def kubectl(*_args, **_kwargs):
        if error is not None:
            raise error
        return '{"items": []}'

    monkeypatch.setattr(dagster_jobs, "kubectl", kubectl)
    assert dagster_jobs.run_pod_failure_details(e2e_cfg(tmp_path), "gone-run") == ""


def test_dagster_launch_sends_the_run_config() -> None:
    calls: list[dict[str, Any]] = []

    def request_json(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        calls.append(variables or {})
        return {"data": {"launchRun": {"__typename": "LaunchRunSuccess", "run": {"runId": "run-1"}}}}

    client = DagsterClient("http://dagster/graphql", request_json=request_json)
    run_config = {"ops": {"maintain_iceberg": {"config": {"dry_run": True}}}}
    client.launch("iceberg_maintenance", repository=("loc", "__repository__"), run_config=run_config)
    client.launch("iceberg_maintenance", repository=("loc", "__repository__"))

    assert [call["executionParams"]["runConfigData"] for call in calls] == [run_config, {}]


def _dead_then_alive_session(route_url: str, failures: int, error: Exception | None = None):
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    refused = requests.ConnectionError(
        MaxRetryError(None, "/graphql", NewConnectionError(None, "[Errno 111] Connection refused"))  # type: ignore[arg-type]  # urllib3 pool unused
    )

    class Session:
        def __init__(self) -> None:
            self.calls = 0

        def post(self, *_args: object, **_kwargs: object) -> Any:
            self.calls += 1
            if self.calls <= failures:
                raise error or refused
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"ok": True}})

    return Session()


def test_graphql_transport_revives_a_dead_forward_and_retries_the_request() -> None:
    from olf.infra import access

    revived: list[int] = []
    session = _dead_then_alive_session("http://127.0.0.1:13000", failures=1)
    route = access.Route("http://127.0.0.1:13000", revive=lambda: revived.append(session.calls))
    object.__setattr__(route, "session", lambda: session)

    assert dagster.graphql_over(route)("{ ok }", None) == {"data": {"ok": True}}
    assert revived == [1]
    assert session.calls == 2


def test_graphql_transport_surfaces_a_forward_that_cannot_be_revived() -> None:
    from olf.infra import access

    def revive() -> None:
        raise E2EError("port-forward could not be re-established")

    session = _dead_then_alive_session("http://127.0.0.1:13000", failures=5)
    route = access.Route("http://127.0.0.1:13000", revive=revive)
    object.__setattr__(route, "session", lambda: session)

    with pytest.raises(E2EError, match="could not be re-established"):
        dagster.graphql_over(route)("{ ok }", None)


def test_graphql_transport_without_a_forward_reports_the_refusal_as_transient() -> None:
    from olf.infra import access

    session = _dead_then_alive_session("https://dagster.olf.localhost", failures=5)
    route = access.Route("https://dagster.olf.localhost")
    object.__setattr__(route, "session", lambda: session)

    with pytest.raises(DagsterTransientError, match="Connection refused"):
        dagster.graphql_over(route)("{ ok }", None)


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError(ConnectionResetError("Connection reset by peer")),
        requests.ConnectionError(
            ProtocolError("Connection aborted.", RemoteDisconnected("Remote end closed connection without response"))
        ),
    ],
    ids=["reset", "remote-disconnected"],
)
def test_graphql_transport_never_replays_a_request_the_server_may_have_received(error: Exception) -> None:
    from olf.infra import access

    revived: list[bool] = []
    session = _dead_then_alive_session("http://127.0.0.1:13000", failures=5, error=error)
    route = access.Route("http://127.0.0.1:13000", revive=lambda: revived.append(True))
    object.__setattr__(route, "session", lambda: session)

    with pytest.raises(DagsterTransientError):
        dagster.graphql_over(route)("mutation { launchPipelineExecution }", None)

    assert revived == [True]  # relaunched for the next request, never replayed
    assert session.calls == 1


_RESET = requests.ConnectionError(
    ProtocolError("Connection aborted.", RemoteDisconnected("Remote end closed connection without response"))
)


def test_graphql_transport_replays_a_query_once_after_a_reset_on_a_reused_connection() -> None:
    from olf.infra import access

    revived: list[bool] = []
    session = _dead_then_alive_session("http://127.0.0.1:13000", failures=1, error=_RESET)
    route = access.Route("http://127.0.0.1:13000", revive=lambda: revived.append(True))
    object.__setattr__(route, "session", lambda: session)

    assert dagster.graphql_over(route)("query Runs { runs }", None) == {"data": {"ok": True}}
    assert session.calls == 2
    assert revived == []


def test_graphql_transport_surfaces_a_second_consecutive_reset_of_a_query() -> None:
    from olf.infra import access

    session = _dead_then_alive_session("http://127.0.0.1:13000", failures=5, error=_RESET)
    route = access.Route("http://127.0.0.1:13000")
    object.__setattr__(route, "session", lambda: session)

    with pytest.raises(DagsterTransientError, match="Remote end closed"):
        dagster.graphql_over(route)("{ ok }", None)

    assert session.calls == 2


@pytest.mark.parametrize(
    ("document", "reads"),
    [
        ("{ ok }", True),
        ("query Runs { runs }", True),
        ("# who asked\nquery Runs { runs }", True),
        ("mutation Launch { launchPipelineExecution }", False),
        ("# a note\nmutation { launchPipelineExecution }", False),
        ("subscription Logs { logs }", False),
        ("", False),
    ],
)
def test_only_a_document_that_reads_is_replayable(document: str, reads: bool) -> None:
    assert dagster._is_query(document) is reads


def test_launching_several_products_starts_the_one_another_reads_from_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from contextlib import nullcontext

    from conftest import write_two_product_fixture
    from openlakeforge_core import load_lakehouse_inventory

    write_two_product_fixture(tmp_path)
    models = tmp_path / "lakehouse_code" / "gold" / "models"
    (models / "widgets_beta").mkdir(parents=True)
    (models / "widgets_alpha").mkdir(parents=True)
    (models / "widgets_beta" / "dim_widget.sql").write_text("select 1 as id", encoding="utf-8")
    (models / "widgets_beta" / "schema.yml").write_text(
        "version: 2\nmodels:\n  - name: dim_widget\n    access: public\n", encoding="utf-8"
    )
    # widgets_alpha is declared first, yet reads widgets_beta.
    (models / "widgets_alpha" / "mart.sql").write_text("select * from {{ ref('dim_widget') }}", encoding="utf-8")
    launched: list[str] = []
    monkeypatch.setattr(dagster_jobs, "dagster_client", lambda _cfg: nullcontext(object()))
    monkeypatch.setattr(dagster_jobs, "launch_and_poll", lambda _cfg, _client, job, **_kw: launched.append(job))
    cfg = SimpleNamespace(inventory=load_lakehouse_inventory(tmp_path / "lakehouse_code"))

    dagster_jobs.launch_and_poll_dagster_jobs(cfg)  # type: ignore[arg-type]

    assert launched == ["widgets_beta_pipeline", "widgets_alpha_pipeline"]


_TIMEOUT = requests.ReadTimeout("Read timed out. (read timeout=30)")


def test_graphql_transport_relaunches_a_forward_that_times_out_and_retries_the_query() -> None:
    from olf.infra import access

    revived: list[int] = []
    session = _dead_then_alive_session("http://127.0.0.1:13000", failures=1, error=_TIMEOUT)
    route = access.Route("http://127.0.0.1:13000", revive=lambda: revived.append(session.calls))
    object.__setattr__(route, "session", lambda: session)

    assert dagster.graphql_over(route)("query Runs { runs }", None) == {"data": {"ok": True}}
    assert revived == [1]
    assert session.calls == 2


def test_graphql_transport_relaunches_after_a_timed_out_mutation_but_never_replays_it() -> None:
    from olf.infra import access

    revived: list[bool] = []
    session = _dead_then_alive_session("http://127.0.0.1:13000", failures=5, error=_TIMEOUT)
    route = access.Route("http://127.0.0.1:13000", revive=lambda: revived.append(True))
    object.__setattr__(route, "session", lambda: session)

    with pytest.raises(DagsterTransientError, match="timed out"):
        dagster.graphql_over(route)("mutation { launchPipelineExecution }", None)

    assert revived == [True]
    assert session.calls == 1


def test_graphql_transport_without_a_forward_does_not_retry_a_timeout() -> None:
    from olf.infra import access

    session = _dead_then_alive_session("https://dagster.olf.localhost", failures=5, error=_TIMEOUT)
    route = access.Route("https://dagster.olf.localhost")
    object.__setattr__(route, "session", lambda: session)

    with pytest.raises(DagsterTransientError):
        dagster.graphql_over(route)("query Runs { runs }", None)
    assert session.calls == 1


class _FlakyForward:
    """A Dagster route over a real `PortForwardHandle`, whose forward has just died.

    `relaunches` says how each relaunch goes: "up", "exits" (kubectl gives up before it binds the port) or "hangs"
    (kubectl never binds it). `first_error` is how the first request fails; later ones are refused while down.
    """

    def __init__(self, tmp_path: Path, relaunches: list[str], first_error: Exception | None = None) -> None:
        from olf.infra import access, k8s

        self.sent: list[str] = []
        self._first_error = first_error
        self._log = tmp_path / "pf.log"
        self._outcomes = iter(["up", *relaunches])
        self.launches = 0
        handle = k8s.PortForwardHandle(self._launch, k8s._free_local_port(), str(self._log), label="olf-dev/dagster")
        self._port = handle.port
        self._up = False
        self.route = access.Route(f"http://127.0.0.1:{handle.port}", revive=lambda: handle.revive(force=True))
        object.__setattr__(self.route, "session", lambda: self)

    def _launch(self) -> Any:
        outcome = next(self._outcomes)
        self.launches += 1
        self._up = outcome == "up"
        bound = f"Forwarding from 127.0.0.1:{getattr(self, '_port', 0)} -> 80\n"
        self._log.write_text(bound if self._up else "error: dial tcp: connect: network is unreachable\n")
        process = Mock()
        process.poll.return_value = 1 if outcome == "exits" else None
        return process

    def post(self, _url: str, *, json: dict[str, Any], **_kwargs: object) -> Any:
        self.sent.append(json["query"])
        if self._first_error is not None:
            error, self._first_error = self._first_error, None
            raise error
        if not self._up:
            raise requests.ConnectionError(ConnectionRefusedError(111, "Connection refused"))
        answer = {"data": {"runOrError": {"__typename": "Run", "status": "SUCCESS"}}}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: answer)

    def client(self) -> DagsterClient:
        return DagsterClient("http://dagster/graphql", request_json=dagster.graphql_over(self.route))


@pytest.mark.parametrize("failure", ["exits", "hangs"])
def test_a_poll_carries_on_after_relaunches_of_the_forward_that_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    monkeypatch.setattr("olf.infra.k8s.PORT_FORWARD_READY_TIMEOUT_SECONDS", 0)
    forward = _FlakyForward(tmp_path, [failure, failure, "up"])

    forward.client().poll("sales_order_revenue_pipeline", "run-1", attempts=3, delay=0)

    assert forward.launches == 1 + 3


def test_a_poll_gives_up_with_the_clear_error_after_three_failed_relaunches_in_a_row(tmp_path: Path) -> None:
    from olf.infra import k8s

    forward = _FlakyForward(tmp_path, ["exits"] * 4)

    with pytest.raises(k8s.KubectlError, match=r"(?s)died again after 3.*network is unreachable"):
        forward.client().poll("sales_order_revenue_pipeline", "run-1", attempts=10, delay=0)

    assert forward.launches == 1 + k8s.PORT_FORWARD_MAX_REVIVALS


@pytest.mark.parametrize("error", [None, _RESET, _TIMEOUT], ids=["refused", "reset", "timeout"])
def test_a_mutation_is_not_sent_again_when_the_relaunch_fails(tmp_path: Path, error: Exception | None) -> None:
    forward = _FlakyForward(tmp_path, ["exits"], first_error=error)

    with pytest.raises(DagsterTransientError):
        dagster.graphql_over(forward.route)("mutation { launchPipelineExecution }", None)

    assert len(forward.sent) == 1


def test_graphql_transport_never_sends_a_mutation_on_a_used_connection() -> None:
    from olf.infra import access

    class StaleOnReuse:
        used = False

        def post(self, *_args: object, **_kwargs: object) -> Any:
            if self.used:
                raise _RESET
            self.used = True
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"ok": True}})

    route = access.Route("http://127.0.0.1:13000")
    object.__setattr__(route, "session", StaleOnReuse)
    send = dagster.graphql_over(route)

    send("{ ok }", None)

    assert send("mutation { startSchedule }", None) == {"data": {"ok": True}}
