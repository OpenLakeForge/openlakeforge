"""A dlt pipeline that loads one source into the stage's own Bronze bucket.

For sources that are real dlt sources (an API, a database) rather than the
CSV fixtures `openlakeforge_runtime.bronze_csv` uploads. dlt keeps a pipeline's incremental
state in its destination, so state lives in the stage's own bucket under a
stage-named pipeline: a DEV run can never move PROD's cursor. The
working directory is fresh on every run; the state is restored from the
bucket, not from a pod's disk.
"""

from __future__ import annotations

import inspect
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from importlib import import_module
from pathlib import Path
from typing import Any

import dlt
from openlakeforge_core import load_source

from openlakeforge_runtime.bronze_csv import BronzeLoadResult

__all__ = ["load_dlt_source"]

# orjson, which dlt writes rows with, can write past its buffer from about 30 lists directly inside one
# another (CVE-2026-120506, no fixed release). Delete this limit and its check once the lock has a fixed orjson.
MAX_NESTED_LISTS = 16


def _refuse_deep_lists(value: Any, lists: int = 0) -> Any:
    """`value` unchanged, or an error when it holds more than `MAX_NESTED_LISTS` lists directly inside one another.

    An object in between resets the count, as it does in orjson.
    shortcut: does not look inside models or dataclasses, extend it if a connector yields them with free-form fields.
    """
    children: Iterable[Any]
    if isinstance(value, dict):
        children, lists = value.values(), 0
    elif isinstance(value, list | tuple):
        children, lists = value, lists + 1
        if lists > MAX_NESTED_LISTS:
            raise ValueError(f"a row holds more than {MAX_NESTED_LISTS} lists directly inside one another")
    else:
        return value
    for child in children:
        if isinstance(child, dict | list | tuple):
            _refuse_deep_lists(child, lists)
    return value


def _declared_cursor(resource: Any) -> str | None:
    wrapper = resource.incremental
    if wrapper is None:
        return None
    if wrapper.incremental is not None:
        return wrapper.incremental.cursor_path
    # dlt binds a cursor declared as the resource function's default argument,
    # its usual idiom, only when the resource runs; before that the signature
    # is the only place it is visible.
    argument = wrapper.get_incremental_arg(inspect.signature(resource._pipe.gen))
    return argument.default.cursor_path if argument is not None else None


def bronze_pipeline(source: str, *, environ: Mapping[str, str] | None = None, bucket_url: str | None = None) -> Any:
    """The source's pipeline; files land at `<bucket>/<source>/<resource>/`, where Floe reads Bronze.

    `bucket_url` replaces the stage's bucket, for a run against another
    filesystem; the stage still names the pipeline and so its state.
    """
    env = os.environ if environ is None else environ

    def required(name: str) -> str:
        value = env.get(name, "").strip()
        if not value:
            raise RuntimeError(f"{name} is not set; the stage activation must provide it for Bronze loads.")
        return value

    stage = required("OPENLAKEFORGE_STAGE")
    destination = bucket_url or f"s3://{required('OPENLAKEFORGE_STORAGE_BRONZE_BUCKET')}"
    # Only what the stage sets: unset keys leave dlt on the pod's default AWS
    # credential chain, which is how a cloud workload identity is picked up.
    credentials = {
        field: value
        for field, name in (
            ("endpoint_url", "AWS_ENDPOINT_URL_S3"),
            ("region_name", "OPENLAKEFORGE_STORAGE_REGION"),
            ("aws_access_key_id", "AWS_ACCESS_KEY_ID"),
            ("aws_secret_access_key", "AWS_SECRET_ACCESS_KEY"),
        )
        if (value := env.get(name, "").strip())
    }
    # dlt's default layout, `<resource>/<load_id>.<file_id>.<ext>`, sorts batches
    # oldest first. Floe orders pending files by URI and, for a key that repeats
    # across them, merges the latest file's row, so a layout must keep that order.
    pipeline = dlt.pipeline(
        pipeline_name=f"{stage}__{source}",
        pipelines_dir=tempfile.mkdtemp(prefix=f"olf-dlt-{source}-"),
        destination=dlt.destinations.filesystem(
            bucket_url=destination,
            credentials=credentials if destination.startswith("s3://") else None,
        ),
        dataset_name=source,
    )
    # dlt wraps normalize and load in `signals.intercepted_signals()`, which replaces Dagster's SIGTERM handler
    # and clears its own flag on exit. A transient error raised in that window would then be retried by
    # `call_with_transient_retry` while the run is meant to stop, so leave the signal to Dagster, which raises
    # `DagsterExecutionInterruptedError`. Set on this pipeline's config: dlt 1.29.0 has no constructor argument for
    # it, and `RUNTIME__INTERCEPT_SIGNALS` in the environment would leak into every other dlt pipeline in the process.
    pipeline.config.runtime.intercept_signals = False
    return pipeline


def load_dlt_source(
    source: str,
    dlt_source: Any,
    resources: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    bucket_url: str | None = None,
    lakehouse_root: Path | None = None,
) -> dict[str, BronzeLoadResult]:
    """Load `resources` of `dlt_source` into Bronze as `source.yaml` declares them.

    A `full` resource replaces its Bronze files on every run. An `incremental`
    one appends the rows past its cursor's last value as new files; the
    connector declares the cursor with `dlt.sources.incremental`, on the column
    the descriptor names. Nothing here drops Bronze: a full refresh rebuilds
    Silver and Gold from the batches already landed, so the cursor and every
    file survive it. A row with more than `MAX_NESTED_LISTS` lists directly inside
    one another fails the load.

    The loader contract is `load_<source>_entities_to_bronze(resources)`.
    """
    # The project imported as `lakehouse_code`: beside openlakeforge_runtime/ in the image, but a
    # separate root when olf checks a customer project against the distribution.
    # `__file__` is None only for namespace packages; `lakehouse_code` is a regular package.
    root = lakehouse_root or Path(import_module("lakehouse_code").__file__).resolve().parent  # type: ignore[arg-type]
    declared = load_source(root / "bronze" / source / "source.yaml")
    selected = dlt_source.with_resources(*resources)
    for name in resources:
        load = declared.load_of(name)
        resource = selected.resources[name]
        resource.add_map(_refuse_deep_lists)
        if not load.incremental:
            resource.apply_hints(write_disposition="replace")
            continue
        cursor = _declared_cursor(resource)
        if cursor != load.cursor:
            raise RuntimeError(
                f"{source}/{name} is incremental on {load.cursor!r} in source.yaml, but the connector's "
                f"dlt.sources.incremental cursor is {cursor!r}"
            )
        resource.apply_hints(write_disposition="append", primary_key=list(load.primary_key))

    pipeline = bronze_pipeline(source, environ=environ, bucket_url=bucket_url)
    info = pipeline.run(selected, loader_file_format="parquet")
    row_counts = pipeline.last_trace.last_normalize_info.row_counts
    destination = pipeline.destination_client().config.bucket_url.rstrip("/")
    load_id = info.loads_ids[-1] if info.loads_ids else "none"
    return {
        name: BronzeLoadResult(
            entity=name,
            rows=row_counts.get(name, 0),
            uri=f"{destination}/{source}/{name}/",
            source_file=f"{pipeline.pipeline_name} load {load_id}",
        )
        for name in resources
    }
