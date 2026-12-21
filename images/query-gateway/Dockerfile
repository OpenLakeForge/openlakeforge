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
# `LOAD quack`, and the pod has no egress to the extension repository.
RUN mkdir -p /opt/gateway && python -c "import duckdb; duckdb.connect().execute('INSTALL quack')" && chmod -R a+rX /opt/gateway

COPY packages/query-gateway/openlakeforge_query_gateway ./openlakeforge_query_gateway

# nobody, as the pod's securityContext also requires; the service writes
# nothing, so the root filesystem is mounted read-only. Loading once as that
# user, with downloads off and the repository pointed at a closed port (9 is
# discard), makes a missing or unreadable extension fail the build.
USER 65534:65534
RUN python -c "import duckdb; c = duckdb.connect(config={'autoinstall_known_extensions': False, \
'autoload_known_extensions': False, 'custom_extension_repository': 'http://127.0.0.1:9'}); c.execute('LOAD quack')"
EXPOSE 8080

CMD ["uvicorn", "--factory", "openlakeforge_query_gateway.app:main", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
