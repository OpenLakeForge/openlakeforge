from __future__ import annotations

import argparse
import os
import re
import subprocess
from importlib import metadata
from pathlib import Path

# The project root is an input, never derived from where this module is installed.
PROJECT_ROOT_ENV = "OPENLAKEFORGE_PROJECT_ROOT"
PROFILE_TEMPLATE_DIR = Path(__file__).resolve().parent / "profiles"
# Where the image bakes the profile and the code location reads it: outside
# lakehouse_code/, so it never enters a project revision.
BAKED_PROFILES_SUBDIR = Path("generated") / "dbt-profiles"
# A check of a customer project renders that project's profiles elsewhere:
# the distribution's baked file names only the products it was built with.
PROFILES_DIR_ENV = "OPENLAKEFORGE_DBT_PROFILES_DIR"
# Each product's packages.yml names the shared openlakeforge_dbt package
# through this variable, because a path relative to the product cannot name
# the installed distribution from a customer repository. Every dbt
# command renders packages.yml, so whatever runs dbt sets it to this
# distribution's own.
PACKAGES_DIR_ENV = "OPENLAKEFORGE_DBT_PACKAGES_DIR"
DBT_PACKAGES_DIR = Path(__file__).resolve().parent
# A template per compute engine, whose stage values stay env_var() references.
DEFAULT_ADAPTER = "trino"
# `spec.compute.engine`, set by activation: what builds Gold on this pod. Queries go to `spec.query.engine`.
COMPUTE_ENGINE_ENV = "OPENLAKEFORGE_COMPUTE_ENGINE"
# The engines that compute inside the dbt process, in a Job per product, and reach storage only with vended credentials.
IN_PROCESS_ENGINES = ("polars", "duckdb", "spark")
# The dbt adapter each of them but Spark needs; Spark also needs a JVM and its jars (checked in compute_engine).
_IN_POD_ADAPTERS = {"duckdb": "dbt-duckdb", "polars": "dbt-polars"}
# Where images/project-code/Dockerfile puts the Iceberg jars when it installs Spark.
SPARK_JARS_DIR = Path("/opt/spark-jars")
SPARK_DRIVER_MEMORY_ENV = "OPENLAKEFORGE_SPARK_DRIVER_MEMORY"
SPARK_DEFAULT_DRIVER_MEMORY = "1g"
_CGROUP_LIMITS = (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"))

# The bake parse never connects, but the profile reads these with no
# default, so it needs values. They are deliberately no stage's: the image
# serves every stage, and each run re-parses with its pod's own values
# (dagster-dbt gives every invocation a fresh target path).
PARSE_PLACEHOLDERS = {
    "OPENLAKEFORGE_QUERY_TRINO_HOST": "stage-query-host",
    "OPENLAKEFORGE_QUERY_TRINO_PORT": "8080",
    "OPENLAKEFORGE_DBT_TRINO_USER": "stage-query-user",
    "OPENLAKEFORGE_CATALOG_NAME": "stage_catalog",
    "OPENLAKEFORGE_CATALOG_SCHEMA_PREFIX": "",
    "OPENLAKEFORGE_CATALOG_REST_URI": "http://stage-catalog-host/api/catalog",
}


def project_root() -> Path:
    """The directory holding `lakehouse_code/`: `OPENLAKEFORGE_PROJECT_ROOT`, else the working directory."""
    return Path(os.environ.get(PROJECT_ROOT_ENV) or Path.cwd())


def baked_profiles_dir() -> Path:
    return project_root() / BAKED_PROFILES_SUBDIR


def compute_engine() -> str:
    """The stage's compute engine, refused where it cannot run rather than at the first table."""
    engine = os.environ.get(COMPUTE_ENGINE_ENV) or DEFAULT_ADAPTER
    if engine not in supported_adapters():
        raise ValueError(f"Unsupported {COMPUTE_ENGINE_ENV} {engine!r}. Supported: {', '.join(supported_adapters())}.")
    catalog_type = os.environ.get("OPENLAKEFORGE_CATALOG_TYPE") or "rest"
    if engine in IN_PROCESS_ENGINES and catalog_type != "rest":
        raise ValueError(f"The {engine} compute engine needs a Polaris REST catalog, not {catalog_type!r}.")
    adapter = _IN_POD_ADAPTERS.get(engine)
    if adapter and not _installed(adapter):
        raise ValueError(f"The {engine} compute engine needs {adapter}, which this project-code image does not have.")
    if engine == "spark" and not (_installed("dbt-spark") and _installed("pyspark") and SPARK_JARS_DIR.is_dir()):
        raise ValueError(
            "The spark compute engine needs Spark, which this project-code image does not install: "
            "build it with COMPUTE_ENGINES=spark (olf does for a profile whose compute engine is spark)."
        )
    return engine


def container_memory_limit(paths: tuple[Path, ...] = _CGROUP_LIMITS) -> int | None:
    """The pod's memory limit in bytes, or None where none is set. Reads cgroup v2, then v1."""
    for path in paths:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        # "max" (v2) or a number near 2**63 (v1) means no limit.
        if value.isdigit() and int(value) < 2**60:
            return int(value)
        return None
    return None


def spark_driver_memory(cgroup_limits: tuple[Path, ...] = _CGROUP_LIMITS) -> str:
    """60% of the pod's memory limit for Spark's heap: its off-heap buffers need the rest (measured, #880)."""
    limit = container_memory_limit(cgroup_limits)
    return SPARK_DEFAULT_DRIVER_MEMORY if limit is None else f"{limit * 6 // 10 // 2**20}m"


def _installed(distribution: str) -> bool:
    try:
        metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return False
    return True


def resolve_profiles_dir() -> Path:
    return engine_profiles_dir(Path(os.environ.get(PROFILES_DIR_ENV) or baked_profiles_dir()), compute_engine())


def engine_profiles_dir(profiles_dir: Path, engine: str) -> Path:
    """One image serves every engine, so each has its own baked profiles.yml; Trino's is at the root."""
    return profiles_dir if engine == DEFAULT_ADAPTER else profiles_dir / engine


def dbt_environment() -> dict[str, str]:
    """The variables a dbt invocation needs: the distribution's package, and on Spark the heap that fits the pod."""
    env = {PACKAGES_DIR_ENV: str(DBT_PACKAGES_DIR)}
    if os.environ.get(COMPUTE_ENGINE_ENV) == "spark" and not os.environ.get(SPARK_DRIVER_MEMORY_ENV):
        env[SPARK_DRIVER_MEMORY_ENV] = spark_driver_memory()
    return env


def dbt_executable() -> str:
    """The dbt CLI for Gold: on Spark plain dbt, since dbt-ol refuses a `session` connection and fails the build."""
    executable = os.environ.get("OPENLAKEFORGE_DBT_EXECUTABLE", "dbt-ol")
    if os.environ.get(COMPUTE_ENGINE_ENV) == "spark" and Path(executable).name == "dbt-ol":
        return "dbt"
    return executable


def gold_project_dir(gold_root: Path) -> Path | None:
    """The Gold dbt project (ADR 0004): `gold_root` itself, when it holds one."""
    return gold_root if (gold_root / "dbt_project.yml").is_file() else None


def product_names(gold_root: Path) -> list[str]:
    """Each product's folder under `models/`; `_`-prefixed folders, such as `_sources`, are shared."""
    models = gold_root / "models"
    if not models.is_dir():
        return []
    return sorted(path.name for path in models.iterdir() if path.is_dir() and not path.name.startswith(("_", ".")))


def profile_name(project_dir: Path) -> str:
    dbt_project = project_dir / "dbt_project.yml"
    name = _read_dbt_project_field(dbt_project, "profile") or _read_dbt_project_field(dbt_project, "name")
    if not name:
        raise ValueError(f"Cannot determine dbt profile name from {dbt_project}")
    return name


def supported_adapters() -> list[str]:
    return sorted(path.stem for path in PROFILE_TEMPLATE_DIR.glob("*.yml"))


def render_profile(project_dir: Path, adapter: str = DEFAULT_ADAPTER) -> str:
    project_dir = project_dir.resolve()
    template_path = PROFILE_TEMPLATE_DIR / f"{adapter}.yml"
    if not template_path.is_file():
        raise ValueError(f"Unsupported dbt adapter {adapter!r}. Supported: {', '.join(supported_adapters())}.")

    return template_path.read_text(encoding="utf-8").replace("{{PROFILE_NAME}}", profile_name(project_dir))


def write_profile(project_dir: Path, output_dir: Path, adapter: str = DEFAULT_ADAPTER) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    profile_path = output_dir / "profiles.yml"
    profile_path.write_text(render_profile(project_dir, adapter=adapter), encoding="utf-8")
    return profile_path


def bake_manifest(project_dir: Path, profiles_dir: Path, dbt: str = "dbt") -> Path:
    """Parse a stage-neutral manifest into the project's target/."""
    env = {**dbt_environment(), **os.environ, **PARSE_PLACEHOLDERS}
    subprocess.run([dbt, "deps", "--project-dir", str(project_dir)], check=True, env=env)
    subprocess.run(
        [dbt, "parse", "--project-dir", str(project_dir), "--profiles-dir", str(profiles_dir), "--no-partial-parse"],
        check=True,
        env=env,
    )
    # dagster-dbt seeds each run's target path with this file, and a partial
    # parse could keep placeholder relations; without it every run parses
    # in full with its own stage's values. --no-partial-parse above likewise
    # keeps a target/ copied in from a workstation from steering the bake.
    (project_dir / "target" / "partial_parse.msgpack").unlink(missing_ok=True)
    return project_dir / "target" / "manifest.json"


def ensure_baked_manifest(project_dir: Path, profiles_dir: Path | None = None) -> Path:
    """Return the image's manifest, baking one where none was (a checkout).

    The profile is ensured either way: runs read it from `profiles_dir`, and a
    checkout can hold a manifest from `olf check dbt` without one.
    """
    profiles_dir = profiles_dir or resolve_profiles_dir()
    if not (profiles_dir / "profiles.yml").is_file():
        write_profile(project_dir, profiles_dir, adapter=compute_engine())
    manifest_path = project_dir / "target" / "manifest.json"
    if manifest_path.is_file():
        return manifest_path
    return bake_manifest(project_dir, profiles_dir)


def _read_dbt_project_field(path: Path, field: str) -> str | None:
    pattern = re.compile(rf"^\s*{re.escape(field)}\s*:\s*[\"']?([^\"'#]+)[\"']?\s*(?:#.*)?$")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1).strip()
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Render the OpenLakeForge dbt profile and bake the Gold manifest.")
    parser.add_argument("--project-dir", type=Path, help="The dbt project; default lakehouse_code/gold.")
    parser.add_argument("--root", type=Path, help=f"Project root; default ${PROJECT_ROOT_ENV}, else the working dir.")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--bake", action="store_true", help="Also resolve and parse the project's manifest.")
    args = parser.parse_args()

    root = args.root.resolve() if args.root else project_root()
    output_dir = args.output_dir or root / BAKED_PROFILES_SUBDIR
    project_dir = args.project_dir.resolve() if args.project_dir else gold_project_dir(root / "lakehouse_code" / "gold")
    if project_dir is None:
        raise SystemExit("ERROR: no Gold dbt project at lakehouse_code/gold/dbt_project.yml.")

    for engine in supported_adapters():
        print(f"Rendered {write_profile(project_dir, engine_profiles_dir(output_dir, engine), adapter=engine)}")
    if args.bake:
        print(f"dbt manifest baked at {bake_manifest(project_dir, output_dir)}")


if __name__ == "__main__":
    main()
