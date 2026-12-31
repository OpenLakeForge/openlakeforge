"""Every place that names the release version: `olf release prepare` writes it, `olf release check` reads it back."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from olf.common.distribution import release_to_pep440

# `uv lock` carries our versions into these. Only `tools/olf/uv.lock` is also in the catalog's `components.python`.
LOCK_PROJECTS = ("tools/olf", "packages/platform-api", "packages/query-gateway")


@dataclass(frozen=True)
class VersionPlace:
    """`template` is the text as it must read, `count` how many times the file holds it.

    `{release}` is the public syntax (`0.9.0-beta.1`), `{pep440}` the package one (`0.9.0b1`) and `{prerelease}`
    the flag uv needs to install a pre-release with its pre-release dependencies."""

    path: str
    template: str
    count: int = 1

    @property
    def pattern(self) -> re.Pattern[str]:
        """The template with any version in its placeholders."""
        pattern = re.escape(self.template)
        for placeholder in ("{release}", "{pep440}"):
            pattern = pattern.replace(re.escape(placeholder), r"[\w.+-]+")
        return re.compile(pattern.replace(re.escape("{prerelease}"), "(?: --prerelease allow)?"))

    def render(self, version: str) -> str:
        pep440 = release_to_pep440(version)
        return self.template.format(
            release=version, pep440=pep440, prerelease=" --prerelease allow" if "-" in version else ""
        )


def _package(directory: str, *pins: str) -> tuple[VersionPlace, ...]:
    path = f"{directory}/pyproject.toml"
    return (
        VersionPlace(path, '\nversion = "{pep440}"\n'),
        *(VersionPlace(path, f'"{pin}=={{pep440}}"') for pin in pins),
    )


_UV_INSTALL = 'uv tool install "openlakeforge=={pep440}" --python 3.12{prerelease}'
_PROMOTE = "docs/guides/promote-dev-to-prod.md"
_ACTIONS = "OpenLakeForge/openlakeforge/.github/actions"

VERSION_PLACES: tuple[VersionPlace, ...] = (
    VersionPlace("release/component-catalog.yaml", "distribution:\n  version: {release}\n"),
    VersionPlace("tools/olf/olf/__init__.py", '__version__ = "{pep440}"'),
    *_package("tools/olf", "openlakeforge-core", "openlakeforge-lakehouse-services", "openlakeforge-runtime"),
    *_package("packages/core"),
    *_package("packages/lakehouse-services", "openlakeforge-core"),
    *_package("packages/runtime", "openlakeforge-core"),
    *_package("packages/platform-api", "openlakeforge-core[oidc]", "openlakeforge-lakehouse-services"),
    *_package("packages/query-gateway", "openlakeforge-core[oidc]"),
    *_package("images/project-code"),
    VersionPlace("README.md", _UV_INSTALL),
    VersionPlace("docs/get-started/quickstart.md", _UV_INSTALL),
    VersionPlace("docs/guides/local-installation.md", _UV_INSTALL),
    VersionPlace("docs/guides/local-installation.md", 'python3.12 -m pip install "openlakeforge=={pep440}"'),
    VersionPlace(_PROMOTE, 'OLF_VERSION: "{pep440}"'),
    VersionPlace(_PROMOTE, _ACTIONS + "/build-revision@v{release}"),
    VersionPlace(_PROMOTE, _ACTIONS + "/deploy-stage@v{release}", count=3),
)


def version_problems(root: Path, version: str) -> list[str]:
    """Every place and lock entry under `root` that does not name `version`."""
    problems: list[str] = []
    for place in VERSION_PLACES:
        path = root / place.path
        expected = place.render(version)
        found = place.pattern.findall(path.read_text(encoding="utf-8")) if path.is_file() else []
        if found != [expected] * place.count:
            wrong = sorted({match.strip() for match in found if match != expected})
            problems.append(
                f"{place.path}: expected {place.count} of {expected.strip()!r}, "
                f"found {len(found)}" + (f" reading {', '.join(map(repr, wrong))}" if wrong else "")
            )
    pep440 = release_to_pep440(version)
    for project in LOCK_PROJECTS:
        relative = f"{project}/uv.lock"
        try:
            packages = tomllib.loads((root / relative).read_text(encoding="utf-8"))["package"]
        except (KeyError, OSError, tomllib.TOMLDecodeError) as exc:
            problems.append(f"{relative} is unreadable: {exc}")
            continue
        stale = set()
        for package in packages:
            if package["name"].startswith("openlakeforge") and package.get("version") != pep440:
                stale.add(f"{package['name']} {package.get('version')}")
            for requirement in package.get("metadata", {}).get("requires-dist", []):
                name, specifier = requirement["name"], requirement.get("specifier")
                if name.startswith("openlakeforge") and specifier not in (None, f"=={pep440}"):
                    stale.add(f"{name}{specifier}")
        if stale:
            problems.append(f"{relative}: expected {pep440}, found {', '.join(sorted(stale))}")
    return problems
