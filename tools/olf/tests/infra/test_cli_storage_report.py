from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from typer.testing import CliRunner

from olf.cli import app
from olf.infra import dagster_jobs
from olf.infra.e2e import _storage_report
from olf.infra.e2e._shell import E2EError

runner = CliRunner()
ROOT = Path(__file__).resolve().parents[4]
MIB = 1024 * 1024
_CONTRACT = {
    "OPENLAKEFORGE_STORAGE_BRONZE_BUCKET": "dev-bronze",
    "OPENLAKEFORGE_STORAGE_SILVER_BUCKET": "dev-silver",
    "OPENLAKEFORGE_STORAGE_GOLD_BUCKET": "dev-gold",
    "OPENLAKEFORGE_OPS_BUCKET_NAME": "ops",
}


class Store:
    """An object store that lists two entries a page, as a real one lists a thousand."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, int]] = {}
        self.uploads: dict[str, list[str]] = {}
        self.refused: set[str] = set()
        self.upload_errors: dict[str, str] = {}

    def get_paginator(self, operation: str) -> Any:
        store = self

        class Paginator:
            def paginate(self, *, Bucket: str, Prefix: str) -> Any:
                if Bucket in store.refused:
                    raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, operation)
                if operation == "list_multipart_uploads":
                    if code := store.upload_errors.get(Bucket):
                        raise ClientError({"Error": {"Code": code, "Message": "no"}}, operation)
                    assert Bucket != "ops", "the stage identity may not list the shared bucket's uploads"
                    field, entries = "Uploads", [{"Key": key} for key in store.uploads.get(Bucket, [])]
                else:
                    held = store.objects.get(Bucket, {})
                    field = "Contents"
                    entries = [{"Key": key, "Size": size} for key, size in held.items() if key.startswith(Prefix)]
                # Lazy, as botocore is: an error surfaces on the first page read, not on `paginate`.
                if not entries:
                    yield {}
                yield from ({field: entries[i : i + 2]} for i in range(0, len(entries), 2))

        return Paginator()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    """The stage's pod runs the script olf sends it, against this store."""
    fake = Store()
    monkeypatch.setattr("openlakeforge_runtime.s3_artifacts.s3_client", lambda: fake)

    def in_pod(_cfg: object, script: str, *args: str) -> tuple[str, str]:
        output = io.StringIO()
        with monkeypatch.context() as patched, contextlib.redirect_stdout(output):
            patched.setattr(sys, "argv", ["-c", *args])
            print("a log line from the pod")
            exec(compile(script, "<pod>", "exec"), {"__name__": "__main__"})
        return "code-server-0", output.getvalue()

    monkeypatch.setattr(dagster_jobs, "in_user_code_pod", in_pod)
    return fake


def _profile(tmp_path: Path, provider: str, extra: str = "") -> Path:
    shutil.copytree(ROOT / "lakehouse_code", tmp_path / "lakehouse_code")
    profile = tmp_path / "openlakeforge.yaml"
    profile.write_text(
        f"apiVersion: openlakeforge.io/v1beta1\nkind: DeploymentProfile\nmetadata:\n  name: report-test\n"
        f"spec:\n  provider:\n    type: {provider}\n{extra}  preset: slim\n  stages:\n    dev:\n      enabled: true\n",
        encoding="utf-8",
    )
    return profile


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("olf.common.contract_state.load_provider_contracts", lambda *_a, **_k: None)
    monkeypatch.setattr("olf.infra.contracts.build_contract_env", lambda *_a, **_k: (dict(_CONTRACT), []))
    monkeypatch.setattr("olf.infra.e2e._runner.prepare_kube_context", lambda _cfg, _kubeconfig: None)
    return _profile(tmp_path, "local")


def _report(project: Path, *args: str) -> Any:
    return runner.invoke(app, ["infra", "storage", "report", "-f", str(project), *args])


def test_every_page_is_counted_and_each_size_sits_in_its_range(project: Path, store: Store) -> None:
    sizes = [0, MIB - 1, MIB, 16 * MIB - 1, 16 * MIB, 128 * MIB - 1, 128 * MIB]
    store.objects["dev-silver"] = {f"t/{i}": size for i, size in enumerate(sizes)}
    store.uploads["dev-silver"] = ["a", "b", "c"]

    result = _report(project, "--json")

    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["stage"] == "dev"
    silver = report["layers"][1]
    assert silver == {
        "layer": "silver",
        "bucket": "dev-silver",
        "prefix": "",
        "bytes": sum(sizes),
        "objects": 7,
        "file_sizes": {
            "under_1_mib": {"objects": 2, "bytes": MIB - 1},
            "1_to_16_mib": {"objects": 2, "bytes": 17 * MIB - 1},
            "16_to_128_mib": {"objects": 2, "bytes": 144 * MIB - 1},
            "128_mib_and_over": {"objects": 1, "bytes": 128 * MIB},
        },
        "unfinished_uploads": 3,
    }


def test_ops_counts_the_stages_own_prefix_and_no_uploads(project: Path, store: Store) -> None:
    store.objects["ops"] = {"activations/dev/a": 5, "activations/prod/b": 7, "audit/c": 9}

    result = _report(project, "--json")

    assert result.exit_code == 0, result.output
    ops = json.loads(result.stdout)["layers"][3]
    assert (ops["prefix"], ops["objects"], ops["bytes"], ops["unfinished_uploads"]) == ("activations/dev/", 1, 5, None)


def test_an_empty_bucket_reads_zero(project: Path, store: Store) -> None:
    result = _report(project)

    assert result.exit_code == 0, result.output
    row = next(line.split() for line in result.output.splitlines() if line.startswith("bronze"))
    assert row == ["bronze", "s3://dev-bronze/", "0", "0", "B", *["0", "(0", "B)"] * 4, "0"]


def test_a_refused_listing_is_an_error_and_prints_no_report(project: Path, store: Store) -> None:
    store.refused.add("dev-gold")

    result = _report(project, "--json")

    assert result.exit_code != 0
    assert "could not list the gold bucket 'dev-gold'" in result.output
    assert "AccessDenied" in result.output
    assert result.stdout == ""


def test_a_refused_listing_of_uploads_reads_null_and_keeps_the_sizes(project: Path, store: Store) -> None:
    store.objects["dev-bronze"] = {"a": 5, "b": 7}
    store.upload_errors["dev-bronze"] = "AccessDenied"

    result = _report(project, "--json")

    assert result.exit_code == 0, result.output
    bronze = json.loads(result.stdout)["layers"][0]
    assert (bronze["objects"], bronze["bytes"], bronze["unfinished_uploads"]) == (2, 12, None)


def test_another_error_listing_uploads_fails_the_report(project: Path, store: Store) -> None:
    store.upload_errors["dev-silver"] = "InternalError"

    result = _report(project, "--json")

    assert result.exit_code != 0
    assert "could not list the silver bucket 'dev-silver'" in result.output
    assert result.stdout == ""


def test_azure_is_refused(tmp_path: Path) -> None:
    result = _report(_profile(tmp_path, "azure", "    region: westeurope\n"))

    assert result.exit_code != 0
    assert "does not support the azure provider" in result.output


@pytest.mark.parametrize(("listed", "agrees"), [([10, 20], True), ([10, 20, 30], False), ([], False)])
def test_the_live_check_fails_unless_bronze_matches_a_direct_listing(
    listed: list[int], agrees: bool, monkeypatch: pytest.MonkeyPatch, store: Store
) -> None:
    from types import SimpleNamespace

    store.objects["dev-bronze"] = {f"k{size}": size for size in listed[:2]}
    contracts = {"stages": {"dev": {"storage": {"s3_service_name": "seaweedfs-s3"}}}}
    monkeypatch.setattr(_storage_report, "load_provider_contracts_or_raise", lambda _cfg: contracts)
    monkeypatch.setattr(
        _storage_report, "stage_bucket_items", lambda *_a, **_k: {str(size): {"Size": size} for size in listed}
    )
    cfg: Any = SimpleNamespace(
        env="local",
        spec=SimpleNamespace(seaweedfs=True),
        platform_namespace="olf-system",
        environ={**_CONTRACT, "OPENLAKEFORGE_CONTRACT_STAGE": "dev"},
    )

    with contextlib.nullcontext() if agrees else pytest.raises(E2EError, match="direct listing"):
        _storage_report.check_storage_report(cfg)
