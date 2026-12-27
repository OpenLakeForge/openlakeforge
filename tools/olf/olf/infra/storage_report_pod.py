"""Run inside the stage's user-code pod by `storage_report`: `python -c <this text> <targets>`, its result as the
last line.

olf sends this file's text to the pod, so no project image carries it.
"""

from __future__ import annotations

import json
import sys
from typing import Any

MIB = 1024 * 1024
# (name, size the range ends below)
SIZE_RANGES = (
    ("under_1_mib", MIB),
    ("1_to_16_mib", 16 * MIB),
    ("16_to_128_mib", 128 * MIB),
    ("128_mib_and_over", None),
)


def measure(client: Any, *, bucket: str, prefix: str, uploads: bool) -> dict[str, Any]:
    """Totals of what `bucket` lists under `prefix`, added up page by page: a bucket may hold millions of objects."""
    from botocore.exceptions import ClientError

    objects = total = 0
    sizes = {name: {"objects": 0, "bytes": 0} for name, _ in SIZE_RANGES}
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            size = item["Size"]
            name = next(name for name, below in SIZE_RANGES if below is None or size < below)
            objects += 1
            total += size
            sizes[name]["objects"] += 1
            sizes[name]["bytes"] += size
    unfinished = None
    if uploads:
        pages = client.get_paginator("list_multipart_uploads").paginate(Bucket=bucket, Prefix=prefix)
        try:
            unfinished = sum(len(page.get("Uploads", [])) for page in pages)
        except ClientError as error:
            # Listing uploads is a right of its own on some stores (Scaleway), and the sizes do not need it.
            if error.response["Error"]["Code"] != "AccessDenied":
                raise
    return {"bytes": total, "objects": objects, "file_sizes": sizes, "unfinished_uploads": unfinished}


def report(targets: list[dict[str, Any]]) -> dict[str, Any]:
    """`{"layers": [...]}`, or `{"error": ...}` for the first bucket that cannot be listed: never a zero for it."""
    from botocore.exceptions import BotoCoreError, ClientError
    from openlakeforge_runtime.s3_artifacts import s3_client

    client = s3_client()
    layers = []
    for target in targets:
        bucket, prefix = target["bucket"], target["prefix"]
        try:
            figures = measure(client, bucket=bucket, prefix=prefix, uploads=target["uploads"])
        except (BotoCoreError, ClientError) as error:
            return {"error": f"could not list the {target['layer']} bucket {bucket!r}: {error}"}
        layers.append({"layer": target["layer"], "bucket": bucket, "prefix": prefix, **figures})
    return {"layers": layers}


if __name__ == "__main__":
    print(json.dumps(report(json.loads(sys.argv[1]))))
