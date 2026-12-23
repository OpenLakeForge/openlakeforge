"""The one place the platform API builds an S3 client."""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


def s3_client(
    endpoint_url: str | None,
    region: str,
    access_key: str,
    secret_key: str,
    *,
    connect_timeout: float = 5,
    read_timeout: float = 10,
    max_attempts: int = 2,
) -> S3Client:
    """A client with an explicit key and path-style addressing, because SeaweedFS serves buckets under one host.
    Creating it opens no connection."""
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name=region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(
            s3={"addressing_style": "path"},
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            retries={"max_attempts": max_attempts},
        ),
    )
