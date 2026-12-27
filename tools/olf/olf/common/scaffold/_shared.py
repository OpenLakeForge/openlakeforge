"""Shared types and identifier rules for the scaffold engine."""

from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

IDENTIFIER_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


class ScaffoldError(ValueError):
    """Raised when scaffold intent fails validation. Nothing is written."""


# Words that match the identifier pattern but that YAML 1.1 (PyYAML included) reads back as bool or null.
_YAML_KEYWORD_IDENTIFIERS = frozenset({"yes", "no", "true", "false", "on", "off", "null"})


def require_identifier(value: str, *, field: str) -> str:
    if not IDENTIFIER_PATTERN.fullmatch(value):
        raise ScaffoldError(f"{field} {value!r} must match '^[a-z][a-z0-9_]*$'")
    if value in _YAML_KEYWORD_IDENTIFIERS:
        raise ScaffoldError(
            f"{field} {value!r} is a YAML boolean/null keyword and would not round-trip as a string "
            "in the generated descriptor; choose a different name"
        )
    return value


def title_case(identifier: str) -> str:
    return identifier.replace("_", " ").title()


def yaml_dq(value: str) -> str:
    """`value` as a double-quoted YAML scalar, using PyYAML's emitter.

    User strings can hold ':', '#', quotes or newlines that hand-rolled escaping would corrupt."""
    return yaml.safe_dump(value, default_style='"').rstrip("\n")


@dataclass(frozen=True)
class ScaffoldFile:
    """One new file to write, relative to the repository root."""

    relative_path: str
    content: str


@dataclass(frozen=True)
class ScaffoldPlan:
    """A fully-resolved set of file writes plus the updated governance.yml.

    ``files`` are brand-new paths -- the commit engine refuses to write any
    of them if the path already exists. ``edits`` are pre-existing files
    (e.g. an existing domain's Floe contract gaining a new entity) that are
    replaced with new, verified content; they are exempt from the
    already-exists check because replacing them *is* the operation.
    ``governance_yml`` is None when the plan leaves governance untouched
    (``source new``).
    """

    files: tuple[ScaffoldFile, ...]
    governance_yml: str | None
    summary: tuple[str, ...]
    edits: tuple[ScaffoldFile, ...] = ()


def parse_source_resource(value: str, *, flag: str = "--input") -> tuple[str, str]:
    """Parse a '<source>/<resource>' CLI value."""
    if "/" not in value:
        raise ScaffoldError(f"{flag} {value!r} must be '<source>/<resource>'")
    source, _, resource = value.partition("/")
    if not source or not resource or "/" in resource:
        raise ScaffoldError(f"{flag} {value!r} must be '<source>/<resource>'")
    return source, resource
