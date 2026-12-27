"""The SeaweedFS cleanup of unfinished multipart uploads runs, and spares an upload younger than 7 days.

Removing an old upload cannot be waited out. Local only: the CronJob comes with the SeaweedFS module.
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid

from olf.common import log
from olf.infra.deployment.alert_job import job_outcome
from olf.infra.e2e._artifacts import ops_bucket_client
from olf.infra.e2e._shell import E2EConfig, E2EError, kubectl

CRONJOB = "seaweedfs-upload-cleanup"
JOB_TIMEOUT_SECONDS = 600.0


def check_upload_cleanup(cfg: E2EConfig) -> None:
    """A Job made from the CronJob succeeds, and a young unfinished upload is still there afterwards."""
    log.step("Checking the cleanup of unfinished multipart uploads...")
    key = f"olf-e2e-uploads-{uuid.uuid4().hex[:8]}/young"
    with ops_bucket_client(cfg) as (client, bucket):
        upload_id = client.create_multipart_upload(Bucket=bucket, Key=key)["UploadId"]
        try:
            client.upload_part(Bucket=bucket, Key=key, UploadId=upload_id, PartNumber=1, Body=b"unfinished")
            _run_cleanup(cfg)
            uploads = client.list_multipart_uploads(Bucket=bucket, Prefix=key).get("Uploads", [])
            if upload_id not in [upload["UploadId"] for upload in uploads]:
                raise E2EError(f"the cleanup removed the upload of {key}, which was only just started")
        finally:
            # Already gone when the cleanup removed it: that error must not hide the one above.
            with contextlib.suppress(client.exceptions.NoSuchUpload):
                client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)


def _run_cleanup(cfg: E2EConfig) -> None:
    namespace = cfg.platform_namespace
    name = f"{CRONJOB}-e2e-{uuid.uuid4().hex[:6]}"
    kubectl(cfg, ["create", "job", name, f"--from=cronjob/{CRONJOB}", "-n", namespace])
    try:
        deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
        while True:
            job = json.loads(kubectl(cfg, ["get", "job", name, "-n", namespace, "-o", "json"], capture=True))
            # `status.failed` counts pods, and this Job retries: only its Failed condition is final.
            failed = any(
                c.get("type") == "Failed" and c.get("status") == "True" for c in job["status"].get("conditions", [])
            )
            if job_outcome(job) == "succeeded":
                return
            if failed or time.monotonic() >= deadline:
                tail = kubectl(cfg, ["logs", f"job/{name}", "-n", namespace, "--tail=30"], capture=True)
                raise E2EError(f"{name} did not succeed:\n{tail}")
            time.sleep(3)
    finally:
        kubectl(cfg, ["delete", "job", name, "-n", namespace, "--ignore-not-found", "--wait=false"])
