import dataclasses
import os
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
import yaml
from conftest import E2E_INVENTORY, E2E_REPO_ROOT, e2e_cfg

from olf.common.contract_validation import ProviderContractError
from olf.common.profile import QueryEngine
from olf.infra import stage_run
from olf.infra.deployment.cloud.backend import FoundationFacts
from olf.infra.e2e import _duckdb, _runner, _shell
from olf.infra.e2e._shell import E2EError, Environment


@pytest.mark.parametrize("env", ["local", "azure", "aws"])
def test_default_suite_is_full(env: Environment) -> None:
    assert _runner.default_suite(env) == "full"


def test_prepare_config_derives_terraform_roots_from_distribution_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An installed distribution's writable project root (bundled demo or
    `--project-root`) is not where its Terraform roots live - those are in
    the read-only payload extracted under `OLF_HOME`. `distribution_root`
    must drive `foundation_terraform_dir`/`contract_terraform_dir`
    independently of `repo_root`, or `olf infra e2e run` searches an installed
    project root that has no `infra/` tree at all."""
    monkeypatch.delenv("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR", raising=False)
    distribution_root = tmp_path / "distribution"

    cfg = _runner.prepare_config(
        "local",
        suite=None,
        namespace="lakehouse",
        kube_context="",
        repo_root=E2E_REPO_ROOT,
        distribution_root=distribution_root,
    )

    assert cfg.repo_root == E2E_REPO_ROOT
    assert cfg.distribution_root == distribution_root
    assert cfg.foundation_terraform_dir == distribution_root / "infra/terraform/foundations/local-kind"
    assert cfg.contract_terraform_dir == distribution_root / "infra/terraform/environments/local"


def test_prepare_config_distribution_root_defaults_to_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """Source-mode checkouts (the behaviour before the managed toolchain) have one root -
    unset `distribution_root` must fall back to `repo_root` exactly."""
    monkeypatch.delenv("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR", raising=False)

    cfg = _runner.prepare_config("local", suite=None, namespace="lakehouse", kube_context="", repo_root=E2E_REPO_ROOT)

    assert cfg.distribution_root == E2E_REPO_ROOT
    assert cfg.foundation_terraform_dir == E2E_REPO_ROOT / "infra/terraform/foundations/local-kind"


def test_prepare_config_uses_external_project_assets_and_distribution_terraform(
    external_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENLAKEFORGE_CONTRACT_TERRAFORM_DIR", raising=False)

    cfg = _runner.prepare_config(
        "local",
        suite=None,
        namespace="lakehouse",
        kube_context="",
        repo_root=external_project,
        distribution_root=E2E_REPO_ROOT,
    )

    assert cfg.repo_root == external_project
    assert cfg.distribution_root == E2E_REPO_ROOT
    assert cfg.inventory.products[0].id == "order_revenue"
    assert cfg.contract_terraform_dir == E2E_REPO_ROOT / "infra/terraform/environments/local"


def test_aws_default_suite_includes_smoke_and_full_checks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    monkeypatch.setattr(_runner, "check_commands", lambda _cfg: None)
    monkeypatch.setattr(_runner, "prepare_kube_context", lambda _cfg, _kubeconfig: None)
    monkeypatch.setattr(_runner, "check_pods_ready", lambda _cfg: None)
    monkeypatch.setattr(_runner, "run_smoke", lambda _cfg: calls.append("smoke"))
    monkeypatch.setattr(_runner, "run_full", lambda _cfg: calls.append("full"))

    _runner.run("aws", repo_root=E2E_REPO_ROOT, environ={"KUBECONFIG": str(tmp_path / "kc.yaml")})

    assert calls == ["smoke", "full"]


def test_aws_explicit_smoke_suite_skips_full_checks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    monkeypatch.setattr(_runner, "check_commands", lambda _cfg: None)
    monkeypatch.setattr(_runner, "prepare_kube_context", lambda _cfg, _kubeconfig: None)
    monkeypatch.setattr(_runner, "check_pods_ready", lambda _cfg: None)
    monkeypatch.setattr(_runner, "run_smoke", lambda _cfg: calls.append("smoke"))
    monkeypatch.setattr(_runner, "run_full", lambda _cfg: calls.append("full"))

    _runner.run("aws", suite="smoke", repo_root=E2E_REPO_ROOT, environ={"KUBECONFIG": str(tmp_path / "kc.yaml")})

    assert calls == ["smoke"]


def _broken_contract_file(_cfg: object) -> dict[str, object]:
    raise ProviderContractError("OPENLAKEFORGE_PROVIDER_CONTRACTS_FILE=/gone.json: missing")


def test_smoke_never_reads_the_contract_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    monkeypatch.setattr(_runner, "check_commands", lambda _cfg: None)
    monkeypatch.setattr(_runner, "prepare_kube_context", lambda _cfg, _kubeconfig: None)
    monkeypatch.setattr(_runner, "check_pods_ready", lambda _cfg: None)
    monkeypatch.setattr(_runner, "load_provider_contracts_or_raise", _broken_contract_file)
    monkeypatch.setattr(_runner, "run_smoke", lambda _cfg: calls.append("smoke"))

    _runner.run("aws", suite="smoke", repo_root=E2E_REPO_ROOT, environ={"KUBECONFIG": str(tmp_path / "kc.yaml")})

    assert calls == ["smoke"]


def test_full_fails_closed_on_a_broken_named_contract_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_runner, "check_commands", lambda _cfg: None)
    monkeypatch.setattr(_runner, "prepare_kube_context", lambda _cfg, _kubeconfig: None)
    monkeypatch.setattr(_runner, "check_pods_ready", lambda _cfg: None)
    monkeypatch.setattr(_runner, "load_provider_contracts_or_raise", _broken_contract_file)
    monkeypatch.setattr(_runner, "run_full", lambda _cfg: pytest.fail("full ran without its contract snapshot"))

    with pytest.raises(ProviderContractError):
        _runner.run("local", repo_root=E2E_REPO_ROOT, environ={"KUBECONFIG": str(tmp_path / "kc.yaml")})


def test_local_smoke_runs_the_default_product_and_the_products_it_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[object] = []
    local_cfg = e2e_cfg(tmp_path, suite="smoke")

    monkeypatch.setattr(_runner, "check_trino_catalog", lambda _cfg: calls.append("catalog"))
    monkeypatch.setattr(_runner, "check_catalog_namespaces", lambda _cfg: calls.append("namespaces"))
    monkeypatch.setattr(
        _runner,
        "launch_and_poll_dagster_jobs",
        lambda _cfg, *, products=None: calls.append(frozenset(product.id for product in products or ())),
    )
    monkeypatch.setattr(
        _runner,
        "check_trino_product_tables_and_marts",
        lambda _cfg, product: calls.append(("tables", product.id)),
    )
    monkeypatch.setattr(
        _runner, "check_real_quality_evidence", lambda _cfg, product: calls.append(("evidence", product.id))
    )
    monkeypatch.setattr(_runner, "check_metrics_off", lambda _cfg: calls.append("metrics-off"))

    _runner.run_smoke(local_cfg)

    default = E2E_INVENTORY.default_product
    assert calls == [
        "catalog",
        "namespaces",
        frozenset({default.id, *E2E_INVENTORY.product_dependencies.producers_by_consumer.get(default.id, ())}),
        ("tables", default.id),
        ("evidence", default.id),
        "metrics-off",
    ]


@pytest.mark.parametrize("env", ["scaleway", "ovhcloud"])
def test_a_managed_cloud_smoke_runs_the_metrics_off_check_but_no_kind_drills(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(_runner, "check_trino_catalog", lambda _cfg: None)
    monkeypatch.setattr(_runner, "check_catalog_namespaces", lambda _cfg: None)
    monkeypatch.setattr(_runner, "check_metrics_off", lambda _cfg: calls.append("metrics-off"))
    monkeypatch.setattr(_runner, "launch_and_poll_dagster_jobs", lambda *_a, **_k: pytest.fail("a kind drill ran"))

    _runner.run_smoke(e2e_cfg(tmp_path, suite="smoke", env=env))

    assert calls == ["metrics-off"]


@pytest.fixture
def fake_assertions(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str]]:
    """What `run_full` ran and logged over a small inventory, on a stage with the governance layer off."""
    ran: list[str] = []
    messages: list[str] = []
    fakes = tuple(
        _runner.FullAssertion(label, lambda _c, label=label: ran.append(label), group, layer, tier)
        for label, group, layer, tier in (
            ("setup", None, None, "core"),
            ("tables", "data", None, "core"),
            ("log drill", "logs", None, "drill"),
            ("catalog", "governance", "governance", "core"),
            ("dashboards", "analytics", "analytics", "core"),
        )
    )
    monkeypatch.setattr(_runner, "full_assertions", lambda _cfg: fakes)
    monkeypatch.setattr(_runner, "configured_layers", lambda _cfg: {"governance": False, "analytics": True})
    monkeypatch.setattr(_runner.log, "info", messages.append)
    return ran, messages


def test_run_full_keeps_the_order_and_skips_and_names_a_disabled_layer(
    fake_assertions: tuple[list[str], list[str]], tmp_path: Path
) -> None:
    ran, messages = fake_assertions

    _runner.run_full(e2e_cfg(tmp_path))

    assert ran == ["setup", "tables", "log drill", "dashboards"]
    assert "Skipping catalog: governance layer is disabled." in messages
    assert "Skipped e2e assertions: catalog" in messages


def test_run_full_runs_a_selected_group_and_the_ungrouped_checks(
    fake_assertions: tuple[list[str], list[str]], tmp_path: Path
) -> None:
    ran, messages = fake_assertions

    _runner.run_full(dataclasses.replace(e2e_cfg(tmp_path), groups=("data",)))

    assert ran == ["setup", "tables"]
    assert "Skipped e2e assertions: log drill, catalog, dashboards" in messages


def test_run_full_with_core_checks_runs_no_drill(fake_assertions: tuple[list[str], list[str]], tmp_path: Path) -> None:
    ran, messages = fake_assertions

    _runner.run_full(dataclasses.replace(e2e_cfg(tmp_path), checks="core"))

    assert ran == ["setup", "tables", "dashboards"]
    assert "Skipping log drill: drill, run with --checks all." in messages


def test_run_full_scans_for_exposed_credentials_after_a_failed_assertion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []

    def fail(_cfg: object) -> None:
        raise E2EError("namespaces missing")

    def leaky_scan(_cfg: object) -> None:
        calls.append("exposure")
        raise E2EError("leak")

    fakes = (
        _runner.FullAssertion("fails", fail, None),
        _runner.FullAssertion("never reached", lambda _c: calls.append("later"), None),
    )
    monkeypatch.setattr(_runner, "full_assertions", lambda _cfg: fakes)
    monkeypatch.setattr(_runner, "check_secret_exposure", leaky_scan)
    monkeypatch.setattr(_runner, "configured_layers", lambda _cfg: {"governance": True, "analytics": True})

    with pytest.raises(E2EError, match="namespaces missing"):
        _runner.run_full(e2e_cfg(tmp_path))

    assert calls == ["exposure"]


@pytest.fixture
def recorded_assertions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The labels `run_full` runs, on a stage with every layer and the DuckDB query engine; no check does anything."""
    ran: list[str] = []
    real = _runner.full_assertions
    monkeypatch.setattr(_runner, "configured_layers", lambda _cfg: {"governance": True, "analytics": True})
    monkeypatch.setattr(_runner, "duckdb_selected", lambda _cfg: True)
    monkeypatch.setattr(
        _runner,
        "full_assertions",
        lambda cfg: tuple(dataclasses.replace(a, check=lambda _c, label=a.label: ran.append(label)) for a in real(cfg)),
    )
    return ran


@pytest.mark.parametrize("group", get_args(_shell.Group))
def test_a_group_runs_alone_with_the_pipelines_and_the_exposure_scan(
    recorded_assertions: list[str], tmp_path: Path, group: _shell.Group
) -> None:
    cfg = dataclasses.replace(e2e_cfg(tmp_path), groups=(group,))
    by_group = {a.label: a.group for a in _runner.full_assertions(cfg)}

    _runner.run_full(cfg)

    assert recorded_assertions[:2] == ["Polaris namespaces", "Dagster product pipelines"]
    assert "identity credential exposure" in recorded_assertions
    assert {by_group[label] for label in recorded_assertions} == {None, group}


def test_selecting_every_group_runs_what_no_selection_runs(recorded_assertions: list[str], tmp_path: Path) -> None:
    _runner.run_full(e2e_cfg(tmp_path))
    everything = list(recorded_assertions)
    recorded_assertions.clear()

    _runner.run_full(dataclasses.replace(e2e_cfg(tmp_path), groups=get_args(_shell.Group)))

    assert recorded_assertions == everything


def test_a_selected_group_with_nothing_to_run_fails_before_the_pipelines(
    recorded_assertions: list[str], tmp_path: Path
) -> None:
    cfg = dataclasses.replace(e2e_cfg(tmp_path), groups=("data", "logs"), checks="core")

    with pytest.raises(E2EError, match="no check of group logs runs"):
        _runner.run_full(cfg)

    assert recorded_assertions == []


def _duckdb_cfg(tmp_path: Path, env: Environment = "local") -> _shell.E2EConfig:
    deployment = SimpleNamespace(topology=SimpleNamespace(query_engine=QueryEngine.DUCKDB))
    return dataclasses.replace(e2e_cfg(tmp_path, env=env), deployment=deployment)


@pytest.mark.parametrize("env", stage_run.ENVIRONMENTS)
def test_every_check_is_declared_once(tmp_path: Path, env: Environment) -> None:
    assertions = _runner.full_assertions(_duckdb_cfg(tmp_path, env))

    assert len({a.label for a in assertions}) == len(assertions)
    assert len({a.check for a in assertions}) == len(assertions)


@pytest.mark.parametrize("env", [name for name, spec in stage_run.ENVIRONMENTS.items() if not spec.kind_drills])
def test_without_a_kind_cluster_only_the_kind_checks_are_missing(tmp_path: Path, env: Environment) -> None:
    cfg = e2e_cfg(tmp_path, env=env)
    assertions = _runner.full_assertions(cfg)
    kind_only = (_runner.check_secret_exposure, _runner.check_gold_killed_build, _runner.check_upload_cleanup)

    def portable(checks: tuple[_runner.FullAssertion, ...]) -> list[str]:
        groups = (None, "data", "analytics", "governance", "isolation")
        return [a.label for a in checks if a.group in groups and a.check not in kind_only]

    assert portable(assertions) == portable(_runner.full_assertions(e2e_cfg(tmp_path)))
    assert not {a.check for a in assertions} & set(kind_only)
    # What is left of the other groups is the NetworkPolicy check, on a stack that deploys policies.
    others = [a.label for a in assertions if a.label not in portable(assertions)]
    assert others == (["network flows and service-account RBAC"] if cfg.spec.network_policy else [])
    assert {a.label for a in assertions if a.tier == "drill"} <= set(others)


def test_the_checks_that_depend_on_each_other_run_in_order(tmp_path: Path) -> None:
    assertions = _runner.full_assertions(_duckdb_cfg(tmp_path))
    labels = [a.label for a in assertions]
    alerts = "alert notifications reach a receiver"
    drilldown = "failed run drill-down through the platform API"
    journey = "operator journey screenshots"
    outages = ("log archive delivery signals through an outage", "log archive spool limit is the loss point")
    after_sla = (
        "v0.7.5 exit chain",
        "stage governance isolation",
        "stopped schedule reads not_applicable",
        "drift reports stale and deletes nothing",
        "human edits survive a redeploy",
    )
    orders = [
        # The alert drill overwrites the latest run's manifest.
        ("real run quality evidence", alerts),
        ("observed SLA compliance", alerts),
        *(("observed SLA compliance", label) for label in after_sla),
        *((label, alerts) for label in after_sla),
        # The alert drill needs a successful latest run; the drill-down leaves a failed one for the screenshots.
        (alerts, drilldown),
        (drilldown, journey),
        # The outage drills flush their spools into the hour that every other reader of the archive lists.
        *((a.label, outage) for a in assertions if a.group == "logs" and a.label not in outages for outage in outages),
        *((reader, outage) for reader in (drilldown, journey) for outage in outages),
        # Scales Prometheus to zero.
        ("metrics series through the platform API", "metrics outage reads unavailable"),
        ("metrics labels and series budget", "metrics outage reads unavailable"),
        ("metrics backend footprint", "metrics outage reads unavailable"),
        # The scan sees only current values.
        ("identity credential exposure", "credential preservation across a redeploy"),
        ("identity credential exposure", "workload secret rotation"),
    ]

    assert [(first, then) for first, then in orders if labels.index(first) > labels.index(then)] == []
    # The last two DuckDB checks end the pods that every other query check uses.
    query = [a.label for a in assertions if a.group == "query"]
    assert query[-2:] == [label for label, _ in _duckdb.DUCKDB_CHECKS[-2:]]


def test_a_disabled_layer_skips_the_checks_that_declare_it(
    recorded_assertions: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_runner, "configured_layers", lambda _cfg: {"governance": False, "analytics": False})
    assertions = _runner.full_assertions(e2e_cfg(tmp_path))

    _runner.run_full(e2e_cfg(tmp_path))

    assert recorded_assertions == [a.label for a in assertions if a.layer is None]
    # Quality evidence and SLA compliance are "data" so that they hold without OpenMetadata.
    assert [a.label for a in assertions if a.layer == "governance"] == [
        a.label for a in assertions if a.group == "governance"
    ]
    # The latency measurement times a Superset dashboard.
    assert {a.label for a in assertions if a.layer == "analytics"} == {
        a.label for a in assertions if a.group == "analytics"
    } | {"perimeter dashboard latency"}


def test_prepare_kube_context_refreshes_existing_aws_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []
    kubeconfig = tmp_path / "aws.yaml"
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))

    def run(args: list[str], *, capture: bool = False, input_text: str | None = None, env: object = None) -> str:
        commands.append(args)
        return ""

    # prepare_kube_context calls `_run` directly (bound in _runner); its final
    # `_run_retry(...)` call resolves `_run` from stage_run's own namespace, so
    # both bindings need the same fake to capture every command.
    monkeypatch.setattr(_runner, "_run", run)
    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(_runner, "_kubectl_executable", lambda *_: "kubectl")
    monkeypatch.setattr(
        _runner,
        "terraform_output",
        lambda _dir, name, **_: {
            "aws_region": "eu-west-1",
            "cluster_name": "limited-eks-openlakeforge-poc",
        }[name],
    )
    sdk_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "olf.infra.tooling.aws.AwsSdk.eks_update_kubeconfig",
        lambda _self, *args, **kwargs: sdk_calls.append((args, kwargs)),
    )

    cfg = e2e_cfg(tmp_path, env="aws", suite="smoke")
    _runner.prepare_kube_context(cfg, _runner.configure_kubeconfig(cfg))

    assert ["kubectl", "cluster-info", "--context", "kind-openlakeforge-local"] in commands
    assert sdk_calls == [
        (
            ("limited-eks-openlakeforge-poc",),
            {
                "region": "eu-west-1",
                "kubeconfig_path": kubeconfig,
                "alias": "kind-openlakeforge-local",
                "env": None,
            },
        )
    ]


@pytest.mark.parametrize(
    ("env", "terraform_outputs"),
    [
        (
            "azure",
            {"resource_group_name": "rg-sandbox", "cluster_name": "aks-openlakeforge-poc"},
        ),
        (
            "aws",
            {"aws_region": "eu-west-1", "cluster_name": "limited-eks-openlakeforge-poc"},
        ),
    ],
)
def test_prepare_kube_context_uses_provider_default_for_direct_cloud_runs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env: Environment,
    terraform_outputs: dict[str, str],
) -> None:
    commands: list[list[str]] = []
    monkeypatch.delenv("KUBECONFIG", raising=False)
    monkeypatch.delenv(f"{env.upper()}_KUBECONFIG_PATH", raising=False)
    run = lambda args, capture=False, **_: commands.append(args) or ""  # noqa: E731
    monkeypatch.setattr(_runner, "_run", run)
    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(_runner, "_kubectl_executable", lambda *_: "kubectl")
    monkeypatch.setattr(_runner, "terraform_output", lambda _dir, name, **_: terraform_outputs[name])
    sdk_calls: list[tuple[str, tuple, dict]] = []
    monkeypatch.setattr(
        "olf.infra.tooling.azure.AzureSdk.aks_get_credentials",
        lambda _self, *args, **kwargs: sdk_calls.append(("azure", args, kwargs)),
    )
    monkeypatch.setattr(
        "olf.infra.tooling.aws.AwsSdk.eks_update_kubeconfig",
        lambda _self, *args, **kwargs: sdk_calls.append(("aws", args, kwargs)),
    )

    cfg = e2e_cfg(tmp_path, env=env, suite="smoke")
    _runner.prepare_kube_context(cfg, _runner.configure_kubeconfig(cfg))

    expected_kubeconfig = tmp_path / ".tmp/kubeconfigs" / f"{env}.yaml"
    assert sdk_calls[0][0] == env
    assert sdk_calls[0][2]["kubeconfig_path"] == expected_kubeconfig
    assert "KUBECONFIG" not in os.environ
    assert expected_kubeconfig.parent.is_dir()


def test_prepare_kube_context_selects_existing_local_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    commands: list[list[str]] = []

    def run(args: list[str], *, capture: bool = False, input_text: str | None = None, env: object = None) -> str:
        commands.append(args)
        return ""

    monkeypatch.setattr(_runner, "_run", run)
    monkeypatch.setattr(_runner, "_kubectl_executable", lambda *_: "kubectl")

    cfg = e2e_cfg(tmp_path)
    _runner.prepare_kube_context(cfg, _runner.configure_kubeconfig(cfg))

    assert ["kubectl", "cluster-info", "--context", "kind-openlakeforge-local"] in commands
    assert not any(command[:3] == ["kubectl", "config", "use-context"] for command in commands)


def test_prepare_kube_context_updates_aws_context_when_existing_context_is_unusable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands: list[list[str]] = []
    kubeconfig = tmp_path / "aws.yaml"
    monkeypatch.setenv("KUBECONFIG", str(kubeconfig))

    def run(args: list[str], *, capture: bool = False, input_text: str | None = None, env: object = None) -> str:
        commands.append(args)
        if args[:2] == ["kubectl", "cluster-info"] and len(commands) == 1:
            raise E2EError("context missing")
        return ""

    monkeypatch.setattr(_runner, "_run", run)
    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(stage_run.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(_runner, "_kubectl_executable", lambda *_: "kubectl")
    monkeypatch.setattr(
        _runner,
        "terraform_output",
        lambda _dir, name, **_: {
            "aws_region": "eu-west-1",
            "cluster_name": "limited-eks-openlakeforge-poc",
        }[name],
    )
    sdk_calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "olf.infra.tooling.aws.AwsSdk.eks_update_kubeconfig",
        lambda _self, *args, **kwargs: sdk_calls.append((args, kwargs)),
    )

    cfg = e2e_cfg(tmp_path, env="aws", suite="smoke")
    _runner.prepare_kube_context(cfg, _runner.configure_kubeconfig(cfg))

    assert sdk_calls == [
        (
            ("limited-eks-openlakeforge-poc",),
            {"region": "eu-west-1", "kubeconfig_path": kubeconfig, "alias": "kind-openlakeforge-local", "env": None},
        )
    ]


def test_terraform_output_honors_external_state_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An installed distribution's AWS/Azure foundation state lives under
    OLF_HOME (OPENLAKEFORGE_TERRAFORM_STATE_ROOT/_DATA_ROOT), not next to
    the foundation Terraform directory - terraform_output must translate
    that the same way `Terraform._run` does, or every foundation read
    (region, cluster name) silently targets the payload's absent state."""
    captured: dict = {}

    def run(args: list[str], *, capture: bool = False, env=None) -> str:
        captured["args"] = args
        captured["env"] = env
        return "us-east-1"

    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(stage_run, "_terraform_executable", lambda *_: "terraform")
    monkeypatch.setenv("OPENLAKEFORGE_TERRAFORM_DATA_ROOT", str(tmp_path / "terraform-data"))
    monkeypatch.setenv("OPENLAKEFORGE_TERRAFORM_STATE_ROOT", str(tmp_path / "state"))

    foundation_dir = tmp_path / "foundations" / "aws-eks"
    assert stage_run.terraform_output(foundation_dir, "aws_region") == "us-east-1"

    expected_state = tmp_path / "state" / "foundation.tfstate"
    assert f"-state={expected_state}" in captured["args"]
    assert not expected_state.parent.exists(), "a read-only output call must not create state directories"
    assert captured["env"]["TF_DATA_DIR"] == str(tmp_path / "terraform-data" / "foundation")


def test_terraform_output_without_external_state_root_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict = {}

    def run(args: list[str], *, capture: bool = False, env=None) -> str:
        captured["args"] = args
        captured["env"] = env
        return "us-east-1"

    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(stage_run, "_terraform_executable", lambda *_: "terraform")

    foundation_dir = tmp_path / "foundations" / "aws-eks"
    assert stage_run.terraform_output(foundation_dir, "aws_region") == "us-east-1"

    assert captured["args"] == ["terraform", f"-chdir={foundation_dir}", "output", "-raw", "aws_region"]
    assert captured["env"] is None


def test_run_retry_retries_transient_command_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def run(args: list[str], *, capture: bool = False, input_text: str | None = None, env: object = None) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise E2EError("temporary failure")
        return "ok"

    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(stage_run.time, "sleep", lambda _delay: None)

    assert stage_run._run_retry(["kubectl", "cluster-info"], capture=True, attempts=2, delay=0) == "ok"
    assert attempts == 2


@pytest.mark.parametrize(
    "message",
    [
        "Unable to connect to the server: net/http: TLS handshake timeout",
        "Unable to connect to the server: dial tcp 10.0.0.1:443: dial failed",
        "error: error reading from error stream: next reader: websocket: close 1006 (abnormal closure): unexpected EOF",
        "error: unable to upgrade connection: ",  # seen on OVHcloud MKS, 2026-12-11
    ],
)
def test_run_retry_transient_kubectl_retries_transient_errors(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    attempts = 0

    def run(
        args: list[str],
        *,
        capture: bool = False,
        input_text: str | None = None,
        env=None,
    ) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise E2EError(message)
        return "6"

    monkeypatch.setattr(stage_run, "_run", run)
    monkeypatch.setattr(stage_run.time, "sleep", lambda _delay: None)

    assert stage_run._run_retry_transient_kubectl(["kubectl", "exec"], attempts=3) == "6"
    assert attempts == 2


def test_run_retry_transient_kubectl_does_not_retry_query_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def run(
        args: list[str],
        *,
        capture: bool = False,
        input_text: str | None = None,
        env=None,
    ) -> str:
        nonlocal attempts
        attempts += 1
        raise E2EError("Trino query failed: TABLE_NOT_FOUND")

    monkeypatch.setattr(stage_run, "_run", run)

    with pytest.raises(E2EError, match="TABLE_NOT_FOUND"):
        stage_run._run_retry_transient_kubectl(["kubectl", "exec"], attempts=3)
    assert attempts == 1


def test_check_commands_translates_a_toolchain_error_into_an_e2e_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A managed tool that fails to provision (bad digest, broken download,
    unwritable cache) must surface as E2EError - the only exception type
    `olf infra e2e run` catches - not escape as a raw ToolchainError traceback."""
    from olf.common.deployment.errors import ToolchainError

    class _FailingResolver:
        def resolve(self, tool: str) -> Path:
            if tool == "terraform":
                raise ToolchainError(tool, reason="digest mismatch")
            return Path(f"/usr/bin/{tool}")

    monkeypatch.setattr("olf.common.tooling.resolver.build_resolver", lambda **_: _FailingResolver())

    with pytest.raises(E2EError, match="digest mismatch"):
        _runner.check_commands(e2e_cfg(tmp_path))


def test_run_leaves_the_process_kubeconfig_alone(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[tuple[str | None, str | None]] = []
    monkeypatch.setenv("KUBECONFIG", "/operator/kubeconfig")
    monkeypatch.setattr(_runner, "check_commands", lambda _cfg: None)
    monkeypatch.setattr(_runner, "prepare_kube_context", lambda _cfg, _kubeconfig: None)
    monkeypatch.setattr(
        _runner,
        "check_pods_ready",
        lambda cfg: seen.append((os.environ.get("KUBECONFIG"), cfg.environ.get("KUBECONFIG"))),
    )
    monkeypatch.setattr(_runner, "run_smoke", lambda _cfg: None)
    monkeypatch.setattr(_runner, "run_full", lambda _cfg: None)
    monkeypatch.setattr(_runner, "configure_kubeconfig", lambda _cfg: tmp_path / "run.yaml")

    _runner.run("aws", suite="smoke", repo_root=E2E_REPO_ROOT, environ={})

    assert seen == [("/operator/kubeconfig", str(tmp_path / "run.yaml"))]


def test_run_hands_the_expanded_kubeconfig_to_kubectl_under_an_explicit_environ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "kubectl").write_text('#!/bin/sh\necho "$KUBECONFIG"\n')
    (bindir / "kubectl").chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("KUBECONFIG", raising=False)
    environ = {
        **os.environ,
        "OLF_TOOLCHAIN_MODE": "host",
        "KUBECONFIG": "~/kc.yaml",
    }
    seen: list[str] = []
    monkeypatch.setattr(_runner, "check_commands", lambda _cfg: None)
    monkeypatch.setattr(_runner, "prepare_kube_context", lambda _cfg, _kubeconfig: None)
    monkeypatch.setattr(
        _runner, "check_pods_ready", lambda cfg: seen.append(stage_run.kubectl(cfg, ["version"], capture=True).strip())
    )
    monkeypatch.setattr(_runner, "run_smoke", lambda _cfg: None)
    monkeypatch.setattr(_runner, "run_full", lambda _cfg: None)

    _runner.run("aws", suite="smoke", repo_root=E2E_REPO_ROOT, environ=environ)

    # kubectl does not expand "~": the child must get the resolved path, not the raw value.
    assert seen == [str(tmp_path / "kc.yaml")]


def test_configure_kubeconfig_returns_the_path_without_exporting_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("KUBECONFIG", raising=False)
    monkeypatch.delenv("AWS_KUBECONFIG_PATH", raising=False)

    path = _runner.configure_kubeconfig(e2e_cfg(tmp_path, env="aws", suite="smoke"))

    assert path == tmp_path / ".tmp/kubeconfigs/aws.yaml"
    assert "KUBECONFIG" not in os.environ


def test_run_returns_captured_stdout_and_layers_env_and_stdin() -> None:
    out = stage_run._run(
        ["sh", "-c", 'read line; printf "%s:%s" "$OLF_T" "$line"'],
        capture=True,
        env={"OLF_T": "v"},
        input_text="in\n",
    )
    assert out == "v:in"


def test_run_failure_carries_stderr_only_when_captured(capfd: pytest.CaptureFixture[str]) -> None:
    argv = ["sh", "-c", "echo oops >&2; exit 3"]
    with pytest.raises(E2EError, match="failed: oops"):
        stage_run._run(argv, capture=True)
    with pytest.raises(E2EError) as uncaptured:
        stage_run._run(argv)
    assert str(uncaptured.value).strip().endswith("failed:")
    assert "oops" in capfd.readouterr().err  # uncaptured output still reaches the terminal


def test_run_uncaptured_returns_empty_and_echoes_stdout(capfd: pytest.CaptureFixture[str]) -> None:
    assert stage_run._run(["sh", "-c", "echo hello"]) == ""
    assert "hello" in capfd.readouterr().out


def test_prepare_kube_context_writes_the_ovhcloud_kubeconfig_through_the_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    written = _cloud_stubs(monkeypatch, "ovhcloud")

    cfg = dataclasses.replace(
        e2e_cfg(tmp_path, env="ovhcloud"), kube_context="k8s-demo-11111111-2222-3333-4444-555555555555"
    )
    kubeconfig = _runner.configure_kubeconfig(cfg)
    _runner.prepare_kube_context(cfg, kubeconfig)

    assert written[0]["facts"].cluster_name == "k8s-demo"
    assert written[0]["path"] == kubeconfig


def test_prepare_kube_context_writes_the_scaleway_kubeconfig_through_the_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(_runner, "_run", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(stage_run, "_run", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(stage_run.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(_runner, "_kubectl_executable", lambda *_: "kubectl")
    outputs = {
        "cluster_name": "k8s-demo",
        "kube_context": "k8s-demo-11111111-2222-3333-4444-555555555555",
    }
    monkeypatch.setattr(_runner, "terraform_output", lambda _dir, name, **_: outputs[name])
    monkeypatch.setattr(_runner, "terraform_output_json", lambda *_args, **_kwargs: {"region": "fr-par"})
    monkeypatch.setattr(_runner, "_foundation_environ", lambda _provider, environ: dict(environ))
    calls: list[dict] = []
    monkeypatch.setattr(
        "olf.infra.deployment.cloud.scaleway.ScalewayBackend.update_kubeconfig",
        lambda _self, _tools, facts, **kwargs: calls.append({"facts": facts, **kwargs}),
    )

    cfg = dataclasses.replace(e2e_cfg(tmp_path, env="scaleway"), kube_context=outputs["kube_context"])
    kubeconfig = _runner.configure_kubeconfig(cfg)
    _runner.prepare_kube_context(cfg, kubeconfig)

    assert calls[0]["facts"].kube_context == outputs["kube_context"]
    assert calls[0]["facts"].scaleway_region == "fr-par"
    assert calls[0]["kubeconfig_path"] == kubeconfig


def _cloud_stubs(monkeypatch: pytest.MonkeyPatch, env: str) -> list[dict]:
    monkeypatch.setattr(_runner, "_run", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(stage_run, "_run", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(stage_run.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(_runner, "_kubectl_executable", lambda *_: "kubectl")
    outputs = {"cluster_name": "k8s-demo", "kube_context": "k8s-demo-11111111-2222-3333-4444-555555555555"}
    monkeypatch.setattr(_runner, "terraform_output", lambda _dir, name, **_: outputs[name])
    monkeypatch.setattr(_runner, "terraform_output_json", lambda *_args, **_kwargs: {"region": "fr-par"})
    monkeypatch.setattr(_runner, "_foundation_environ", lambda _provider, environ: dict(environ))
    written: list[dict] = []

    def update(_self, _tools, facts, *, kubeconfig_path, env):
        document = {"current-context": facts.kube_context, "contexts": [{"name": facts.kube_context, "context": {}}]}
        kubeconfig_path.write_text(yaml.safe_dump(document))
        written.append({"facts": facts, "path": kubeconfig_path})

    if env == "ovhcloud":
        facts = FoundationFacts(
            cluster_name="k8s-demo", kube_context=outputs["kube_context"], project_code_repository=""
        )
        monkeypatch.setattr(
            "olf.infra.deployment.cloud.ovhcloud.OvhcloudBackend.resolve_foundation_facts",
            lambda *_args, **_kwargs: facts,
        )
    backend = "ScalewayBackend" if env == "scaleway" else "OvhcloudBackend"
    monkeypatch.setattr(f"olf.infra.deployment.cloud.{env}.{backend}.update_kubeconfig", update)
    return written


CLOUD_ENVS = ["scaleway", "ovhcloud"]


@pytest.mark.parametrize("env", CLOUD_ENVS)
def test_cloud_e2e_never_writes_into_the_operators_kubeconfig(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str
) -> None:
    operator = tmp_path / "operator.yaml"
    operator.write_text("contexts:\n- name: prod\n")
    monkeypatch.setenv("KUBECONFIG", str(operator))
    written = _cloud_stubs(monkeypatch, env)

    cfg = e2e_cfg(tmp_path, env=env)
    kubeconfig = _runner.configure_kubeconfig(cfg)
    _runner.prepare_kube_context(cfg, kubeconfig)

    assert operator.read_text() == "contexts:\n- name: prod\n"
    assert kubeconfig == tmp_path / f".tmp/kubeconfigs/{env}.yaml"
    assert written[0]["path"] == kubeconfig


def test_ovhcloud_e2e_kubeconfig_path_can_be_chosen_with_its_own_variable(tmp_path: Path) -> None:
    chosen = tmp_path / "chosen.yaml"
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env="ovhcloud"), environ={"OVHCLOUD_KUBECONFIG_PATH": str(chosen)})

    assert _runner.configure_kubeconfig(cfg) == chosen


@pytest.mark.parametrize("env", CLOUD_ENVS)
def test_cloud_e2e_names_the_written_context_after_the_selected_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str
) -> None:
    _cloud_stubs(monkeypatch, env)
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env=env), kube_context="review: blue")

    kubeconfig = _runner.configure_kubeconfig(cfg)
    _runner.prepare_kube_context(cfg, kubeconfig)

    document = yaml.safe_load(kubeconfig.read_text())
    assert document["current-context"] == "review: blue"
    assert [context["name"] for context in document["contexts"]] == ["review: blue"]


@pytest.mark.parametrize("env", CLOUD_ENVS)
def test_cloud_context_from_the_foundation_reaches_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str
) -> None:
    monkeypatch.setattr(_runner, "terraform_output", lambda *_args, **_kwargs: "k8s-demo-uuid")
    monkeypatch.setattr(_runner, "_foundation_environ", lambda _provider, environ: dict(environ))
    monkeypatch.setattr(_runner, "check_commands", lambda _cfg: None)
    monkeypatch.setattr(_runner, "prepare_kube_context", lambda *_args: None)
    monkeypatch.delenv("KUBE_CONTEXT", raising=False)

    cfg = _runner.connect(
        env,
        suite="smoke",
        checks="all",
        namespace="olf-dev",
        shared_namespace="",
        kube_context="",
        repo_root=E2E_REPO_ROOT,
        distribution_root=tmp_path,
        deployment=None,
        environ={},
    )

    assert cfg.kube_context == "k8s-demo-uuid"
    assert cfg.environ is not None
    assert cfg.environ["KUBE_CONTEXT"] == "k8s-demo-uuid"


@pytest.mark.parametrize("env", CLOUD_ENVS)
def test_cloud_contract_read_carries_the_state_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str
) -> None:
    seen: list[dict] = []

    def load(_dir: str, *, environ: dict) -> dict:
        seen.append(dict(environ))
        return {"shared": {}}

    monkeypatch.setattr(stage_run.contract_state, "load_provider_contracts", load)
    monkeypatch.setattr(
        stage_run, "backend_credentials", lambda provider, _environ: {"AWS_ACCESS_KEY_ID": f"mapped-{provider}"}
    )
    cfg = dataclasses.replace(e2e_cfg(tmp_path, env=env), environ={"KEY": "key"})

    stage_run.load_provider_contracts_or_raise(cfg)

    assert seen[0]["AWS_ACCESS_KEY_ID"] == f"mapped-{env}"


@pytest.mark.parametrize(
    ("routes", "landing", "signed_out", "sign_in"),
    [({"shared/portal": {}}, True, False, True), ({"shared/dagster": {}}, False, True, False)],
)
def test_the_portal_checks_follow_the_contracts_portal_route(
    tmp_path: Path, routes: dict, landing: bool, signed_out: bool, sign_in: bool
) -> None:
    cfg = dataclasses.replace(
        e2e_cfg(tmp_path), provider_contracts={"shared": {"access": {"routes": routes, "perimeter": {"enabled": True}}}}
    )

    labels = [a.label for a in _runner.full_assertions(cfg)]

    assert ("landing page routes" in labels) is landing
    assert ("signed-out page" in labels) is signed_out
    assert ("identity sign-in and perimeter role decisions" in labels) is sign_in
