"""Publishes a product run's evidence: its dbt artifacts and its quality manifest."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from dagster import DagsterEventType, failure_hook, success_hook
from openlakeforge_core.quality import MANIFEST_FILENAME, QualityManifest, QualityOutcome

from openlakeforge_runtime.dbt_build import merge_run_results
from openlakeforge_runtime.dbt_quality import dbt_quality_manifest, read_dbt_evidence
from openlakeforge_runtime.floe_quality import (
    FLOE_CHECK_IDS,
    FloeCheckEvidence,
    FloeEntityEvidence,
    floe_quality_manifest,
    read_entity_report,
)
from openlakeforge_runtime.openlakeforge_logging import log_event
from openlakeforge_runtime.s3_artifacts import read_json_uri, split_s3_uri, upload_file, upload_file_to_base_uri

if TYPE_CHECKING:
    from openlakeforge_runtime.product_dagster import ProductDefinitionSpec

_STAGE_ENV = "OPENLAKEFORGE_STAGE"


def _quality_manifest_hooks(spec: ProductDefinitionSpec, silver_inputs: tuple[str, ...]) -> set:
    """Hooks that publish the run's quality manifest after each step, failed or not.

    A Floe abort fails its step before the dbt step starts, so no single step sees both engines: each hook
    rebuilds the whole manifest from what the run holds so far and the last one wins, except that a record the
    run already published with a known outcome is never replaced by an unknown one (a report read that failed
    this time). The key carries the Dagster run id, so a rewrite only touches the same run's manifest.
    """

    @success_hook
    def publish_quality_manifest_on_success(context) -> None:
        _publish_quality_manifest(context, spec, silver_inputs)

    @failure_hook
    def publish_quality_manifest_on_failure(context) -> None:
        _publish_quality_manifest(context, spec, silver_inputs)

    return {publish_quality_manifest_on_success, publish_quality_manifest_on_failure}


def _publish_quality_manifest(context, spec: ProductDefinitionSpec, silver_inputs: tuple[str, ...]) -> None:
    """Upload what the run's Floe checks and dbt artifacts say. Never raises: losing this evidence must not
    turn a passing step red or replace the error of a failing one."""
    try:
        artifact_base = os.environ.get("OPENLAKEFORGE_ARTIFACT_BASE_URI")
        run_artifact_base = os.environ.get("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI")
        stage = os.environ.get(_STAGE_ENV)
        if not (artifact_base and stage):
            return
        common = {
            "stage": stage,
            "domain": spec.domain,
            "product": spec.product,
            "dagster_run_id": context.run_id,
            "observed_at": datetime.now(UTC),
        }
        results = list(
            floe_quality_manifest(**common, entities=_floe_entities(context, spec.domain, silver_inputs)).results
        )
        dbt = run_artifact_base and read_dbt_evidence(
            f"{run_artifact_base.rstrip('/')}/dbt/{spec.domain}/{spec.product}/{context.run_id}"
        )
        if dbt:
            results.extend(dbt_quality_manifest(**common, evidence=dbt).results)
        if not results:
            return
        manifest = QualityManifest(
            stage=stage,
            domain=spec.domain,
            product=spec.product,
            dagster_run_id=context.run_id,
            results=tuple(results),
            # Every product has a dbt step and it runs last, so its evidence being readable is what completes the run.
            complete=bool(dbt),
        )
        bucket = split_s3_uri(artifact_base)[0]
        manifest = _without_regressions(manifest, _published_manifest(bucket, manifest))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / MANIFEST_FILENAME
            path.write_text(manifest.to_json())
            # `ops_key` already carries the stage's `activations/<stage>/` prefix; only the bucket comes from the URI.
            upload_file(path, bucket=bucket, key=manifest.ops_key)
    except Exception as error:
        context.log.error(
            f"Could not publish the quality manifest of run {getattr(context, 'run_id', None)}: {error!r}"
        )


def _published_manifest(bucket: str, manifest: QualityManifest) -> QualityManifest | None:
    """What an earlier step of this run published, or None when there is none or it cannot be read."""
    try:
        return QualityManifest.from_json(json.dumps(read_json_uri(f"s3://{bucket}/{manifest.ops_key}")))
    except Exception:
        return None


def _without_regressions(fresh: QualityManifest, published: QualityManifest | None) -> QualityManifest:
    """`fresh`, keeping the published record wherever `fresh` knows less, and any record `fresh` lacks."""
    if published is None:
        return fresh
    merged = {r.identity: r for r in published.results}
    for result in fresh.results:
        earlier = merged.get(result.identity)
        if not (earlier and result.outcome is QualityOutcome.UNKNOWN and earlier.outcome is not QualityOutcome.UNKNOWN):
            # The first observation's time stays: a rewrite restamps every record with the clock of the later step,
            # and the same execution would otherwise reach a consumer under a second timestamp.
            merged[result.identity] = replace(result, observed_at=earlier.observed_at) if earlier else result
    return QualityManifest(
        stage=fresh.stage,
        domain=fresh.domain,
        product=fresh.product,
        dagster_run_id=fresh.dagster_run_id,
        results=tuple(merged.values()),
        complete=fresh.complete or published.complete,
    )


def _floe_entities(context, domain: str, silver_inputs: tuple[str, ...]) -> list[FloeEntityEvidence]:
    """The Floe check results this run's event log holds, per Silver table. A table whose step has not run
    has none and is left out, rather than reported unknown."""
    checks: dict[str, list[FloeCheckEvidence]] = {}
    for entry in context.instance.all_logs(context.run_id, of_type=DagsterEventType.ASSET_CHECK_EVALUATION):
        evaluation = entry.dagster_event.event_specific_data
        path = evaluation.asset_key.path
        if (
            len(path) == 2
            and path[0] == domain
            and path[1] in silver_inputs
            and evaluation.check_name in FLOE_CHECK_IDS
        ):
            checks.setdefault(path[1], []).append(FloeCheckEvidence.from_asset_check(evaluation))
    entities = []
    for name, evidence in checks.items():
        raw = (c.metadata.get("entity_report_uri") for c in evidence)
        uri = next((u for r in raw if isinstance(u := getattr(r, "value", r), str)), None)
        entities.append(FloeEntityEvidence(entity=name, checks=tuple(evidence), report=read_entity_report(uri)))
    return entities


def _retaining_artifacts_on_failure(
    context, spec: ProductDefinitionSpec, target_paths: list[Path], stream, *, baked_manifest: Path | None = None
):
    """Yield `stream`, uploading what dbt left behind if it raises.

    A failed build is the run whose manifest and run_results.json are needed most, and the pod is cleaned up
    afterwards. The dbt exception is what the caller must see, so a failing upload is logged and never replaces it.
    """
    try:
        yield from stream
    except Exception:
        try:
            with_results = [path for path in target_paths if (path / "run_results.json").exists()]
            if with_results:
                _upload_dbt_artifacts(context, spec, merge_run_results(with_results))
            # The failing invocation's manifest and log are the evidence; it lands after, so it wins those keys.
            if target_paths and target_paths[-1] not in with_results:
                _upload_dbt_artifacts(context, spec, target_paths[-1])
            without_results = [i for i, path in enumerate(target_paths, 1) if path not in with_results]
            uploaded_baked = False
            if baked_manifest is not None and not any((path / "manifest.json").exists() for path in target_paths):
                uploaded_baked = True
                # No invocation left a manifest (dbt never started, or died while parsing before writing one); the
                # quality reader needs one to name tests.
                _upload_run_file(context, spec, baked_manifest, "target/manifest.json")
            if not target_paths or without_results:
                _upload_incomplete_marker(
                    context, spec, len(target_paths), without_results, baked_manifest=uploaded_baked
                )
        except Exception as upload_error:
            context.log.error(f"Could not retain dbt artifacts of the failed build: {upload_error!r}")
        raise


def _upload_incomplete_marker(
    context, spec: ProductDefinitionSpec, invocations: int, without_results: list[int], *, baked_manifest: bool = False
) -> None:
    """Tell a reader of the prefix that the absence of run_results.json is a failure, not a missing upload.

    `baked_manifest` says the uploaded manifest is the image's stage-neutral one: it is baked with an empty schema
    prefix while Glue adds one at run time, so the tables it names are not the run's."""
    run_id = getattr(context, "run_id", None) or "unknown"
    marker = {
        "status": "artifacts_incomplete",
        "reason": "the dbt build failed and some invocations wrote no run_results.json",
        "dagster_run_id": run_id,
        "dbt_invocations": invocations,
        "generations_without_results": without_results,
    }
    if baked_manifest:
        marker["baked_manifest"] = True
    _upload_run_json(context, spec, "artifacts_incomplete.json", marker)


def _upload_selected_tests(context, spec: ProductDefinitionSpec, unique_ids: list[str]) -> None:
    """Record the tests this build was asked to run. Losing it only makes the quality manifest less complete,
    so a failing upload is logged and never stops the build."""
    try:
        _upload_run_json(context, spec, "selected_tests.json", {"selected_tests": unique_ids})
    except Exception as error:
        context.log.error(f"Could not record the selected dbt tests: {error!r}")


def _upload_run_json(context, spec: ProductDefinitionSpec, name: str, document: dict) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / name
        path.write_text(json.dumps(document))
        _upload_run_file(context, spec, path, name)


def _upload_run_file(context, spec: ProductDefinitionSpec, path: Path, name: str) -> None:
    base_uri = os.environ.get("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI")
    if not base_uri:
        return
    run_id = getattr(context, "run_id", None) or "unknown"
    upload_file_to_base_uri(path, base_uri=base_uri, relative_key=f"dbt/{spec.domain}/{spec.product}/{run_id}/{name}")


def _upload_dbt_artifacts(context, spec: ProductDefinitionSpec, target_path: Path) -> None:
    base_uri = os.environ.get("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI")
    if not base_uri:
        context.log.warning("OPENLAKEFORGE_RUN_ARTIFACT_BASE_URI is not set; skipping dbt artifact upload")
        return

    run_id = getattr(context, "run_id", None) or "unknown"
    # The run's own artifacts: dagster-dbt points DBT_TARGET_PATH and
    # DBT_LOG_PATH at a per-invocation directory, while target/manifest.json
    # is the stage-neutral one baked into the image.
    artifact_candidates = {
        "target/manifest.json": target_path / "manifest.json",
        "target/run_results.json": target_path / "run_results.json",
        "target/sources.json": target_path / "sources.json",
        "logs/dbt.log": target_path / "dbt.log",
    }

    for artifact, artifact_path in artifact_candidates.items():
        if not artifact_path.exists():
            continue
        relative_key = f"dbt/{spec.domain}/{spec.product}/{run_id}/{artifact}"
        uri = upload_file_to_base_uri(artifact_path, base_uri=base_uri, relative_key=relative_key)
        log_event(
            context.log,
            message="Uploaded dbt artifact",
            service="dagster",
            tool="dbt",
            domain=spec.domain,
            product=spec.product,
            dagster_run_id=run_id,
            asset_key=f"{spec.product}/dbt_gold_assets",
            artifact=artifact,
            uri=uri,
        )
