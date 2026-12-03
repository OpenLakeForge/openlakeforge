from __future__ import annotations

import fcntl
import hashlib
import io
import tarfile
from pathlib import Path

import pytest
from _tooling_support import RecordedCall, RecordingRunner

from olf.common.deployment.charts import (
    ChartRequest,
    _chart_cache_lock,
    prepare_cached_chart,
    prepare_cached_dagster_chart_no_schema,
)
from olf.common.deployment.context import DeploymentContext
from olf.common.tooling.helm import Helm
from olf.common.tooling.process import CommandResult
from olf.common.tooling.resolver import PathExecutableResolver
from olf.common.tooling.retry import RetryPolicy

_POLICY = RetryPolicy(max_attempts=2, delay_seconds=0)


def _fake_dagster_archive_bytes() -> bytes:
    """A minimal real gzip tarball shaped like `helm pull`'s Dagster output:
    a top-level `dagster/` dir with a `Chart.yaml` and the
    `values.schema.json` the code under test must strip."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, content in (
            (b"dagster/Chart.yaml", b"name: dagster\n"),
            (b"dagster/values.schema.json", b"{}"),
        ):
            info = tarfile.TarInfo(name.decode())
            info.size = len(content)
            bundle.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _request(tmp_path: Path) -> ChartRequest:
    return ChartRequest(
        display_name="Trino",
        repo_name="trino",
        repo_url="https://trinodb.github.io/charts",
        chart_ref="trino/trino",
        version="1.42.2",
        package_path=tmp_path / "helm" / "charts" / "trino-1.42.2.tgz",
    )


def _dagster_request(tmp_path: Path) -> ChartRequest:
    return ChartRequest(
        display_name="Dagster",
        repo_name="dagster",
        repo_url="https://dagster-io.github.io/helm",
        chart_ref="dagster/dagster",
        version="1.13.6",
        package_path=tmp_path / "helm" / "charts" / "dagster-1.13.6-no-schema.tgz",
    )


def test_chart_cache_lock_blocks_another_handle_for_the_same_package(tmp_path: Path) -> None:
    """The shared installed cache must serialize chart preparation across processes."""
    request = _request(tmp_path)
    lock_path = request.package_path.with_name(f".{request.package_path.name}.lock")

    with _chart_cache_lock(request):
        with lock_path.open("a+") as competing_handle:
            try:
                fcntl.flock(competing_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("chart cache lock did not block a competing handle")


def test_reuses_valid_cached_chart(tmp_path: Path) -> None:
    request = _request(tmp_path)
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_text("cached")
    runner = RecordingRunner(CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0))
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    result = prepare_cached_chart(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)

    assert result == request.package_path
    assert len(runner.calls) == 1  # only the `helm show chart` cache-validity check
    assert runner.calls[0].argv[1:3] == ["show", "chart"]


def test_downloads_when_no_cached_chart_exists(tmp_path: Path) -> None:
    request = _request(tmp_path)
    runner = _FailingShowRunner(b"upstream")
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    prepare_cached_chart(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)

    subcommands = [tuple(c.argv[1:3]) for c in runner.calls]
    assert ("repo", "add") in subcommands
    assert ("repo", "update") in subcommands
    assert ("pull", "trino/trino") in subcommands
    add_call = next(c for c in runner.calls if c.argv[1:3] == ["repo", "add"])
    assert add_call.kwargs["retry_policy"] is _POLICY
    # `helm pull` names the archive after the chart; the package path the deploy reads is elsewhere.
    assert request.package_path.read_bytes() == b"upstream"


class _FailingShowRunner(RecordingRunner):
    """`helm show chart` rejects any cached package; `helm pull` writes `archive` where Helm would."""

    def __init__(self, archive: bytes = b"") -> None:
        super().__init__()
        self._archive = archive

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
        if argv[1:3] == ["show", "chart"]:
            return CommandResult(argv=(), returncode=1, stdout="", stderr="bad chart", duration_seconds=0.0)
        if argv[1] == "pull":
            destination = Path(argv[argv.index("--destination") + 1])
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "trino-1.42.2.tgz").write_bytes(self._archive)
        return CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0)


def test_a_pinned_chart_replaces_an_unusable_cache_entry_with_a_verified_download(tmp_path: Path) -> None:
    request = ChartRequest(**{**_request(tmp_path).__dict__, "sha256": hashlib.sha256(b"upstream").hexdigest()})
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_text("corrupt")
    context = DeploymentContext.local(repo_root=tmp_path)
    helm = Helm(_FailingShowRunner(b"upstream"), PathExecutableResolver(overrides={"helm": Path("helm")}))

    prepare_cached_chart(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)

    assert request.package_path.read_bytes() == b"upstream"


def _supplied(request: ChartRequest) -> ChartRequest:
    return ChartRequest(**{**request.__dict__, "supplied": True})


class _ShowOkRunner(_FailingShowRunner):
    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        if argv[1:3] == ["show", "chart"]:
            self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))
            return CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0)
        return super().run(command, **kwargs)


@pytest.mark.parametrize("prepare", [prepare_cached_chart, prepare_cached_dagster_chart_no_schema])
def test_an_operator_supplied_chart_is_used_as_given(tmp_path: Path, prepare) -> None:
    request = _supplied(_request(tmp_path))
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_bytes(b"operator chart")
    runner = _ShowOkRunner(b"upstream")
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))

    result = prepare(
        request, helm=helm, paths=DeploymentContext.local(repo_root=tmp_path).paths, env={}, retry_policy=_POLICY
    )

    assert result.read_bytes() == b"operator chart"
    assert [c.argv[1:3] for c in runner.calls] == [["show", "chart"]]


@pytest.mark.parametrize("prepare", [prepare_cached_chart, prepare_cached_dagster_chart_no_schema])
def test_an_operator_supplied_chart_takes_no_cache_lock(tmp_path: Path, prepare) -> None:
    # Its directory may be read-only; the lock file would be created beside it.
    request = _supplied(_request(tmp_path))
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_bytes(b"operator chart")
    helm = Helm(_ShowOkRunner(b"upstream"), PathExecutableResolver(overrides={"helm": Path("helm")}))

    prepare(request, helm=helm, paths=DeploymentContext.local(repo_root=tmp_path).paths, env={}, retry_policy=_POLICY)

    assert [p.name for p in request.package_path.parent.iterdir()] == [request.package_path.name]


@pytest.mark.parametrize("prepare", [prepare_cached_chart, prepare_cached_dagster_chart_no_schema])
@pytest.mark.parametrize("content", [None, b"corrupt"], ids=["missing", "unreadable"])
def test_an_operator_supplied_chart_is_never_downloaded_into(
    tmp_path: Path,
    prepare,
    content: bytes | None,
) -> None:
    # Filling the path would make the next run read a downloaded file as the operator's, unpinned from then on.
    request = _supplied(_request(tmp_path))
    if content is not None:
        request.package_path.parent.mkdir(parents=True)
        request.package_path.write_bytes(content)
    runner = _FailingShowRunner(b"upstream")
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))

    with pytest.raises(ValueError, match="TRINO_CHART_PACKAGE_PATH names .* not a Helm chart archive"):
        prepare(
            request, helm=helm, paths=DeploymentContext.local(repo_root=tmp_path).paths, env={}, retry_policy=_POLICY
        )

    assert not any(c.argv[1] == "pull" for c in runner.calls)
    assert (request.package_path.read_bytes() if content is not None else None) == content


def test_an_override_whose_file_disappears_after_resolution_is_not_filled_unpinned(tmp_path: Path) -> None:
    from olf.common.deployment.charts import prepare_chart, resolve_chart_setting

    local_package = tmp_path / "my-trino.tgz"
    local_package.write_bytes(b"operator chart")
    setting = resolve_chart_setting(
        "trino",
        {"TRINO_CHART_PACKAGE_PATH": str(local_package)},
        helm_cache_dir=tmp_path / "helm",
        cache_root=tmp_path / "cache",
        catalog_path=tmp_path / "no-catalog.yaml",
        installed=False,
    )
    local_package.unlink()
    runner = _FailingShowRunner(b"upstream")
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    paths = DeploymentContext.local(repo_root=tmp_path).paths

    with pytest.raises(ValueError, match="TRINO_CHART_PACKAGE_PATH"):
        prepare_chart(setting, helm=helm, paths=paths, env={}, retry_policy=_POLICY)

    assert not local_package.exists()
    assert not any(c.argv[1] == "pull" for c in runner.calls)


def test_a_download_lands_at_a_package_path_that_is_not_helms_own_name(tmp_path: Path) -> None:
    request = ChartRequest(
        **{
            **_request(tmp_path).__dict__,
            "package_path": tmp_path / "elsewhere" / "trino.tgz",
            "sha256": hashlib.sha256(b"upstream").hexdigest(),
        }
    )
    context = DeploymentContext.local(repo_root=tmp_path)
    helm = Helm(_FailingShowRunner(b"upstream"), PathExecutableResolver(overrides={"helm": Path("helm")}))

    result = prepare_cached_chart(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)

    assert result.read_bytes() == b"upstream"


class _DagsterPackagingRunner(RecordingRunner):
    """Fakes `helm pull --destination` (writes a real gzip tarball shaped
    like Dagster's upstream chart, schema file included) and `helm package`
    (writes the naturally-named `.tgz` `helm package` would produce), so the
    digest check, extraction, schema-strip, and rename steps under test all
    have real files to act on.
    """

    def __init__(self, *, archive_bytes: bytes | None = None) -> None:
        super().__init__(CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0))
        self._archive_bytes = archive_bytes if archive_bytes is not None else _fake_dagster_archive_bytes()

    def run(self, command, **kwargs):  # type: ignore[override]
        argv = list(command.argv) if hasattr(command, "argv") else [str(p) for p in command]
        self.calls.append(RecordedCall(argv=argv, kwargs=kwargs))

        if argv[1] == "pull" and "--destination" in argv:
            destination = Path(argv[argv.index("--destination") + 1])
            (destination / "dagster-1.13.6.tgz").write_bytes(self._archive_bytes)
        elif argv[1] == "package":
            destination = Path(argv[argv.index("--destination") + 1])
            (destination / "dagster-1.13.6.tgz").write_bytes(b"fake-chart")

        return CommandResult(argv=tuple(argv), returncode=0, stdout="", stderr="", duration_seconds=0.0)


def test_dagster_chart_reuses_valid_cached_package(tmp_path: Path) -> None:
    request = _dagster_request(tmp_path)
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_text("cached")
    runner = RecordingRunner(CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0))
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    result = prepare_cached_dagster_chart_no_schema(
        request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY
    )

    assert result == request.package_path
    assert len(runner.calls) == 1  # only the `helm show chart` cache-validity check
    assert runner.calls[0].argv[1:3] == ["show", "chart"]


def test_dagster_chart_strips_schema_and_repackages_under_no_schema_name(tmp_path: Path) -> None:
    request = _dagster_request(tmp_path)
    runner = _DagsterPackagingRunner()
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    result = prepare_cached_dagster_chart_no_schema(
        request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY
    )

    assert result == request.package_path
    assert request.package_path.is_file()
    assert request.package_path.read_bytes() == b"fake-chart"

    subcommands = [tuple(c.argv[1:3]) for c in runner.calls]
    assert ("repo", "add") in subcommands
    assert ("repo", "update") in subcommands
    pull_call = next(c for c in runner.calls if c.argv[1:3] == ["pull", "dagster/dagster"])
    assert "--destination" in pull_call.argv
    assert "--untar" not in pull_call.argv
    package_call = next(c for c in runner.calls if c.argv[1] == "package")
    assert package_call.argv[2].endswith("/dagster")  # packaged the extracted chart dir, schema already deleted


def test_dagster_chart_verifies_downloaded_digest_before_repack(tmp_path: Path) -> None:
    """An installed distribution pins the pristine upstream Dagster chart's
    digest via the component catalog - it must be checked against the
    downloaded archive before extraction, since the repacked artifact's own
    digest never matches (its content changed)."""
    archive_bytes = _fake_dagster_archive_bytes()
    request = _dagster_request(tmp_path)
    request = ChartRequest(**{**request.__dict__, "sha256": hashlib.sha256(archive_bytes).hexdigest()})
    runner = _DagsterPackagingRunner(archive_bytes=archive_bytes)
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    result = prepare_cached_dagster_chart_no_schema(
        request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY
    )

    assert result == request.package_path
    assert request.package_path.read_bytes() == b"fake-chart"


def test_dagster_chart_rejects_digest_mismatch(tmp_path: Path) -> None:
    request = _dagster_request(tmp_path)
    request = ChartRequest(**{**request.__dict__, "sha256": "0" * 64})
    runner = _DagsterPackagingRunner()
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    try:
        prepare_cached_dagster_chart_no_schema(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)
    except ValueError as exc:
        assert "digest" in str(exc)
    else:
        raise AssertionError("expected a digest-mismatch ValueError")

    assert not request.package_path.exists()
    # The mismatch must be caught before the archive is ever unpacked.
    assert not any(c.argv[1] == "package" for c in runner.calls)


def test_dagster_chart_writes_a_digest_sidecar_for_a_pinned_cache_entry(tmp_path: Path) -> None:
    archive_bytes = _fake_dagster_archive_bytes()
    request = _dagster_request(tmp_path)
    request = ChartRequest(**{**request.__dict__, "sha256": hashlib.sha256(archive_bytes).hexdigest()})
    runner = _DagsterPackagingRunner(archive_bytes=archive_bytes)
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    prepare_cached_dagster_chart_no_schema(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)

    sidecar = request.package_path.with_name(request.package_path.name + ".sha256")
    assert sidecar.is_file()
    derivative = hashlib.sha256(request.package_path.read_bytes()).hexdigest()
    assert sidecar.read_text().split() == [derivative, request.sha256]


def test_dagster_chart_reuses_a_pinned_cache_entry_whose_sidecar_matches(tmp_path: Path) -> None:
    request = _dagster_request(tmp_path)
    request = ChartRequest(**{**request.__dict__, "sha256": "a" * 64})
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_bytes(b"cached-derivative")
    sidecar = request.package_path.with_name(request.package_path.name + ".sha256")
    sidecar.write_text(f"{hashlib.sha256(b'cached-derivative').hexdigest()} {'a' * 64}\n")
    runner = RecordingRunner(CommandResult(argv=(), returncode=0, stdout="", stderr="", duration_seconds=0.0))
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    result = prepare_cached_dagster_chart_no_schema(
        request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY
    )

    assert result == request.package_path
    assert request.package_path.read_bytes() == b"cached-derivative"
    assert len(runner.calls) == 1  # only the `helm show chart` cache-validity check


def test_dagster_chart_rebuilds_a_derivative_of_an_upstream_the_catalog_no_longer_pins(tmp_path: Path) -> None:
    # A checkout's derivative path carries only the version: a re-pinned upstream at the same version must not
    # reuse the derivative built from the old archive.
    archive_bytes = _fake_dagster_archive_bytes()
    request = _dagster_request(tmp_path)
    request = ChartRequest(**{**request.__dict__, "sha256": hashlib.sha256(archive_bytes).hexdigest()})
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_bytes(b"derivative-of-the-old-upstream")
    sidecar = request.package_path.with_name(request.package_path.name + ".sha256")
    sidecar.write_text(f"{hashlib.sha256(b'derivative-of-the-old-upstream').hexdigest()} {'b' * 64}\n")
    runner = _DagsterPackagingRunner(archive_bytes=archive_bytes)
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    prepare_cached_dagster_chart_no_schema(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)

    assert request.package_path.read_bytes() == b"fake-chart"
    assert any(c.argv[1:3] == ["pull", "dagster/dagster"] for c in runner.calls)


def test_dagster_chart_redownloads_when_a_pinned_cache_entry_has_no_sidecar(tmp_path: Path) -> None:
    """A structurally-valid but corrupted-or-replaced cached derivative must
    not be trusted just because `helm show chart` can parse it - a missing
    or mismatched digest sidecar must force a fresh, re-verified download.
    """
    archive_bytes = _fake_dagster_archive_bytes()
    request = _dagster_request(tmp_path)
    request = ChartRequest(**{**request.__dict__, "sha256": hashlib.sha256(archive_bytes).hexdigest()})
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_bytes(b"corrupted-but-helm-parses-it")
    runner = _DagsterPackagingRunner(archive_bytes=archive_bytes)
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    result = prepare_cached_dagster_chart_no_schema(
        request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY
    )

    assert result == request.package_path
    assert request.package_path.read_bytes() == b"fake-chart"  # freshly re-packaged, not the corrupted bytes
    assert any(c.argv[1:3] == ["pull", "dagster/dagster"] for c in runner.calls)


def test_dagster_chart_rebuilds_when_the_digest_sidecar_is_not_decodable(tmp_path: Path) -> None:
    archive_bytes = _fake_dagster_archive_bytes()
    request = _dagster_request(tmp_path)
    request = ChartRequest(**{**request.__dict__, "sha256": hashlib.sha256(archive_bytes).hexdigest()})
    request.package_path.parent.mkdir(parents=True)
    request.package_path.write_bytes(b"cached-derivative")
    request.package_path.with_name(request.package_path.name + ".sha256").write_bytes(b"\xff")
    runner = _DagsterPackagingRunner(archive_bytes=archive_bytes)
    helm = Helm(runner, PathExecutableResolver(overrides={"helm": Path("helm")}))
    context = DeploymentContext.local(repo_root=tmp_path)

    prepare_cached_dagster_chart_no_schema(request, helm=helm, paths=context.paths, env={}, retry_policy=_POLICY)

    assert request.package_path.read_bytes() == b"fake-chart"
