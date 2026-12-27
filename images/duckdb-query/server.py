"""Serve DuckDB over Quack on 127.0.0.1:9494, then lock the instance (#888).

The order matters and is the point of this file: `quack_serve` fails once
`lock_configuration` is set, so serve first and lock last. The lock then
applies to every Quack session. No environment variable turns it off.
"""

from __future__ import annotations

import os
import re
import signal
import sys
import threading

import duckdb

QUACK_ADDRESS = "quack:127.0.0.1:9494"
EXTENSIONS = ("httpfs", "avro", "iceberg", "quack")
MIN_TOKEN_LENGTH = 16
DEFAULT_MEMORY_BYTES = 1 << 30


def memory_limit_mib() -> int:
    """60% of the cgroup's memory limit (1 GiB when unlimited): Quack buffers results."""
    limit = DEFAULT_MEMORY_BYTES
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path) as handle:
                value = handle.read().strip()
        except OSError:
            continue
        # cgroup v1 reports "no limit" as a number near 2**63; v2 as "max".
        if value.isdigit() and int(value) < 2**60:
            limit = int(value)
        break
    return max(64, limit * 6 // 10 >> 20)


def spill_limit_mib(volume_size: str) -> int | None:
    """80% of /tmp's size limit (a Kubernetes quantity in Mi or Gi), None when it is not one.

    Kubernetes evicts a pod whose /tmp outgrows the limit, and DuckDB's own
    default is 90% of the node's free disk, not of the volume.
    """
    match = re.fullmatch(r"(\d+)([MG])i", volume_size)
    if match is None:
        return None
    return int(match[1]) * (1024 if match[2] == "G" else 1) * 8 // 10


def main() -> int:
    token = os.environ.get("QUACK_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        print(f"QUACK_TOKEN must be at least {MIN_TOKEN_LENGTH} characters", file=sys.stderr)
        return 2
    directories = [d.strip() for d in os.environ.get("ALLOWED_DIRECTORIES", "").split(",") if d.strip()]
    if not directories:
        print("ALLOWED_DIRECTORIES is required (comma-separated)", file=sys.stderr)
        return 2
    spill_limit = spill_limit_mib(os.environ.get("TMP_SIZE", ""))
    if spill_limit is None:
        print("TMP_SIZE is required: the size limit of /tmp in Mi or Gi, such as 1Gi", file=sys.stderr)
        return 2

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    connection = duckdb.connect(
        config={
            "extension_directory": os.environ["DUCKDB_EXTENSION_DIRECTORY"],
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "allow_community_extensions": False,
            "threads": int(os.environ.get("DUCKDB_THREADS", "2")),
            "memory_limit": f"{memory_limit_mib()}MiB",
            "temp_directory": "/tmp/duckdb",
            "max_temp_directory_size": f"{spill_limit}MiB",
        }
    )
    for name in EXTENSIONS:
        connection.execute(f"LOAD {name}")
    connection.execute(f"CALL quack_serve('{QUACK_ADDRESS}', token => ?)", [token])
    # Quack's defaults let a large result and an open cursor exhaust the pod (#888).
    connection.execute("SET quack_server_stream_buffer_bytes = 67108864")
    connection.execute("SET quack_result_ttl = 120")
    connection.execute("SET quack_cache_max_rows = 10000")
    # The lock: only the listed directories are readable or writable, nothing
    # else is reachable, and no session can change any of it.
    connection.execute("SET allowed_directories = ?", [directories])
    connection.execute("SET enable_external_access = false")
    connection.execute("SET lock_configuration = true")

    print("ready", flush=True)
    stop.wait()
    return 0


if __name__ == "__main__":
    # os._exit: Quack's server threads would otherwise hold the process open.
    code = main()
    sys.stdout.flush()
    os._exit(code)
