import json
from pathlib import Path

import pytest
import yaml

from olf.infra.openmetadata._ingestion import ingestion_cronjob, ingestion_job

REPO_ROOT = Path(__file__).resolve().parents[4]

# An explicit environ replaces os.environ, so the repo-root pin conftest sets would not reach
# `config.distribution_root`, which then falls back to the working directory.
BASE = {
    "OPENLAKEFORGE_REPO_ROOT": str(REPO_ROOT),
    "OPENLAKEFORGE_QUERY_TRINO_HOST": "trino.olf-system",
    "OPENLAKEFORGE_QUERY_TRINO_PORT": "8080",
    "OPENLAKEFORGE_CATALOG_NAME": "lakehouse_dev",
    "OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_SECRET_NAME": "openmetadata-ingestion-bot",
    "OPENLAKEFORGE_GOVERNANCE_INGESTION_BOT_JWT_KEY": "OPENMETADATA_INGESTION_BOT_JWT",
}


def _build(environ):
    job = ingestion_job(
        environ, image="ingestion@sha256:abc", namespace="olf-system", service="polaris", om_api="http://om:8585/api"
    )
    pod = job["spec"]["template"]["spec"]
    env = {e["name"]: e for e in pod["containers"][0]["env"]}
    return job, pod, yaml.safe_load(env["OM_WORKFLOW"]["value"]), env


def test_on_glue_the_crawl_reaches_trino_over_plain_http_with_no_ca_and_no_password():
    job, pod, workflow, env = _build(BASE)
    connection = workflow["source"]["serviceConnection"]["config"]
    assert connection["hostPort"] == "trino.olf-system:8080"
    assert "connectionArguments" not in connection
    assert "authType" not in connection
    assert "TRINO_PASSWORD" not in env
    assert "volumes" not in pod
    assert pod["containers"][0]["image"] == "ingestion@sha256:abc"


def test_the_crawl_pod_is_restricted_as_the_image_user():
    _, pod, _, _ = _build(BASE)
    container = pod["containers"][0]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == pod["securityContext"]["runAsGroup"] == 1000
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}


def test_bot_token_is_a_secret_reference_never_a_value():
    job, _, workflow, env = _build(BASE)
    assert env["OM_BOT_JWT"]["valueFrom"]["secretKeyRef"] == {
        "name": "openmetadata-ingestion-bot",
        "key": "OPENMETADATA_INGESTION_BOT_JWT",
    }
    assert "value" not in env["OM_BOT_JWT"]
    assert workflow["source"]["sourceConfig"]["config"]["databaseFilterPattern"] == {"includes": ["^lakehouse_dev$"]}
    assert "eyJ" not in json.dumps(job)


def test_hourly_refresh_runs_the_same_pod_as_the_job():
    job, _, _, _ = _build(BASE)
    cron = ingestion_cronjob(job, catalog="lakehouse_dev")
    assert cron["kind"] == "CronJob"
    assert cron["metadata"]["name"] == "openmetadata-trino-ingestion-lakehouse-dev"
    assert cron["spec"]["schedule"] == "0 * * * *"
    assert cron["spec"]["jobTemplate"]["spec"] == job["spec"]
    assert job["spec"]["template"]["metadata"]["labels"] == {"openlakeforge.io/job": "openmetadata-trino-ingestion"}


def test_the_job_and_the_hourly_refresh_both_let_trino_comments_refresh_descriptions():
    job, _, workflow, _ = _build(BASE)
    cron = ingestion_cronjob(job, catalog="lakehouse_dev")
    cron_env = {e["name"]: e for e in cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]}

    assert workflow["source"]["sourceConfig"]["config"]["overrideMetadata"] is True
    cron_workflow = yaml.safe_load(cron_env["OM_WORKFLOW"]["value"])
    assert cron_workflow["source"]["sourceConfig"]["config"]["overrideMetadata"] is True


def test_nothing_triggers_the_pipeline_client_pipeline_any_more():
    module = REPO_ROOT / "infra/terraform/modules/governance/openmetadata"
    assert not (module / "refresh.tf").exists()


def test_each_stage_is_crawled_against_its_own_coordinator_and_catalog():
    prod = {
        **BASE,
        "OPENLAKEFORGE_QUERY_TRINO_HOST": "trino-prod.olf-prod",
        "OPENLAKEFORGE_CATALOG_NAME": "lakehouse_prod",
    }

    sources = [_build(environ)[2]["source"] for environ in (BASE, prod)]

    assert [s["serviceConnection"]["config"]["hostPort"] for s in sources] == [
        "trino.olf-system:8080",
        "trino-prod.olf-prod:8080",
    ]
    assert [s["sourceConfig"]["config"]["databaseFilterPattern"] for s in sources] == [
        {"includes": ["^lakehouse_dev$"]},
        {"includes": ["^lakehouse_prod$"]},
    ]
    assert {s["serviceName"] for s in sources} == {"polaris"}


def test_the_crawl_runs_beside_the_stage_coordinator_and_addresses_openmetadata_by_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from olf.infra import k8s
    from olf.infra.openmetadata import _ingestion

    applied: list[dict] = []
    monkeypatch.setattr(k8s, "apply_manifest", lambda manifest, **_: applied.append(manifest))
    monkeypatch.setattr(k8s, "run_job", lambda job, **_: applied.append(job))
    environ = {**BASE, "OPENLAKEFORGE_QUERY_TRINO_HOST": "trino.olf-dev"}

    _ingestion.run_trino_ingestion(environ, namespace="olf-system", service="polaris")

    cronjob, job = applied
    assert (cronjob["metadata"]["namespace"], job["metadata"]["namespace"]) == ("olf-dev", "olf-dev")
    workflow = yaml.safe_load(job["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"])
    assert (
        workflow["workflowConfig"]["openMetadataServerConfig"]["hostPort"] == "http://openmetadata.olf-system:8585/api"
    )


POLARIS = {
    **BASE,
    "OPENLAKEFORGE_CATALOG_REST_URI": "http://polaris.olf-system:8181/api/catalog",
    "OPENLAKEFORGE_CATALOG_TOKEN_URI": "http://polaris.olf-system:8181/api/catalog/v1/oauth/tokens",
    "OPENLAKEFORGE_CATALOG_OAUTH_SCOPE": "PRINCIPAL_ROLE:ALL",
}


def test_the_polaris_token_is_minted_in_the_pod_and_never_stored():
    job, pod, workflow, env = _build(POLARIS)
    container = pod["containers"][0]

    assert workflow["source"]["serviceConnection"]["config"]["connectionOptions"] == {
        "uri": "http://polaris.olf-system:8181/api/catalog",
        "catalog": "lakehouse_dev",
        "token": "__POLARIS_TOKEN__",
    }
    assert 'POLARIS_JWT=$(python -c "$OM_POLARIS_MINT")' in container["command"][2]
    assert "s|__POLARIS_TOKEN__|$POLARIS_JWT|" in container["command"][2]
    assert {n: e["valueFrom"]["secretKeyRef"] for n, e in env.items() if n.startswith("POLARIS_CLIENT")} == {
        "POLARIS_CLIENT_ID": {"name": "polaris-om-creds", "key": "POLARIS_OM_CLIENT_ID"},
        "POLARIS_CLIENT_SECRET": {"name": "polaris-om-creds", "key": "POLARIS_OM_CLIENT_SECRET"},
    }
    assert "eyJ" not in json.dumps(job)


def test_a_polaris_stage_is_crawled_without_trino_by_the_source_the_pod_writes():
    _, pod, workflow, env = _build(POLARIS)
    source = workflow["source"]

    assert source["serviceName"] == "polaris"
    assert source["serviceConnection"]["config"]["sourcePythonClass"] == "polaris_source.PolarisSource"
    assert "trino" not in json.dumps(workflow).lower()
    assert "class PolarisSource(" in env["OM_POLARIS_SOURCE"]["value"]
    assert '"$OM_POLARIS_SOURCE" > /tmp/polaris_source.py' in pod["containers"][0]["command"][2]
    assert env["PYTHONPATH"]["value"] == "/tmp"


def test_one_table_polaris_cannot_read_fails_the_polaris_crawl():
    assert _build(POLARIS)[2]["workflowConfig"]["successThreshold"] == 100
    assert "successThreshold" not in _build(BASE)[2]["workflowConfig"]


def test_without_a_polaris_contract_the_crawl_mints_nothing():
    _, pod, workflow, env = _build(BASE)

    assert "connectionArguments" not in workflow["source"]["serviceConnection"]["config"]
    assert "POLARIS" not in pod["containers"][0]["command"][2]
    assert "POLARIS_CLIENT_ID" not in env
    assert "OM_POLARIS_SOURCE" not in env


def test_the_workflow_reads_no_rows():
    workflow = _build(POLARIS)[2]
    text = json.dumps(workflow).lower()

    assert set(workflow) == {"source", "sink", "workflowConfig"}  # no processor: no profiler, sampler or DQ
    for feature in ("profiler", "sample", "extractjsonschema", "usage", "dataquality", "testsuite"):
        assert feature not in text


def test_the_polaris_secret_is_copied_into_the_crawl_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    from olf.infra import k8s
    from olf.infra.openmetadata import _ingestion

    written: list[tuple] = []
    monkeypatch.setattr(k8s, "secret_data", lambda *a, **k: {"POLARIS_OM_CLIENT_ID": base64.b64encode(b"id").decode()})
    monkeypatch.setattr(k8s, "delete_secret", lambda *a, **k: None)
    monkeypatch.setattr(k8s, "write_secret", lambda name, ns, data, **k: written.append((name, ns, data)))
    monkeypatch.setattr(k8s, "apply_manifest", lambda *a, **k: None)
    monkeypatch.setattr(k8s, "run_job", lambda *a, **k: None)

    _ingestion.run_trino_ingestion(
        {**POLARIS, "OPENLAKEFORGE_QUERY_TRINO_HOST": "trino.olf-dev"}, namespace="olf-system", service="polaris"
    )

    assert written == [("polaris-om-creds", "olf-dev", {"POLARIS_OM_CLIENT_ID": "id"})]


def test_the_image_pin_is_read_from_the_repository_whatever_the_working_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from olf.infra import k8s
    from olf.infra.openmetadata import _ingestion

    jobs: list[dict] = []
    monkeypatch.setattr(k8s, "apply_manifest", lambda *a, **k: None)
    monkeypatch.setattr(k8s, "run_job", lambda job, **_: jobs.append(job))
    monkeypatch.chdir(tmp_path)

    _ingestion.run_trino_ingestion(BASE, namespace="olf-system", service="polaris")

    catalog = yaml.safe_load((REPO_ROOT / "release/component-catalog.yaml").read_text())
    image = jobs[0]["spec"]["template"]["spec"]["containers"][0]["image"]
    assert image == catalog["components"]["images"]["openmetadata_ingestion"]


def test_the_live_check_names_a_crawl_cronjob_whose_workflow_lacks_the_flag():
    from olf.infra.e2e._assertions import crawl_workflows_without_override

    job, _, _, _ = _build(BASE)
    good = ingestion_cronjob(job, catalog="lakehouse_dev")
    stale = json.loads(json.dumps(good))
    stale["metadata"]["name"] = "stale"
    env = stale["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"]
    workflow = next(e for e in env if e["name"] == "OM_WORKFLOW")
    parsed = yaml.safe_load(workflow["value"])
    del parsed["source"]["sourceConfig"]["config"]["overrideMetadata"]
    workflow["value"] = yaml.safe_dump(parsed)

    assert crawl_workflows_without_override({"items": [good, stale]}) == ["stale"]


def _run_mint(monkeypatch: pytest.MonkeyPatch, outcomes: list, calls: list[int]) -> None:
    import io
    import time
    import urllib.request

    from olf.infra.openmetadata._ingestion import _MINT

    def urlopen(*_args, **_kwargs):
        calls.append(1)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]  # the last outcome repeats
        if isinstance(outcome, Exception):
            raise outcome
        return io.BytesIO(outcome)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    for key in ("POLARIS_CLIENT_ID", "POLARIS_CLIENT_SECRET", "POLARIS_SCOPE", "POLARIS_TOKEN_URI"):
        monkeypatch.setenv(key, "x")
    exec(_MINT, {})


def test_the_mint_retries_a_refused_connection_and_nothing_else(monkeypatch, capsys) -> None:
    import urllib.error

    refused = urllib.error.URLError(ConnectionRefusedError(111, "refused"))
    unauthorized = urllib.error.HTTPError("http://p", 401, "no", None, None)  # type: ignore[arg-type]
    token = b'{"access_token": "tok"}'

    calls: list[int] = []
    _run_mint(monkeypatch, [refused, refused, token], calls)
    assert (len(calls), capsys.readouterr().out) == (3, "tok\n")

    calls = []
    with pytest.raises(urllib.error.HTTPError):
        _run_mint(monkeypatch, [unauthorized, token], calls)
    assert (len(calls), capsys.readouterr().out) == (1, "")

    calls = []
    with pytest.raises(urllib.error.URLError):
        _run_mint(monkeypatch, [refused], calls)
    assert (len(calls), capsys.readouterr().out) == (10, "")
