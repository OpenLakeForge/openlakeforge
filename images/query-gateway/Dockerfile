ARG PYTHON_BASE_IMAGE=python:3.12.16-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
FROM ${PYTHON_BASE_IMAGE}

# DuckDB looks for extensions under $HOME/.duckdb, and the gateway's connector
# sets no extension directory, so they are installed where `nobody` finds them.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/openlakeforge \
    HOME=/opt/gateway

WORKDIR /opt/openlakeforge

COPY images/query-gateway/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.lock && rm /tmp/requirements.lock

# Installed for the locked DuckDB here, never at run time: the gateway only runs
# `LOAD`, and the pod has no egress to the extension repository. `quack` is the
# client and `httpfs` the HTTP stack it calls the pod with.
RUN mkdir -p /opt/gateway && python -c "import duckdb; c = duckdb.connect(); c.execute('INSTALL httpfs'); c.execute('INSTALL quack')" \
    && chmod -R a+rX /opt/gateway

# Core is a path dependency in uv.lock, so the exported lock leaves it out
# (--no-emit-package) and its source is copied beside the gateway.
COPY packages/core/openlakeforge_core ./openlakeforge_core
COPY packages/query-gateway/openlakeforge_query_gateway ./openlakeforge_query_gateway

# nobody, as the pod's securityContext also requires; the service writes
# nothing, so the root filesystem is mounted read-only. One query as that user
# through the gateway's own client, against a Quack server in the same process,
# makes a missing or unreadable extension fail the build: loading `quack` alone
# succeeds without the `httpfs` its first query needs.
USER 65534:65534
RUN python - <<'PY'
import os

from openlakeforge_query_gateway.tls import open_client

address, token = "quack:127.0.0.1:9494", "build-time-check-token"
server = open_client()
server.execute(f"CALL quack_serve('{address}', token => '{token}')")
rows = open_client().execute(
    f"SELECT * FROM quack_query('{address}', 'SELECT 42', disable_ssl => true, token => '{token}')"
).fetchall()
assert rows == [(42,)], rows
print("quack client ok", flush=True)
os._exit(0)  # the server threads would hold the process open
PY
EXPOSE 8080

CMD ["uvicorn", "--factory", "openlakeforge_query_gateway.app:main", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
