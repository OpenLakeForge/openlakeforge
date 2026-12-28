"""The log collector's spool probe (ADR 0022, decision 2): the sidecar that measures the S3 output's `store_dir`.

It runs next to Fluent Bit in the collector pod, reads the shared state volume read-only and serves two numbers per
stage over HTTP: the age of the oldest file and the bytes held, plus whether Fluent Bit answers its health check on
localhost. It writes nothing and holds no credential. The
platform API reads it and classifies the numbers with `openlakeforge_core.archive_health`, which also parses the
report.

Age runs from when this process first saw the file, not from its last write: a file whose upload failed is appended to
again, so its mtime would keep a backlog looking young. The plugin gives every new file its own name, and the kubelet's
readiness probe scans every 10 seconds. A restarted probe starts again from the mtime.
"""

from __future__ import annotations

import argparse
import json
import re
import time
import urllib.request
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PORT = 2021
PATH = "/spool"
FLUENT_BIT_HEALTH_URL = "http://127.0.0.1:2020/api/v1/health"
# The kubelet gives this sidecar's readiness probe one second, and this check is made inside it.
_HEALTH_TIMEOUT_SECONDS = 0.5
# The plugin moves files whose retries are exhausted here; they have left the spool's size budget, so counting
# them would report a full spool for data the plugin already gave up on [T: directory name, ADR 0022].
QUARANTINE_DIR = "quarantine"
_UNITS = {"K": 1000, "M": 1000**2, "G": 1000**3}


def parse_size(text: str) -> int:
    """`512M` as Fluent Bit writes a size. The multiplier is 1000, the smaller reading, so a fraction errs high [T]."""
    match = re.fullmatch(r"([1-9][0-9]*)([KMG])", text)
    if match is None:
        raise ValueError(f"{text!r} is not a positive size such as 512M")
    return int(match.group(1)) * _UNITS[match.group(2)]


def scan_stage(directory: Path, *, now: float, seen: dict[Path, float]) -> tuple[float | None, int]:
    """The oldest file's age in seconds (None when there is none) and the bytes held under `directory`.

    `seen` maps each file to its mtime when a scan first met it; the caller keeps it from one scan to the next.
    Only a path that vanishes is tolerated: the plugin uploads and removes files while this runs, and a spool
    directory it has not created yet is an empty spool. Any other OSError (permissions, I/O) propagates, because
    skipping it would report a spool nobody could read as an empty one.
    """
    oldest: float | None = None
    size = 0
    present: set[Path] = set()
    pending = [directory]
    while pending:
        try:
            entries = list(pending.pop().iterdir())
        except FileNotFoundError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if entry.name != QUARANTINE_DIR:
                        pending.append(entry)
                    continue
                info = entry.stat()
            except FileNotFoundError:
                continue
            size += info.st_size
            present.add(entry)
            age = max(0.0, now - seen.setdefault(entry, info.st_mtime))
            oldest = age if oldest is None else max(oldest, age)
    for path in list(seen):
        if path not in present:
            seen.pop(path, None)
    return oldest, size


def fluent_bit_healthy(url: str) -> bool:
    try:
        # urlopen raises for any status of 400 or more, which is how Fluent Bit reports itself unhealthy.
        with urllib.request.urlopen(url, timeout=_HEALTH_TIMEOUT_SECONDS):
            return True
    except (OSError, HTTPException):
        return False


def build_report(
    root: Path,
    stages: Mapping[str, str],
    limit_bytes: int,
    *,
    now: float,
    seen: dict[str, dict[Path, float]],
    health_url: str = FLUENT_BIT_HEALTH_URL,
) -> dict[str, Any]:
    report: dict[str, Any] = {}
    for stage, name in stages.items():
        try:
            oldest, size = scan_stage(root / name, now=now, seen=seen.setdefault(stage, {}))
        except OSError:
            # Unreadable is not empty: the consumer reads it as unknown, never as a healthy spool.
            report[stage] = {"oldest_file_age_seconds": None, "size_bytes": 0, "unreadable": True}
        else:
            report[stage] = {"oldest_file_age_seconds": oldest, "size_bytes": size}
    return {
        "observed_at": datetime.fromtimestamp(now, UTC).isoformat(),
        "limit_bytes": limit_bytes,
        "fluent_bit_healthy": fluent_bit_healthy(health_url),
        "stages": report,
    }


def _handler(
    root: Path, stages: Mapping[str, str], limit_bytes: int, *, health_url: str = FLUENT_BIT_HEALTH_URL
) -> type[BaseHTTPRequestHandler]:
    seen: dict[str, dict[Path, float]] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != PATH:
                self.send_error(404)
                return
            report = build_report(root, stages, limit_bytes, now=time.time(), seen=seen, health_url=health_url)
            body = json.dumps(report).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


def serve(root: Path, stages: Mapping[str, str], limit_bytes: int, *, host: str = "0.0.0.0", port: int = PORT) -> None:
    ThreadingHTTPServer((host, port), _handler(root, stages, limit_bytes)).serve_forever()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Serve the log collector's spool age and size.")
    parser.add_argument("--root", type=Path, required=True, help="the collector's state directory (read-only)")
    parser.add_argument("--limit", required=True, help="store_dir_limit_size of each output, such as 512M")
    parser.add_argument("--stage", action="append", required=True, metavar="STAGE=DIR", help="a stage and its spool")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    stages = dict(item.split("=", 1) for item in args.stage)
    serve(args.root, stages, parse_size(args.limit), port=args.port)


if __name__ == "__main__":
    main()
