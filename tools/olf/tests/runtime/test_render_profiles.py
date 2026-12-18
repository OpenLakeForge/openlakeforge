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
    assert "type: spark" in (baked / "spark/profiles.yml").read_text(encoding="utf-8")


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
    ("engine", "subdir"),
    [(None, "."), ("trino", "."), ("polars", "polars"), ("duckdb", "duckdb"), ("spark", "spark")],
)
def test_a_pod_reads_the_profile_of_its_compute_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: str | None, subdir: str
) -> None:
    monkeypatch.setenv(render_profiles.PROFILES_DIR_ENV, str(tmp_path))
    monkeypatch.delenv("OPENLAKEFORGE_CATALOG_TYPE", raising=False)
    monkeypatch.setattr(render_profiles, "_installed", lambda name: True)
    monkeypatch.setattr(render_profiles, "SPARK_JARS_DIR", tmp_path)
    if engine is None:
        monkeypatch.delenv(render_profiles.COMPUTE_ENGINE_ENV, raising=False)
    else:
        monkeypatch.setenv(render_profiles.COMPUTE_ENGINE_ENV, engine)

    assert render_profiles.resolve_profiles_dir() == tmp_path / subdir


@pytest.mark.parametrize(
    ("engine", "catalog_type", "message"),
    [
        ("flink", "rest", "Unsupported OPENLAKEFORGE_COMPUTE_ENGINE 'flink'"),
        ("polars", "glue", "not 'glue'"),
        ("polars", "rest", "needs dbt-polars"),
        ("duckdb", "glue", "not 'glue'"),
        ("duckdb", "rest", "needs dbt-duckdb"),
        ("spark", "glue", "not 'glue'"),
        ("spark", "rest", "COMPUTE_ENGINES=spark"),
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


def test_every_duckdb_output_turns_off_the_progress_bar(tmp_path: Path) -> None:
    profile = yaml.safe_load(render_profiles.render_profile(_gold_project(tmp_path), adapter="duckdb"))
    outputs = profile["gold"]["outputs"]

    assert all(output["settings"]["enable_progress_bar"] is False for output in outputs.values())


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


def test_the_spark_profile_holds_no_credential_and_no_stage_default(tmp_path: Path) -> None:
    output = yaml.safe_load(render_profiles.render_profile(_gold_project(tmp_path), adapter="spark"))["gold"][
        "outputs"
    ]["runtime"]
    spark = output["server_side_parameters"]
    catalog = f"spark.sql.catalog.{spark['spark.sql.defaultCatalog']}"

    assert output["method"] == "session"
    assert spark["spark.ui.showConsoleProgress"] == "false"  # it would corrupt the JSON log dagster-dbt parses
    assert spark[f"{catalog}.token"] == "{{ env_var('OPENLAKEFORGE_POLARIS_TOKEN', '') }}"
    assert spark[f"{catalog}.uri"] == "{{ env_var('OPENLAKEFORGE_CATALOG_REST_URI') }}"
    assert spark[f"{catalog}.warehouse"] == "{{ env_var('OPENLAKEFORGE_CATALOG_NAME') }}"
    assert spark[f"{catalog}.header.X-Iceberg-Access-Delegation"] == "vended-credentials"
    assert not [key for key in spark if key.endswith(("credential", "access-key-id", "secret-access-key"))]
    for jar in spark["spark.jars"].split(","):
        assert Path(jar).parent == render_profiles.SPARK_JARS_DIR


@pytest.mark.parametrize(
    ("v2", "v1", "heap"),
    [
        ("4294967296\n", None, "2457m"),
        ("max\n", None, "1g"),
        (None, "4294967296\n", "2457m"),  # cgroup v1 only
        (None, "9223372036854771712\n", "1g"),  # cgroup v1's "no limit"
        (None, None, "1g"),
    ],
)
def test_spark_takes_sixty_percent_of_the_pod_memory_for_its_heap(
    tmp_path: Path, v2: str | None, v1: str | None, heap: str
) -> None:
    paths = (tmp_path / "memory.max", tmp_path / "memory.limit_in_bytes")
    for path, limit in zip(paths, (v2, v1), strict=True):
        if limit is not None:
            path.write_text(limit, encoding="utf-8")

    assert render_profiles.spark_driver_memory(paths) == heap


def test_only_a_spark_pod_gets_a_driver_heap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(render_profiles.SPARK_DRIVER_MEMORY_ENV, raising=False)
    monkeypatch.setenv(render_profiles.COMPUTE_ENGINE_ENV, "trino")
    assert render_profiles.SPARK_DRIVER_MEMORY_ENV not in render_profiles.dbt_environment()

    monkeypatch.setenv(render_profiles.COMPUTE_ENGINE_ENV, "spark")
    assert render_profiles.SPARK_DRIVER_MEMORY_ENV in render_profiles.dbt_environment()

    monkeypatch.setenv(render_profiles.SPARK_DRIVER_MEMORY_ENV, "3g")
    assert render_profiles.SPARK_DRIVER_MEMORY_ENV not in render_profiles.dbt_environment()


@pytest.mark.parametrize(
    ("engine", "configured", "executable"),
    [
        ("trino", "dbt-ol", "dbt-ol"),
        ("spark", "dbt-ol", "dbt"),
        ("spark", "/opt/dbt", "/opt/dbt"),
        ("spark", None, "dbt"),
    ],
)
def test_spark_builds_with_plain_dbt_because_dbt_ol_refuses_a_session_connection(
    monkeypatch: pytest.MonkeyPatch, engine: str, configured: str | None, executable: str
) -> None:
    monkeypatch.setenv(render_profiles.COMPUTE_ENGINE_ENV, engine)
    if configured is None:
        monkeypatch.delenv("OPENLAKEFORGE_DBT_EXECUTABLE", raising=False)
    else:
        monkeypatch.setenv("OPENLAKEFORGE_DBT_EXECUTABLE", configured)

    assert render_profiles.dbt_executable() == executable
