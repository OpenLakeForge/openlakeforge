import datetime
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from olf.cli import app
from olf.common.release import _readiness, _version_places
from olf.common.release._manifest import ReleaseError, catalog_version, load_catalog
from olf.common.release._prepare import prepare_release

ROOT = Path(__file__).parents[4]
TODAY = datetime.date(2030, 1, 2)
CATALOG = "release/component-catalog.yaml"
CURRENT = catalog_version(load_catalog(ROOT / CATALOG))
_MAJOR = int(CURRENT.split(".")[0]) + 1
BETA, FINAL = f"{_MAJOR}.0.0-beta.1", f"{_MAJOR}.0.0"


def _tracked(pattern: str) -> list[str]:
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", pattern], check=True, capture_output=True, text=True)
    return listed.stdout.split()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """The files a release reads and writes, with something left to release."""
    paths = {place.path for place in _version_places.VERSION_PLACES}
    paths |= {f"{project}/uv.lock" for project in _version_places.LOCK_PROJECTS}
    paths |= {"CHANGELOG.md", "docs/reference/compatibility-matrix.md"}
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    shutil.copytree(ROOT / "infra/terraform", tmp_path / "infra/terraform", ignore=shutil.ignore_patterns(".terraform"))
    (tmp_path / ".git").mkdir()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        changelog.read_text().replace("## [Unreleased]\n", "## [Unreleased]\n\n- Something new.\n", 1)
    )
    return tmp_path


def _lock(project: Path) -> None:
    """What `uv lock` does to our own entries."""
    version = re.search(r'^version = "(.+)"$', (project / "pyproject.toml").read_text(), re.MULTILINE).group(1)
    lock = project / "uv.lock"
    text = re.sub(r'(name = "openlakeforge[\w-]*"\nversion = )"[^"]+"', rf'\g<1>"{version}"', lock.read_text())
    lock.write_text(re.sub(r'(name = "openlakeforge[\w-]*"[^}]*specifier = )"[^"]+"', rf'\g<1>"=={version}"', text))


def _prepare(root: Path, version: str, lock=_lock) -> list[str]:
    return prepare_release(root, version, today=TODAY, lock=lock)


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _check(root: Path):
    return _readiness._check_release_version(root, load_catalog(root / CATALOG))


@pytest.mark.parametrize(("version", "package", "flag"), [(BETA, "b1", " --prerelease allow"), (FINAL, "", "")])
def test_prepare_leaves_a_release_that_passes_the_check(
    checkout: Path, version: str, package: str, flag: str
) -> None:
    changed = _prepare(checkout, version)

    assert _check(checkout).ok, _check(checkout).detail
    matrix = _readiness._check_compatibility_matrix_up_to_date(checkout, load_catalog(checkout / CATALOG))
    assert matrix.ok, matrix.detail
    pep440 = f"{_MAJOR}.0.0{package}"
    readme = (checkout / "README.md").read_text()
    assert f'uv tool install "openlakeforge=={pep440}" --python 3.12{flag}\n' in readme
    assert f"/deploy-stage@v{version}\n" in (checkout / "docs/guides/promote-dev-to-prod.md").read_text()
    changelog = (checkout / "CHANGELOG.md").read_text()
    assert f"## [Unreleased]\n\n## [{version}] - 2030-01-02\n\n- Something new.\n" in changelog
    assert {CATALOG, "CHANGELOG.md", "tools/olf/uv.lock", "packages/query-gateway/pyproject.toml"} <= set(changed)


def test_a_final_release_after_a_beta_drops_the_prerelease_flag(checkout: Path) -> None:
    _prepare(checkout, BETA)
    changelog = checkout / "CHANGELOG.md"
    changelog.write_text(changelog.read_text().replace("## [Unreleased]\n", "## [Unreleased]\n\n- A fix.\n", 1))

    _prepare(checkout, FINAL)

    assert _check(checkout).ok, _check(checkout).detail
    assert "--python 3.12 --prerelease allow" not in (checkout / "README.md").read_text()


@pytest.mark.parametrize(
    ("version", "message"),
    [
        ("1.0.0-rc.1", "is not <x.y.z>"),
        (CURRENT, "is not greater"),
        ("0.0.1", "is not greater"),
    ],
)
def test_prepare_refuses_a_version(checkout: Path, version: str, message: str) -> None:
    before = _snapshot(checkout)
    with pytest.raises(ReleaseError, match=message):
        _prepare(checkout, version)
    assert _snapshot(checkout) == before


def test_prepare_refuses_twice(checkout: Path) -> None:
    _prepare(checkout, BETA)
    with pytest.raises(ReleaseError, match="is not greater"):
        _prepare(checkout, BETA)


def test_prepare_refuses_an_empty_unreleased_section(checkout: Path) -> None:
    (checkout / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n### Added\n\n## [0.0.1] - x\n")
    with pytest.raises(ReleaseError, match="nothing under"):
        _prepare(checkout, BETA)


def test_prepare_refuses_outside_a_source_checkout(checkout: Path) -> None:
    (checkout / ".git").rmdir()
    with pytest.raises(ReleaseError, match="not an OpenLakeForge source checkout"):
        _prepare(checkout, BETA)


def test_prepare_fails_and_restores_when_a_third_party_pin_moves(checkout: Path) -> None:
    def moving(project: Path) -> None:
        _lock(project)
        lock = project / "uv.lock"
        lock.write_text(re.sub(r'(name = "pyyaml"\nversion = )"[^"]+"', r'\g<1>"999"', lock.read_text()))

    before = _snapshot(checkout)
    with pytest.raises(ReleaseError, match="third-party pins.*pyyaml"):
        _prepare(checkout, BETA, lock=moving)
    assert _snapshot(checkout) == before


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("packages/query-gateway/pyproject.toml", "openlakeforge-core[oidc]==", "openlakeforge-core[oidc]>="),
        ("docs/guides/promote-dev-to-prod.md", f"deploy-stage@v{CURRENT}", "deploy-stage@v0.0.1"),
        ("docs/get-started/quickstart.md", "uv tool install", "uv tool upgrade"),
        ("packages/platform-api/uv.lock", 'name = "openlakeforge-core"\nversion = "', 'name = "openlakeforge-core"\n'
         'version = "9'),
        ("CHANGELOG.md", f"## [{CURRENT}] - ", "## [0.0.1] - "),
    ],
)
def test_release_check_names_a_hand_broken_file(checkout: Path, path: str, old: str, new: str) -> None:
    assert _check(checkout).ok, _check(checkout).detail
    text = (checkout / path).read_text()
    assert old in text
    (checkout / path).write_text(text.replace(old, new, 1))

    result = _check(checkout)

    assert not result.ok
    assert path in result.detail


def test_every_package_version_and_pin_of_ours_is_a_known_place() -> None:
    ours = re.compile(r'openlakeforge[\w-]*(\[[\w,-]*\])?\s*==|^version = "', re.MULTILINE)
    missed = []
    for path in _tracked("*pyproject.toml"):
        text = (ROOT / path).read_text()
        if not re.search(r'^name = "openlakeforge', text, re.MULTILINE):
            continue
        covered = [
            match.span()
            for place in _version_places.VERSION_PLACES
            if place.path == path
            for match in place.pattern.finditer(text)
        ]
        missed += [
            f"{path}: {match.group()}"
            for match in ours.finditer(text)
            if not any(start <= match.start() < end for start, end in covered)
        ]
    assert not missed, "add these to VERSION_PLACES"


def test_every_lock_that_carries_our_packages_is_relocked() -> None:
    carrying = {
        Path(path).parent.as_posix()
        for path in _tracked("*uv.lock")
        if 'name = "openlakeforge' in (ROOT / path).read_text()
    }
    assert carrying == set(_version_places.LOCK_PROJECTS)


def test_command_reports_a_refusal(monkeypatch: pytest.MonkeyPatch, checkout: Path) -> None:
    monkeypatch.setenv("OPENLAKEFORGE_REPO_ROOT", str(checkout))

    result = CliRunner().invoke(app, ["release", "prepare", "0.0.1"])

    assert result.exit_code == 1
    assert "is not greater" in result.output
