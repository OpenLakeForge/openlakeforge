"""Developer-only environment variables that change what a deploy builds or does (ADR 0011, decision 13).

They stay out of the Deployment Profile, so `olf profile resolve`, `olf infra deploy` and `olf infra plan` report
the ones set in the shell: a leftover export would otherwise change a deploy with nothing to show for it.
`tests/common/test_developer_overrides.py` keeps this registry equal to what the readers read.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple


class Override(NamedTuple):
    name: str  # `{SCOPE}` stands for the upper-cased provider name
    replaces: str


OVERRIDES: tuple[Override, ...] = (
    Override("PROJECT_CODE_IMAGE_TAG", "the project-code image tag olf derives (or the published example image)"),
    Override("{SCOPE}_PROJECT_CODE_IMAGE_TAG", "the same tag, under the provider-prefixed alias"),
    Override("PROJECT_CODE_IMAGE_PULL_POLICY", "the project-code image pull policy"),
    Override("{SCOPE}_PROJECT_CODE_IMAGE_PULL_POLICY", "the same pull policy, under the provider-prefixed alias"),
    Override("PROJECT_CODE_IMAGE_REVISION", "the revision stamped on the project-code image"),
    Override("{SCOPE}_PROJECT_CODE_IMAGE_REVISION", "the same revision, under the provider-prefixed alias"),
    Override("PROJECT_CODE_PYTHON_BASE_IMAGE", "the pinned Python base image of the project-code build"),
    Override("{SCOPE}_PROJECT_CODE_PYTHON_BASE_IMAGE", "the same base image, under the provider-prefixed alias"),
    Override("{SCOPE}_IMAGE_TAG", "the fallback tag of the images olf builds"),
    Override("{SCOPE}_IMAGE_PLATFORM", "the image platform (linux/amd64); any other platform is built, not pulled"),
    Override("{SCOPE}_FOUNDATION_FORCE_DOWN", "the foundation teardown guard"),
    Override("LOCAL_FOUNDATION_FORCE_DOWN", "the foundation teardown guard"),
    Override("LOCAL_FOUNDATION_RESET", "keeping an existing local cluster: it is deleted and recreated"),
    Override("BUILD_SUPERSET_IMAGE", "the published Superset image: it is built locally"),
    Override("SUPERSET_IMAGE_REPOSITORY", "the Superset image repository"),
    Override("SUPERSET_IMAGE_TAG", "the Superset image tag"),
    Override("SUPERSET_BASE_IMAGE", "the pinned Superset base image of the local build"),
    Override("BUILD_PLATFORM_API_IMAGE", "the published platform API image: it is built locally"),
    Override("PLATFORM_API_IMAGE_REPOSITORY", "the platform API image repository"),
    Override("PLATFORM_API_IMAGE", "the platform API image a release stamps, or the one named after the sources"),
    Override("DUCKDB_QUERY_IMAGE_REPOSITORY", "the DuckDB query image repository"),
    Override("DUCKDB_QUERY_IMAGE", "the DuckDB query image a release stamps, or the one built from source"),
    Override("QUERY_GATEWAY_IMAGE_REPOSITORY", "the query gateway image repository"),
    Override("QUERY_GATEWAY_IMAGE", "the query gateway image a release stamps, or the one built from source"),
)


def set_overrides(environ: Mapping[str, str], scope: str) -> list[tuple[str, str, str]]:
    """(variable, value, replaces) of every registered override set in `environ` for provider `scope`."""
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for entry in OVERRIDES:
        name = entry.name.replace("{SCOPE}", scope.upper())
        if name not in seen and environ.get(name):
            seen.add(name)
            found.append((name, environ[name], entry.replaces))
    return found


def format_overrides(found: list[tuple[str, str, str]]) -> list[str]:
    """One line per override set, for a warning or a `resolve` block."""
    return [f"{name}={value} (replaces {replaces})" for name, value, replaces in found]
