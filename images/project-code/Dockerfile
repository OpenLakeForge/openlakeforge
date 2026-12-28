ARG PYTHON_BASE_IMAGE=python:3.12.16-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
ARG BERGMAN_IMAGE=ghcr.io/hupe1980/bergman:0.7.0@sha256:49c3a43c6be0111b422ca8db711a073c76e8d3b12032c6b967a641d63862bd59
FROM ${BERGMAN_IMAGE} AS bergman
FROM ${PYTHON_BASE_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DAGSTER_HOME=/opt/dagster/dagster_home

WORKDIR /opt/openlakeforge

# The fixed identity every pod of this image runs as (the code server, run pods,
# Floe Jobs, the log archiver). The pod specs pin the same UID with
# runAsNonRoot, so a derived image that switches USER must keep it. Everything
# the runtime writes (dbt target/ and logs/, DAGSTER_HOME, the DuckDB extension
# directory) is owned by it; the installed packages stay root-owned and
# read-only to it.
RUN groupadd --gid 10001 olf \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/olf --shell /usr/sbin/nologin olf

# A static binary that compacts Gold tables inside the maintenance run pod
# (openlakeforge_runtime/iceberg_maintenance.py).
COPY --from=bergman /usr/local/bin/bergman /usr/local/bin/bergman

COPY images/project-code/pyproject.toml images/project-code/requirements.lock ./

COPY packages/core ./packages/core

# The lock contains the complete transitive set.  Avoid resolver re-evaluation
# of upstream metadata ranges (for example SQLAlchemy's greenlet constraint).
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock
RUN pip install --no-cache-dir --no-build-isolation --no-deps ./packages/core

# `spec.compute.engine: spark` builds Gold with Spark inside the run pod, which
# needs a Java runtime, PySpark and the Iceberg jars: about 785 MB, so they are
# installed only when olf passes COMPUTE_ENGINES=spark for a profile that uses
# it. The Spark lock is compiled against requirements.lock and moves no pin.
ARG COMPUTE_ENGINES=""
COPY images/project-code/spark ./spark
RUN case " ${COMPUTE_ENGINES} " in *" spark "*) \
        apt-get update \
        && apt-get install -y --no-install-recommends openjdk-21-jre-headless \
        && rm -rf /var/lib/apt/lists/* \
        && pip install --no-cache-dir --require-hashes --no-deps -r spark/requirements.lock \
        && python spark/install_jars.py spark/jars.txt /opt/spark-jars ;; \
    esac

# The optional project layer (lakehouse_code/requirements.txt) goes on top of the
# platform lock, constrained to its exact pins so it cannot change them. The glob
# makes the file optional: without it only the lock is copied and the image is
# unchanged. Placed before the runtime and the project code so its layer is cached
# across code edits. Unlike the platform lock it is not hash-verified.
COPY images/project-code/requirements.lock lakehouse_code/requirements.tx[t] ./project-layer/
RUN if [ -f project-layer/requirements.txt ]; then \
        sed -n 's/ \\$//; /^[A-Za-z0-9]/p' project-layer/requirements.lock > project-layer/constraints.txt \
        && pip install --no-cache-dir -c project-layer/constraints.txt -r project-layer/requirements.txt; \
    fi

# Floe's merge write modes load DuckDB extensions, which DuckDB would otherwise
# download at run time; Floe Job pods have no egress (#725). Installed here for
# the locked DuckDB, into the image user's default extension directory, and
# loaded once with downloads disabled so a missing one fails the build. The
# module is standard-library only, so it runs as a script from its own copy and
# this layer stays cached while the rest of the runtime package changes.
COPY --chown=olf:olf packages/runtime/openlakeforge_runtime/duckdb_extensions.py /tmp/duckdb_extensions.py
USER olf
RUN python /tmp/duckdb_extensions.py install && python /tmp/duckdb_extensions.py verify && rm /tmp/duckdb_extensions.py
USER root

# Its dependencies (Dagster, dlt, dbt, Floe) are all in requirements.lock.
COPY packages/runtime ./packages/runtime
RUN pip install --no-cache-dir --no-build-isolation --no-deps ./packages/runtime

COPY lakehouse_code ./lakehouse_code

# setuptools is pinned in requirements.lock, so re-use it instead of creating a
# network-backed build environment for each provider image.
RUN pip install --no-cache-dir --no-build-isolation --no-deps .

# The project root is explicit: the baked profile and manifests live under it,
# beside lakehouse_code/, not next to the installed runtime package.
ENV OPENLAKEFORGE_PROJECT_ROOT=/opt/openlakeforge

# packages.yml reaches the shared dbt package through
# OPENLAKEFORGE_DBT_PACKAGES_DIR, which the runtime sets to its installed
# location for every dbt invocation (render_profiles.dbt_environment).

# One dbt profile for every stage and provider, made only of env_var()
# references the pod's stage environment fills at run time, plus the Gold
# project's manifest parsed once with placeholder values (openlakeforge_runtime/dbt/render_profiles.py), so
# code-server pods neither render nor parse on rollout.
RUN python -m openlakeforge_runtime.dbt.render_profiles --bake

# The baked manifest and the Gold dbt project are written to at run
# time (dbt target/, logs/); only they and DAGSTER_HOME change hands.
RUN mkdir -p "${DAGSTER_HOME}" \
    && chown -R olf:olf "${DAGSTER_HOME}" /opt/openlakeforge/lakehouse_code

USER 10001:10001

CMD ["dagster", "api", "grpc", "--module-name", "lakehouse_code.pipelines.definitions", "--host", "0.0.0.0", "--port", "3030"]
