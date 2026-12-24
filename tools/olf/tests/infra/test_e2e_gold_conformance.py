from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml
from botocore.exceptions import ClientError
from openlakeforge_core.job_profiles import JobResources, JobSize, SizeCatalog
from openlakeforge_runtime import s3_artifacts

from olf.infra.e2e import _gold_conformance as conformance
from olf.infra.e2e import _gold_conformance_pod as pod_script

REPO = Path(__file__).resolve().parents[4]


def read_back(evolved: bool) -> tuple[list[list[str]], list[dict]]:
    """What a faithful PyIceberg read of the model gives."""
    columns = [[name, conformance.COLUMNS[source][0]] for name, source in conformance.SHAPES[evolved]]
    rows = [{name: row[source] for name, source in conformance.SHAPES[evolved]} for row in conformance.SOURCE_ROWS]
    return columns, copy.deepcopy(rows)


def test_a_faithful_read_has_no_differences_before_and_after_the_change() -> None:
    for evolved in (False, True):
        assert conformance.differences("iceberg", evolved, *read_back(evolved)) == []


def test_the_change_drops_adds_and_widens() -> None:
    before, after = (dict(read_back(evolved)[0]) for evolved in (False, True))
    assert set(before) - set(after) == {"c_boolean"}
    assert set(after) - set(before) == {"c_added"}
    assert (before["c_int"], after["c_int"]) == ("int", "long")


def test_each_clients_rendering_of_a_value_reads_the_same() -> None:
    names = {name: conformance.COLUMNS[source][1] for name, source in conformance.SHAPES[False]}
    _, rows = read_back(False)
    for row in rows:
        if row["c_struct"] is not None:
            row["c_struct"] = list(row["c_struct"].values())  # Trino's row
            row["c_map"] = [list(pair) for pair in row["c_map"].items()]  # Arrow's map
    rows[0]["c_timestamptz"] = "2026-03-29T02:30:00.123456+02:00"

    assert conformance.differences("trino", False, list(names.items()), rows) == []


def test_a_changed_value_is_reported_with_its_row_and_column() -> None:
    columns, rows = read_back(False)
    rows[1]["c_timestamp"] = "1969-07-20T20:17:40"  # microseconds lost
    rows[2]["c_list"] = []  # a null list read as an empty one

    found = conformance.differences("iceberg", False, columns, rows)

    assert [line.split(":")[0] for line in found] == ["id 2 c_timestamp", "id 3 c_list"]


def test_a_changed_type_or_a_lost_row_is_reported() -> None:
    columns, rows = read_back(False)
    assert "rows" in conformance.differences("iceberg", False, columns, rows[:2])[0]
    columns[-1][1] = "list<struct<key:string,value:int>>"
    assert "c_map" in conformance.differences("iceberg", False, columns, rows)[0]


def test_the_mini_project_builds_by_gold_projects_rules() -> None:
    real = yaml.safe_load((REPO / "lakehouse_code/gold/dbt_project.yml").read_text(encoding="utf-8"))["models"]["gold"]
    mini = yaml.safe_load(pod_script.DBT_PROJECT)["models"]["gold"]

    assert mini == {key: real[key] for key in mini}


def deployment(*env: dict) -> dict:
    container = {
        "name": "user-code",
        "image": "registry/project-code@sha256:abc",
        "env": list(env),
        "envFrom": [{"secretRef": {"name": "storage"}}],
        "resources": {"requests": {"memory": "384Mi"}},
        "ports": [{"containerPort": 3030}],
        "readinessProbe": {"exec": {"command": ["true"]}},
    }
    spec = {"serviceAccountName": "dagster", "containers": [container]}
    labels = {"app.kubernetes.io/name": "dagster-user-deployments"}
    return {"spec": {"template": {"metadata": {"labels": labels}, "spec": spec}}}


def test_the_build_pod_has_the_code_servers_identity_and_a_dbt_steps_memory() -> None:
    step = JobResources(cpu="500m", memory_mb=1024, memory_limit_mb=6144)
    other = JobResources(cpu="1", memory_mb=1, memory_limit_mb=2)
    sizes = SizeCatalog("small", {"small": JobSize(run=other, floe=other, dbt=step)})

    pod = conformance.pod_manifest(deployment({"name": "OPENLAKEFORGE_JOB_SIZES", "value": sizes.to_json()}), name="p")

    container = pod["spec"]["containers"][0]
    assert container["image"] == "registry/project-code@sha256:abc"
    assert container["envFrom"] == [{"secretRef": {"name": "storage"}}]
    assert pod["spec"]["serviceAccountName"] == "dagster"
    assert container["resources"]["limits"]["memory"] == "6144Mi"
    assert "readinessProbe" not in container and "ports" not in container
    # The NetworkPolicies select run and step pods by this label; the code server's would mistake it for one.
    assert pod["metadata"]["labels"] == {"app.kubernetes.io/component": "run_worker"}


def test_the_build_pod_runs_dbt_ol_only_where_lineage_has_somewhere_to_go() -> None:
    def executable(*env: dict) -> str:
        pod = conformance.pod_manifest(deployment(*env), name="p")
        return next(
            e["value"] for e in pod["spec"]["containers"][0]["env"] if e["name"] == "OPENLAKEFORGE_DBT_EXECUTABLE"
        )

    assert executable() == "dbt"
    assert executable({"name": "OPENLINEAGE_URL", "value": "http://openmetadata"}) == "dbt-ol"


def reads(*states: tuple[float, list | None], reader: str = "iceberg") -> list[dict]:
    return [{"reader": reader, "at": at, "state": state} for at, state in states]


OLD, NEW = [10, 1, 1], [10, 2, 2]


def test_readers_that_only_see_the_old_or_the_new_version_pass() -> None:
    seen = reads((1.0, OLD), (5.0, NEW)) + reads((2.0, OLD), reader="trino")

    assert conformance.reader_problems(seen, ["iceberg", "trino"], [OLD, NEW], began=0, end=3) == []
    assert conformance.reader_problems(reads((1.0, None)), ["iceberg"], [None, NEW], began=0, end=3) == []


@pytest.mark.parametrize("partial", [[0, None, None], [4, 2, 2], [20, 1, 2], None])
def test_an_empty_partial_mixed_or_missing_table_is_reported(partial: list | None) -> None:
    found = conformance.reader_problems(reads((1.0, OLD), (2.0, partial)), ["iceberg"], [OLD, NEW], began=0, end=3)

    assert len(found) == 1 and str(partial) in found[0]


def test_a_reader_that_read_nothing_before_the_kill_is_reported() -> None:
    seen = reads((5.0, OLD)) + [{"reader": "iceberg", "at": 1.0, "error": "refused"}]

    found = conformance.reader_problems(seen, ["iceberg"], [OLD, NEW], began=0, end=3)

    assert "read nothing" in found[0] and "refused" in found[0]


class FakeCatalog:
    def __init__(self, location: str) -> None:
        self._location = location

    def list_tables(self, _namespace: str) -> list[str]:
        return ["source_rows"]

    def load_table(self, _name: str) -> FakeCatalog:
        return self

    def location(self) -> str:
        return self._location


def test_cleanup_only_ever_deletes_under_the_scratch_namespace() -> None:
    scratch = pod_script.namespace()

    assert pod_script._folder(FakeCatalog(f"s3://gold/{scratch}/source_rows")) == ("gold", f"{scratch}/")
    with pytest.raises(SystemExit):
        pod_script._folder(FakeCatalog("s3://gold/customers/source_rows"))


@pytest.mark.parametrize("code", ["AccessDenied", "InternalError"])
def test_a_key_that_may_not_list_uploads_still_lists_the_files(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    class Client:
        def get_paginator(self, _name: str) -> Client:
            return self

        def paginate(self, **_kwargs: str) -> list[dict]:
            return [{"Contents": [{"Key": "ns/built/data/a.parquet"}, {"Key": "ns/built/metadata/v1.json"}]}]

        def list_multipart_uploads(self, **_kwargs: str) -> dict:
            raise ClientError({"Error": {"Code": code}}, "ListMultipartUploads")

    monkeypatch.setattr(s3_artifacts, "s3_client", Client)

    if code == "AccessDenied":
        assert pod_script._data_files("gold", "ns/") == {"ns/built/data/a.parquet": None}
    else:
        with pytest.raises(ClientError):
            pod_script._data_files("gold", "ns/")
