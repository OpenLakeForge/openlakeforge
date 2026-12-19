"""`olf jobs usage`: what a run used, and the smallest size of `jobs.yml` that holds it (#1944)."""

from __future__ import annotations

import json
import math
from typing import Any
from urllib.parse import quote

import typer
import yaml
from openlakeforge_core.job_profiles import PARTS, SIZES, JobSize, is_sized_by_jobs_yml

from olf.common.distribution import runtime_layout
from olf.common.job_sizing import load_size_catalog
from olf.common.log import fail
from olf.common.profile import Size
from olf.platform.output import table
from olf.platform.reads import JSON_OPTION, PROFILE_OPTION, STAGE_OPTION, _read, stage_path

# A part fits a size when the size's memory limit is this much above the part's peak.
HEADROOM = 1.2
_MIB = 1024 * 1024


def _mib(peak_bytes: float) -> float:
    return peak_bytes / _MIB


def suggest(answer: dict[str, Any], job: str, sizes: dict[str, JobSize]) -> tuple[dict[str, Any] | None, str]:
    """The `jobs.yml` entry for one stage that holds the run's memory peaks, or why there is none."""
    if answer["state"] != "available":
        return None, f"the usage is {answer['state']}: {answer['reason']}"
    parts = answer["parts"]
    if not parts:
        return None, "the run has no part with usage"
    if not is_sized_by_jobs_yml(job):
        return None, f"jobs.yml sizes only the project's jobs, and {job} has the platform's size"
    peaks = {}
    for part in PARTS:
        if part in parts:
            if parts[part]["memory_peak_bytes"] is None:
                return None, f"the {part} part has no memory peak"
            peaks[part] = _mib(parts[part]["memory_peak_bytes"]) * HEADROOM

    def misses(size: str) -> list[str]:
        return [part for part, need in peaks.items() if getattr(sizes[size], part).memory_limit_mb < need]

    for size in SIZES:
        if not misses(size):
            return {"size": size}, ""
    return {"size": "large", **{part: {"memory_limit_mb": math.ceil(peaks[part])} for part in misses("large")}}, ""


def _memory(value: float | None) -> str:
    return "-" if value is None else f"{_mib(value):.0f} MiB"


def _cpu(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def jobs_usage(
    job: str = typer.Argument(..., help="The Dagster job, as `olf jobs list` prints it."),
    stage: str = STAGE_OPTION,
    run: str = typer.Option("", "--run", help="This run, whatever its status; else the job's latest successful run."),
    as_json: bool = JSON_OPTION,
    profile_file: str = PROFILE_OPTION,
) -> None:
    """Show a run's peak memory and CPU per part, and the smallest size that holds its memory. Changes nothing."""
    if not run:
        runs = _read(profile_file, stage_path(stage, "runs"), {"job": job, "limit": 100})["runs"]
        run = next((item["run_id"] for item in runs if item["status"] == "SUCCESS"), "")
        if not run:
            raise typer.Exit(code=fail(f"{job} has no successful run among its last 100 on {stage}: pass --run"))
    answer = _read(profile_file, stage_path(stage, f"runs/{quote(run, safe='')}/usage"))
    if answer["job"] != job:
        raise typer.Exit(code=fail(f"run {run} is a run of {answer['job']}, not of {job}"))
    sizes = load_size_catalog(runtime_layout().distribution_root, Size.SMALL).sizes
    suggestion, why = suggest(answer, job, dict(sizes))
    if as_json:
        typer.echo(json.dumps({**answer, "suggestion": suggestion}, indent=2))
        return
    typer.echo(f"Run {answer['run_id']} of {job} on {stage}")
    rows = [
        [part, *(_memory(usage[f"memory_{kind}_bytes"]) for kind in ("peak", "request", "limit")),
         *(_cpu(usage[f"cpu_{kind}_cores"]) for kind in ("peak", "request", "limit"))]
        for part in PARTS
        if (usage := answer["parts"].get(part))
    ]  # fmt: skip
    typer.echo(
        table(["part", "memory peak", "memory request", "memory limit", "cpu peak", "cpu request", "cpu limit"], rows),
        nl=False,
    )
    typer.echo("Peaks come from samples every 30 s, so they are a lower bound.")
    if suggestion is None:
        typer.echo(f"No suggestion: {why}.")
        return
    entry = {"pipelines": {job: {"stages": {stage: suggestion}}}}
    typer.echo(
        f"Smallest size that holds every part's memory peak with {HEADROOM - 1:.0%} headroom (CPU has no limit, so "
        f"it takes no part), for lakehouse_code/jobs.yml:\n{yaml.safe_dump(entry, sort_keys=False)}", nl=False
    )  # fmt: skip
