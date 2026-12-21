#!/usr/bin/env bash
# Build the image, start it, and run probe.py inside it. Used by CI (#1988).
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
image="${IMAGE:-olf-duckdb-query:probe}"
name="olf-duckdb-query-probe"
token="probe-token-0123456789"

docker build -t "$image" "$here"
docker rm -f "$name" >/dev/null 2>&1 || true
docker run -d --name "$name" --read-only --tmpfs /tmp \
    -e QUACK_TOKEN="$token" -e ALLOWED_DIRECTORIES=s3://probe-bucket \
    -v "$here/probe.py:/probe.py:ro" "$image" >/dev/null
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

for _ in $(seq 60); do
    docker logs "$name" 2>&1 | grep -qx ready && break
    sleep 1
done
docker logs "$name" 2>&1 | grep -qx ready || { docker logs "$name"; echo "server never became ready" >&2; exit 1; }

docker exec -e QUACK_TOKEN="$token" "$name" python /probe.py

start=$(date +%s.%N)
docker stop "$name" >/dev/null
elapsed=$(echo "$(date +%s.%N) - $start" | bc)
echo "docker stop took ${elapsed}s"
[ "$(echo "$elapsed < 5" | bc)" = 1 ] || { echo "docker stop took 5 s or more: SIGTERM is not handled" >&2; exit 1; }
