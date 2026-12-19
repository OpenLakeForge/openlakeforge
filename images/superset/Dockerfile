ARG SUPERSET_BASE_IMAGE=apache/superset:7.0.0rc3@sha256:7b1737c55350b1c744879ec99d5faccd472d16d55097ae6d9e8cd43e62bd1c77
FROM ${SUPERSET_BASE_IMAGE}

USER root

# The base image already carries psycopg2 (the metadata database) and authlib (sign-in).
RUN uv pip install --python /app/.venv/bin/python --no-cache \
    # olf_trino.py depends on its http_session and extra_credential handling.
    "trino==0.340.0"

COPY olf_oidc.py olf_security.py olf_trino.py /app/olf/

USER superset
