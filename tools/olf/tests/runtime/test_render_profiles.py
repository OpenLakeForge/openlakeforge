from pathlib import Path

import pytest
import yaml
from openlakeforge_runtime.dbt import render_profiles


def _gold_project(root: Path) -> Path:
    gold = root / "lakehouse_code/gold"
    gold.mkdir(parents=True)
    (gold / "dbt_project.yml").write_text("name: gold\nprofile: gold\n", encoding="utf-8")
    return gold


def test_baked_profiles_follow_the_project_root_not_the_module_location(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(render_profiles.PROFILES_DIR_ENV, raising=False)
    monkeypatch.delenv(render_profiles.PROJECT_ROOT_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    assert render_profiles.resolve_profiles_dir() == tmp_path / "generated/dbt-profiles"

    monkeypatch.setenv(render_profiles.PROJECT_ROOT_ENV, str(tmp_path / "elsewhere"))
    assert render_profiles.resolve_profiles_dir() == tmp_path / "elsewhere/generated/dbt-profiles"


def test_cli_renders_the_gold_projects_profile_under_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _gold_project(tmp_path)
    monkeypatch.setattr("sys.argv", ["render_profiles", "--root", str(tmp_path)])

    render_profiles.main()

    baked = tmp_path / "generated/dbt-profiles"
    assert "type: trino" in (baked / "profiles.yml").read_text(encoding="utf-8")
    assert "type: polars" in (baked / "polars/profiles.yml").read_text(encoding="utf-8")
    assert "type: duckdb" in (baked / "duckdb/profiles.yml").read_text(encoding="utf-8")


def test_cli_without_a_gold_project_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("sys.argv", ["render_profiles", "--root", str(tmp_path)])

    with pytest.raises(SystemExit, match="no Gold dbt project"):
        render_profiles.main()


def test_dbt_threads_default_to_one_and_follow_the_stage_override(tmp_path: Path) -> None:
    profile = render_profiles.render_profile(_gold_project(tmp_path))

    # dbt evaluates env_var() at run time, so the rendered text is checked for the variable it reads and the
    # default it falls back to; a literal number would leave a stage no way to size its own concurrency.
    (threads,) = [line for line in profile.splitlines() if line.strip().startswith("threads:")]
    assert "env_var('OPENLAKEFORGE_DBT_THREADS', '1')" in threads


@pytest.mark.parametrize(
    ("engine", "subdir"), [(None, "."), ("trino", "."), ("polars", "polars"), ("duckdb", "duckdb")]
)
def test_a_pod_reads_the_profile_of_its_compute_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: str | None, subdir: str
) -> None:
    monkeypatch.setenv(render_profiles.PROFILES_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("OPENLAKEFORGE_CATALOG_TYPE", raising=False)
    monkeypatch.setattr(render_profiles, "_installed", lambda name: True)
    if engine is None:
        monkeypatch.delenv(render_profiles.COMPUTE_ENGINE_ENV, raising=False)
    else:
        monkeypatch.setenv(render_profiles.COMPUTE_ENGINE_ENV, engine)

    assert render_profiles.resolve_profiles_dir() == tmp_path / subdir


@pytest.mark.parametrize(
    ("engine", "catalog_type", "message"),
    [
        ("spark", "rest", "Unsupported OPENLAKEFORGE_COMPUTE_ENGINE 'spark'"),
        ("polars", "glue", "not 'glue'"),
        ("polars", "rest", "needs dbt-polars"),
        ("duckdb", "glue", "not 'glue'"),
        ("duckdb", "rest", "needs dbt-duckdb"),
    ],
)
def test_an_engine_that_cannot_run_on_this_stage_is_refused(
    monkeypatch: pytest.MonkeyPatch, engine: str, catalog_type: str, message: str
) -> None:
    # The project-code image installs dbt-polars; a derived image without it is refused.
    monkeypatch.setattr(render_profiles, "_installed", lambda name: False)
    monkeypatch.setenv(render_profiles.COMPUTE_ENGINE_ENV, engine)
    monkeypatch.setenv("OPENLAKEFORGE_CATALOG_TYPE", catalog_type)
    monkeypatch.setattr(render_profiles, "_installed", lambda name: False)

    with pytest.raises(ValueError, match=message):
        render_profiles.resolve_profiles_dir()


def test_the_polars_profile_holds_no_credential_and_no_stage_default(tmp_path: Path) -> None:
    output = yaml.safe_load(render_profiles.render_profile(_gold_project(tmp_path), adapter="polars"))["gold"][
        "outputs"
    ]["runtime"]

    assert output["token"] == "{{ env_var('OPENLAKEFORGE_POLARIS_TOKEN', '') }}"
    assert output["uri"] == "{{ env_var('OPENLAKEFORGE_CATALOG_REST_URI') }}"
    assert output["catalog"] == output["warehouse"] == "{{ env_var('OPENLAKEFORGE_CATALOG_NAME') }}"
    assert output["header.X-Iceberg-Access-Delegation"] == "vended-credentials"
    assert not {"credential", "s3.access-key-id", "s3.secret-access-key"} & set(output)


def test_only_the_vended_polars_output_asks_polaris_for_credentials() -> None:
    """Polaris answers 400 to a delegation it cannot vend, and PyIceberg asks unless the profile says otherwise."""
    template = (render_profiles.PROFILE_TEMPLATE_DIR / "polars.yml").read_text()
    outputs = yaml.safe_load(template.replace("{{PROFILE_NAME}}", "gold"))["gold"]["outputs"]

    assert outputs["runtime"]["header.X-Iceberg-Access-Delegation"] == "vended-credentials"
    assert "s3.access-key-id" not in outputs["runtime"]
    assert outputs["runtime_keyed"]["header.X-Iceberg-Access-Delegation"] is None
    assert "s3.access-key-id" in outputs["runtime_keyed"]


def test_the_duckdb_profile_holds_no_credential_and_no_stage_default(tmp_path: Path) -> None:
    output = yaml.safe_load(render_profiles.render_profile(_gold_project(tmp_path), adapter="duckdb"))["gold"][
        "outputs"
    ]["runtime"]
    (secret,) = output["secrets"]
    (attach,) = output["attach"]
    (plugin,) = output["plugins"]

    token = "{{ env_var('OPENLAKEFORGE_POLARIS_TOKEN', '') }}"
    assert secret == {"type": "iceberg", "name": "openlakeforge_catalog", "token": token}
    assert attach["options"]["access_delegation_mode"] == "vended_credentials"
    assert plugin["module"] == "openlakeforge_runtime.dbt.duckdb_iceberg"
    assert plugin["config"]["token"] == token
    assert plugin["config"]["header.X-Iceberg-Access-Delegation"] == "vended-credentials"
    uri = "{{ env_var('OPENLAKEFORGE_CATALOG_REST_URI') }}"
    assert attach["options"]["endpoint"] == plugin["config"]["uri"] == uri
    assert not {"credential", "s3.access-key-id", "s3.secret-access-key"} & set(plugin["config"])


def test_duckdb_keyed_output_uses_the_polars_keyed_catalog_settings(tmp_path: Path) -> None:
    """One logic for bucket credentials: DuckDB's keyed writes use exactly Polars's keyed catalog settings."""
    outputs = yaml.safe_load(render_profiles.render_profile(_gold_project(tmp_path), adapter="duckdb"))["gold"][
        "outputs"
    ]
    polars = yaml.safe_load(
        (render_profiles.PROFILE_TEMPLATE_DIR / "polars.yml").read_text().replace("{{PROFILE_NAME}}", "gold")
    )["gold"]["outputs"]["runtime_keyed"]
    keyed = outputs["runtime_keyed"]
    (plugin,) = keyed["plugins"]
    (attach,) = keyed["attach"]
    catalog_secret, storage_secret = keyed["secrets"]

    shared = {key: value for key, value in polars.items() if key.startswith(("s3.", "header."))}
    assert {key: plugin["config"][key] for key in shared} == shared
    assert attach["options"]["access_delegation_mode"] == "none"
    assert catalog_secret == outputs["runtime"]["secrets"][0]
    assert storage_secret["type"] == "s3" and storage_secret["key_id"] == polars["s3.access-key-id"]
    # The vended output names no key and keeps asking Polaris for credentials.
    assert len(outputs["runtime"]["secrets"]) == 1
    assert outputs["runtime"]["attach"][0]["options"]["access_delegation_mode"] == "vended_credentials"
    assert {k: v for k, v in keyed.items() if k not in {"secrets", "attach", "plugins"}} == {
        k: v for k, v in outputs["runtime"].items() if k not in {"secrets", "attach", "plugins"}
    }
