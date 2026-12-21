ARG PYTHON_BASE_IMAGE=python:3.12.16-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DUCKDB_EXTENSION_DIRECTORY=/opt/duckdb/extensions

COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes --no-deps -r /tmp/requirements.lock && rm /tmp/requirements.lock

# The extensions are installed here, for the locked DuckDB, and loaded once with
# downloads off and the repository pointed at a closed port (9 is discard), so a
# missing one fails the build. Nothing is installed at run time: the lock refuses
# INSTALL, and the pod has no egress.
RUN python - <<'PY'
import os
import duckdb

directory = os.environ["DUCKDB_EXTENSION_DIRECTORY"]
extensions = ("httpfs", "avro", "iceberg", "quack")
connection = duckdb.connect(config={"extension_directory": directory})
for name in extensions:
    connection.execute(f"INSTALL {name}")
connection.close()
connection = duckdb.connect(
    config={
        "extension_directory": directory,
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
        "custom_extension_repository": "http://127.0.0.1:9",
    }
)
for name in extensions:
    connection.execute(f"LOAD {name}")
PY

WORKDIR /app
COPY server.py tls_proxy.py ./

# nobody, as the pod's securityContext also requires. The only path written is
# the /tmp/duckdb spill directory, so the root filesystem is mounted read-only.
USER 65534:65534
EXPOSE 9495

CMD ["python", "/app/server.py"]
