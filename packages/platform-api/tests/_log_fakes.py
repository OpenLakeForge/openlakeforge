"""An in-memory object store of log archives, and the records and runs the log tests put around it."""

from __future__ import annotations

import gzip
import io
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from _dagster_fakes import RUN
from botocore.exceptions import ClientError

DEV_BASE = "s3://ops/activations/dev/logs"


class ObjectStore:
    """list_objects_v2 and get_object over a dict of keys, as boto3 answers them; `fail` raises instead."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        # LastModified of the objects given one; the others are listed without it.
        self.modified: dict[str, datetime] = {}
        self.listed: list[str] = []
        self.opened: list[str] = []
        self.fail: Callable[[], Exception] | None = None
        # The key prefix the credential may list, as the object store enforces its grant; "" is the whole store.
        self.granted = ""

    def archive(self, key: str, records: list[dict[str, Any]], modified: datetime | None = None) -> None:
        body = gzip.compress("".join(json.dumps(record) + "\n" for record in records).encode())
        self.objects[("ops", key)] = body
        if modified is not None:
            self.modified[key] = modified

    def list_objects_v2(
        self, *, Bucket: str, Prefix: str = "", Delimiter: str = "", ContinuationToken: str = ""
    ) -> dict[str, Any]:
        if self.fail:
            raise self.fail()
        if not Prefix.startswith(self.granted):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "ListObjectsV2")
        self.listed.append(Prefix)
        keys = sorted(key for bucket, key in self.objects if bucket == Bucket and key.startswith(Prefix))
        nested = {key for key in keys if Delimiter and Delimiter in key.removeprefix(Prefix)}
        contents = [
            {"Key": key, **({"LastModified": self.modified[key]} if key in self.modified else {})}
            for key in keys
            if key not in nested
        ]
        prefixes = sorted({Prefix + key.removeprefix(Prefix).split(Delimiter)[0] + Delimiter for key in nested})
        return {"Contents": contents, "CommonPrefixes": [{"Prefix": p} for p in prefixes], "IsTruncated": False}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.opened.append(Key)
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


RUN_ID = "8f1c2d4e-0b7a-4c55-9a10-2f6e7a3b9c01"


def _v2(time: str, message: str, namespace: str = "olf-dev", **fields: Any) -> dict[str, Any]:
    return {
        "schema": "openlakeforge.k8s_log.v2",
        "time": time,
        "stage": "dev",
        "namespace": namespace,
        "pod": "dagster-run-8f1c2d4e-x7k2p",
        "container": "runner",
        "container_id": "3f9c",
        "stream": "stderr",
        "message": message,
        "missing": ["product"],
        "dedup_key": f"3f9c:{time}:{message}",
        **fields,
    }


def _seconds(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


def windowed_run(start: str | None, end: str | None, created: str = "2026-10-30T23:49:00+00:00") -> dict[str, Any]:
    return {
        **RUN,
        "runId": RUN_ID,
        "status": "FAILURE" if end else "STARTED",
        "creationTime": _seconds(created),
        "startTime": _seconds(start) if start else None,
        "endTime": _seconds(end) if end else None,
    }
