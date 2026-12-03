import dataclasses
from pathlib import Path
from typing import Any

import pytest
from conftest import E2E_INVENTORY

from olf.infra.e2e import _artifacts
from olf.infra.e2e._shell import E2EConfig, E2EError


def test_check_ops_artifacts_uses_configured_bucket_for_local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bucket_waits: list[tuple[str, dict[str, Any]]] = []
    artifact_checks: list[tuple[str, str, str]] = []

    class FakeS3Client:
        pass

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
        seaweedfs_local_port=19000,
    )

    monkeypatch.setattr(_artifacts, "trigger_log_archive_job", lambda _cfg: None)
    monkeypatch.setattr(
        _artifacts,
        "load_provider_contracts_or_raise",
        lambda _cfg: {"shared": {"ops_storage": {"bucket_name": "custom-ops-bucket"}}},
    )
    monkeypatch.setattr(_artifacts.k8s, "secret_value", lambda *_args, **_kwargs: "secret")
    monkeypatch.setattr(
        _artifacts,
        "port_forward_client",
        lambda bucket, **kwargs: __import__("contextlib").nullcontext(
            bucket_waits.append((bucket, kwargs)) or FakeS3Client()
        ),
    )
    first_object_waits: list[tuple[str, str]] = []
    monkeypatch.setattr(
        _artifacts,
        "wait_for_first_object",
        lambda _client, bucket, prefix: first_object_waits.append((bucket, prefix)),
    )
    monkeypatch.setattr(
        _artifacts,
        "assert_ops_artifacts",
        lambda _client, bucket, namespace, _inventory, **_kw: artifact_checks.append((bucket, namespace)),
    )

    _artifacts.check_ops_artifacts(local_cfg)

    assert len(bucket_waits) == 1
    bucket, kwargs = bucket_waits[0]
    assert bucket == "custom-ops-bucket"
    assert (kwargs["local_port"], kwargs["kube_context"], kwargs["bucket_error"]) == (
        19000,
        "kind-openlakeforge-local",
        E2EError,
    )
    assert first_object_waits == [("custom-ops-bucket", "activations/lakehouse/logs/v2/namespace=lakehouse/")]
    assert artifact_checks == [("custom-ops-bucket", "lakehouse")]


def test_assert_ops_artifacts_skips_floe_report_prefix_for_a_product_less_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A domain created via `olf domain new` may have no products yet (see
    the domain-first scaffolding flow); no product job ever selects its
    Silver tables, so Floe never runs for it and it never writes a runtime
    report under floe/reports/<domain>/. Requiring that prefix would fail
    `olf infra e2e run --env local` for this supported state."""
    product_less_domain = dataclasses.replace(E2E_INVENTORY.domains[0], products=())
    inventory = dataclasses.replace(E2E_INVENTORY, domains=(product_less_domain, *E2E_INVENTORY.domains[1:]))
    checked_prefixes: list[str] = []
    monkeypatch.setattr(_artifacts, "require_s3_prefix", lambda *_args: None)
    monkeypatch.setattr(
        _artifacts, "require_any_s3_prefix", lambda _client, _bucket, prefixes: checked_prefixes.append(prefixes[0])
    )

    _artifacts.assert_ops_artifacts(object(), "ops", "lakehouse", inventory)

    assert product_less_domain.artifact_prefixes.floe_report_prefix not in checked_prefixes
    for domain in inventory.domains:
        if domain.products:
            assert domain.artifact_prefixes.floe_report_prefix in checked_prefixes


def test_assert_ops_artifacts_accepts_floe_reports_under_the_stage_activation_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An activated stage writes Floe reports beneath activations/<stage>/, the
    `olf infra deploy` path at the bucket root; either proves Floe ran."""

    class ActivatedStageBucket:
        def list_objects_v2(self, *, Bucket: str, Prefix: str, MaxKeys: int) -> dict[str, Any]:
            return {"Contents": [{"Key": Prefix + "x"}]} if Prefix.startswith("activations/dev/") else {}

    _artifacts.assert_ops_artifacts(ActivatedStageBucket(), "ops", "olf-dev", E2E_INVENTORY)

    with pytest.raises(E2EError, match=r"s3://ops/floe/reports/.* or s3://ops/activations/prod/floe/reports/"):
        _artifacts.assert_ops_artifacts(ActivatedStageBucket(), "ops", "olf-prod", E2E_INVENTORY)


def test_the_local_stack_is_checked_for_collector_archives_and_others_for_polling_ones() -> None:
    seen: list[str] = []

    class Bucket:
        def list_objects_v2(self, *, Bucket: str, Prefix: str, MaxKeys: int) -> dict[str, Any]:
            seen.append(Prefix)
            return {"Contents": [{"Key": Prefix + "x"}]}

    for layout in ("v2", "k8s"):
        _artifacts.assert_ops_artifacts(Bucket(), "ops", "olf-dev", E2E_INVENTORY, pod_log_layout=layout)

    assert "activations/dev/logs/v2/namespace=olf-dev/" in seen
    assert "activations/dev/logs/k8s/namespace=olf-dev/" in seen


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _ArchiveAfter:
    """An S3 client whose prefix is empty until the fake clock reaches `at` seconds."""

    def __init__(self, clock: _FakeClock, at: float) -> None:
        self.clock, self.at, self.listed = clock, at, 0

    def list_objects_v2(self, **_kwargs: Any) -> dict[str, Any]:
        self.listed += 1
        return {"Contents": [{"Key": "x.ndjson.gz"}]} if self.clock.now >= self.at else {}


def test_the_first_v2_object_is_waited_for_through_the_collector_upload_window() -> None:
    clock = _FakeClock()
    client = _ArchiveAfter(clock, at=330.0)

    _artifacts.wait_for_first_object(client, "ops", "activations/dev/logs/v2/", clock=clock, sleep=clock.sleep)

    assert 330.0 <= clock.now < 330.0 + _artifacts.FIRST_V2_OBJECT_POLL_SECONDS
    assert clock.now <= _artifacts.FIRST_V2_OBJECT_TIMEOUT_SECONDS


def test_no_v2_object_within_the_bound_fails_the_check() -> None:
    clock = _FakeClock()
    client = _ArchiveAfter(clock, at=float("inf"))

    with pytest.raises(E2EError, match="no object under s3://ops/activations/dev/logs/v2/ after 420s"):
        _artifacts.wait_for_first_object(client, "ops", "activations/dev/logs/v2/", clock=clock, sleep=clock.sleep)

    assert clock.now >= _artifacts.FIRST_V2_OBJECT_TIMEOUT_SECONDS
    assert clock.now < _artifacts.FIRST_V2_OBJECT_TIMEOUT_SECONDS + _artifacts.FIRST_V2_OBJECT_POLL_SECONDS


def test_an_archive_already_there_is_not_waited_for() -> None:
    clock = _FakeClock()
    client = _ArchiveAfter(clock, at=0.0)

    _artifacts.wait_for_first_object(client, "ops", "activations/dev/logs/v2/", clock=clock, sleep=clock.sleep)

    assert (clock.now, client.listed) == (0.0, 1)
