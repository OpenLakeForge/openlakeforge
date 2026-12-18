ARG SUPERSET_BASE_IMAGE=apache/superset:7.0.0rc3@sha256:7b1737c55350b1c744879ec99d5faccd472d16d55097ae6d9e8cd43e62bd1c77
FROM ${SUPERSET_BASE_IMAGE}

USER root

RUN uv pip install --python /app/.venv/bin/python --no-cache \
    # GHSA-6q48-6c7w-9gw2: base image ships a certifi with compromised emSign roots.
    "certifi>=2026.10.19" \
    "authlib>=1.3,<2" \
    "psycopg2-binary>=2.9,<3" \
    # olf_trino.py depends on its http_session and extra_credential handling.
    "trino==0.340.0"

COPY olf_oidc.py olf_security.py olf_trino.py /app/olf/

USER superset
