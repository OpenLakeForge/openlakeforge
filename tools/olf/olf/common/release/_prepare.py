"""`olf release prepare`: every mechanical edit of a release-preparation pull request."""

from __future__ import annotations

import datetime
import re
import tomllib
from collections.abc import Callable
from pathlib import Path

from olf.common.distribution import RELEASE_VERSION_PATTERN
from olf.common.release._compatibility import render_compatibility_matrix
from olf.common.release._manifest import ReleaseError, catalog_version, load_catalog
from olf.common.release._version_places import LOCK_PROJECTS, VERSION_PLACES

_MATRIX = "docs/reference/compatibility-matrix.md"
_UNRELEASED = re.compile(r"^## \[Unreleased\]\n(?P<body>.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def _order(version: str) -> tuple[tuple[int, ...], int, int]:
    """PEP 440 order of a release version: an alpha, then a beta, then the final release."""
    match = RELEASE_VERSION_PATTERN.fullmatch(version)
    if match is None:
        raise ReleaseError(f"{version!r} is not <x.y.z>, <x.y.z>-alpha.<n> or <x.y.z>-beta.<n>")
    release, stage, number = match.groups()
    return tuple(map(int, release.split("."))), {"alpha": 0, "beta": 1, None: 2}[stage], int(number or 0)


def _date_changelog(text: str, version: str, today: datetime.date) -> str:
    match = _UNRELEASED.search(text)
    body = match.group("body").strip("\n") if match else ""
    if not any(line.strip() and not line.startswith("###") for line in body.splitlines()):
        raise ReleaseError("CHANGELOG.md has nothing under '## [Unreleased]' to release")
    section = f"## [Unreleased]\n\n## [{version}] - {today.isoformat()}\n\n{body}\n\n"
    return text[: match.start()] + section + text[match.end() :]


def _third_party(lock: Path) -> list[tuple[str, str, str]]:
    packages = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    return sorted(
        (package["name"], package.get("version", ""), str(package.get("source")))
        for package in packages
        if not package["name"].startswith("openlakeforge")
    )


def prepare_release(root: Path, version: str, *, today: datetime.date, lock: Callable[[Path], None]) -> list[str]:
    """Write `version` everywhere and return the files that changed; on any failure the tree is left as it was.

    `lock` re-locks the uv project in the directory it is given."""
    if not (root / ".git").exists() or not (root / "tools/olf/pyproject.toml").is_file():
        raise ReleaseError(f"{root} is not an OpenLakeForge source checkout")
    current = catalog_version(load_catalog(root / "release/component-catalog.yaml"))
    if _order(version) <= _order(current):
        raise ReleaseError(f"{version} is not greater than the catalog's {current}")

    paths = [place.path for place in VERSION_PLACES]
    paths += ["CHANGELOG.md", _MATRIX, *(f"{project}/uv.lock" for project in LOCK_PROJECTS)]
    before = {path: (root / path).read_text(encoding="utf-8") for path in dict.fromkeys(paths)}
    after = dict(before)
    after["CHANGELOG.md"] = _date_changelog(before["CHANGELOG.md"], version, today)
    for place in VERSION_PLACES:
        after[place.path], count = place.pattern.subn(lambda _, new=place.render(version): new, after[place.path])
        if count != place.count:
            raise ReleaseError(f"{place.path}: expected {place.count} of {place.template.strip()!r}, found {count}")

    try:
        for path, text in after.items():
            (root / path).write_text(text, encoding="utf-8")
        for project in LOCK_PROJECTS:
            pinned = _third_party(root / project / "uv.lock")
            lock(root / project)
            moved = set(pinned) ^ set(_third_party(root / project / "uv.lock"))
            if moved:
                names = ", ".join(sorted({name for name, _, _ in moved}))
                raise ReleaseError(f"uv lock moved third-party pins in {project}/uv.lock: {names}")
        catalog = load_catalog(root / "release/component-catalog.yaml")
        (root / _MATRIX).write_text(render_compatibility_matrix(catalog, root), encoding="utf-8")
    except BaseException:
        for path, text in before.items():
            (root / path).write_text(text, encoding="utf-8")
        raise
    return sorted(path for path, text in before.items() if (root / path).read_text(encoding="utf-8") != text)
