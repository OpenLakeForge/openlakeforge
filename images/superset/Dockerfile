ARG SUPERSET_BASE_IMAGE=apache/superset:7.0.0rc3@sha256:7b1737c55350b1c744879ec99d5faccd472d16d55097ae6d9e8cd43e62bd1c77
FROM ${SUPERSET_BASE_IMAGE}

USER root

# The base image already carries psycopg2 (the metadata database) and authlib (sign-in).
# The driver is the only addition: startup never reaches a package index (ADR 0001 D8).
# The sign-in and Trino settings are not here; they reach the pods as a ConfigMap
# (infra/terraform/modules/analytics/superset/olf_superset.py).
# GHSA-6q48-6c7w-9gw2: a certifi older than 2026.10.19 carries compromised emSign roots.
# 7.0.0rc3 ships a newer one, so this changes nothing there; it keeps a 6.1 base override safe.
RUN uv pip install --python /app/.venv/bin/python --no-cache "certifi>=2026.10.19" "trino==0.340.0"

USER superset
