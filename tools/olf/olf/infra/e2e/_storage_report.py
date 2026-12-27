"""The storage report agrees with a direct listing of the stage's Bronze bucket."""

from __future__ import annotations

from olf.common import log
from olf.infra.contracts import CONTRACT_STAGE_ENV
from olf.infra.e2e._isolation import stage_bucket_items
from olf.infra.e2e._shell import E2EConfig, E2EError, cfg_environ, load_provider_contracts_or_raise


def check_storage_report(cfg: E2EConfig) -> None:
    """Bronze, because only ingestion runs write it: the pipelines have finished, maintenance touches Silver and
    Gold, and a DEV stage has no running schedule. So the two listings see the same objects."""
    from olf.infra import storage_report

    contracts = load_provider_contracts_or_raise(cfg)
    stage = cfg_environ(cfg)[CONTRACT_STAGE_ENV]
    # The direct listing goes through SeaweedFS's own Service; the report is refused on azure.
    if not cfg.spec.seaweedfs or cfg.env == "azure" or not contracts["stages"][stage]["storage"].get("s3_service_name"):
        log.info("Skipping the storage report comparison: it lists the store directly only on a local SeaweedFS.")
        return
    log.step("Comparing the storage report with a direct listing of Bronze...")
    direct = stage_bucket_items(
        contracts, stage, ("bronze",), namespace=cfg.platform_namespace, environ=cfg.environ
    ).values()
    bronze = next(layer for layer in storage_report.run_report(cfg, stage=stage).layers if layer["layer"] == "bronze")
    listed = (len(direct), sum(item["Size"] for item in direct))
    reported = (bronze["objects"], bronze["bytes"])
    if not listed[0] or reported != listed:
        raise E2EError(f"Bronze: the report counts {reported} (objects, bytes), a direct listing {listed}.")
