"""`maintain_tables` with the Bergman the project-code image carries, on real Iceberg tables on local disk.

Bergman runs in its own pinned image and reads the tables through a small REST catalog served here over PyIceberg's SQL
catalog. Without Docker it skips, unless OLF_REQUIRE_DAGSTER is set, as the runtime job in checks.yml does.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from urllib.parse import urlsplit

import pytest
import yaml

pytest.importorskip("sqlalchemy")  # PyIceberg's SQL catalog stands in for Polaris
pa = pytest.importorskip("pyarrow")
import pyiceberg.table.metadata  # noqa: E402
import pyiceberg.table.update  # noqa: E402
from openlakeforge_runtime.iceberg_maintenance import maintain_tables  # noqa: E402
from pyiceberg.catalog import Catalog, load_catalog  # noqa: E402
from pyiceberg.catalog.rest import CommitTableRequest  # noqa: E402
from pyiceberg.expressions import AlwaysTrue  # noqa: E402
from pyiceberg.io.pyarrow import ArrowScan, _dataframe_to_data_files  # noqa: E402
from pyiceberg.manifest import ManifestEntryStatus  # noqa: E402
from pyiceberg.table import Table  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[4]
IMAGE = yaml.safe_load((REPO_ROOT / "release/component-catalog.yaml").read_text())["components"]["images"]["bergman"]
if shutil.which("docker") is None or subprocess.run(["docker", "info"], capture_output=True).returncode:
    if os.environ.get("OLF_REQUIRE_DAGSTER"):
        raise RuntimeError("docker is needed to run Bergman")
    pytest.skip("docker is not available to run Bergman", allow_module_level=True)

DAY = 86_400
BUILDS = 12  # 23 snapshots: the first build adds one, every full replace after it a delete and an append


def _handler(catalog: Catalog) -> type[BaseHTTPRequestHandler]:
    """The part of the Iceberg REST protocol Bergman uses."""
    lock = Lock()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, body: dict) -> None:
            content = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def _table(self, location: str) -> None:
            self._answer(200, {"metadata-location": location, "metadata": json.loads(_path(location).read_text())})

        def do_GET(self) -> None:
            with lock:
                match urlsplit(self.path).path.strip("/").split("/")[1:]:
                    case ["config"]:
                        self._answer(200, {"defaults": {}, "overrides": {}})
                    case ["namespaces"]:
                        self._answer(200, {"namespaces": catalog.list_namespaces()})
                    case ["namespaces", _]:
                        self._answer(200, {"namespace": [self.path.rsplit("/", 1)[-1]], "properties": {}})
                    case ["namespaces", schema, "tables"]:
                        names = [{"namespace": [schema], "name": name} for _, name in catalog.list_tables(schema)]
                        self._answer(200, {"identifiers": names})
                    case ["namespaces", schema, "tables", name]:
                        self._table(catalog.load_table((schema, name)).metadata_location)
                    case _:
                        self._answer(404, {"error": {"message": self.path, "type": "NotFound", "code": 404}})

        def do_POST(self) -> None:
            with lock:
                *_, schema, _, name = urlsplit(self.path).path.split("/")
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                for update in body["updates"]:
                    if update["action"] == "add-snapshot":  # Bergman stamps it with the real clock
                        update["snapshot"]["timestamp-ms"] = int(time.time() * 1000)
                request = CommitTableRequest.model_validate(body)
                table = catalog.load_table((schema, name))
                self._table(catalog.commit_table(table, request.requirements, request.updates).metadata_location)

        def log_message(self, *args: object) -> None:
            pass

    return Handler


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """A folder in the checkout: Docker installed as a snap cannot see the one in /tmp."""
    parent = REPO_ROOT / ".tmp"
    parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as directory:
        yield Path(directory)


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Catalog]:
    catalog = load_catalog("test", type="sql", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}")
    catalog.create_namespace("sales_gold")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(catalog))
    Thread(target=server.serve_forever, daemon=True).start()
    catalog.properties |= {
        "uri": f"http://127.0.0.1:{server.server_port}",
        "token": "token",
        "s3.access-key-id": "key",
        "s3.secret-access-key": "secret",
    }
    # PyIceberg stamps snapshots from `time.time` but table metadata from `datetime`; the tests move only the first.
    for module in (pyiceberg.table.metadata, pyiceberg.table.update):
        monkeypatch.setattr(module, "datetime_to_millis", lambda _: int(time.time() * 1000))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))  # the container sees only this directory
    command = tmp_path / "bin/bergman"
    command.parent.mkdir()
    command.write_text(
        "#!/bin/sh\n"
        f"exec docker run --rm --network host --user {os.getuid()}:{os.getgid()} -v '{tmp_path}:{tmp_path}' "
        f'-e BERGMAN_CATALOG_TOKEN -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY {IMAGE} "$@"\n'
    )
    command.chmod(0o755)
    monkeypatch.setenv("PATH", str(command.parent), prepend=":")
    yield catalog
    server.shutdown()
    server.server_close()


def _path(uri: str) -> Path:
    return Path(urlsplit(uri).path)


def _files(root: Path) -> dict[Path, int]:
    return {path: path.stat().st_size for path in root.rglob("*") if path.is_file()}


def _stray(table: Table, name: str, content: bytes) -> Path:
    """A file under the table location that no metadata references, as a failed build leaves behind."""
    path = _path(table.location()) / "data" / name
    path.write_bytes(content)
    return path


def _age(root: Path) -> None:
    then = time.time() - 30 * DAY
    for path in _files(root):
        os.utime(path, (then, then))


class _Clock:
    """Simulated days, all in the past: PyIceberg reads `time.time`, and files are stamped with it.

    Bergman reads the real clock, so `_maintain` adds the days between the two to every age it passes.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.root, self.behind, self.stamped = root, 90, set()
        self.real = time.time
        monkeypatch.setattr(time, "time", lambda: self.real() - self.behind * DAY)

    def advance(self, days: int) -> None:
        """Stamp the files written since the last call with the current time, then move on."""
        self.stamp()
        self.behind -= days
        assert self.behind >= 0

    def stamp(self) -> None:
        for path in _files(self.root).keys() - self.stamped:
            os.utime(path, (time.time(), time.time()))
            self.stamped.add(path)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Clock:
    return _Clock(monkeypatch, tmp_path)


def _replaced_daily(clock: _Clock, table: Table, builds: range) -> dict[int, int]:
    """One full replace a day; the snapshot that holds each build."""
    snapshots = {}
    for build in builds:
        clock.advance(1)
        table.overwrite(pa.table({"build": [build]}))
        snapshots[build] = table.current_snapshot().snapshot_id
    return snapshots


def _replaced_in_one_snapshot(clock: _Clock, table: Table, build: int) -> int:
    """One replace a day later with the calls dbt-polars makes, where `overwrite` adds two snapshots."""
    clock.advance(1)
    with table.transaction() as transaction, transaction.update_snapshot().overwrite() as snapshot:
        for task in table.scan().plan_files():
            snapshot.delete_data_file(task.file)
        for file in _dataframe_to_data_files(transaction.table_metadata, pa.table({"build": [build]}), table.io):
            snapshot.append_data_file(file)
    return table.refresh().current_snapshot().snapshot_id


def _manifests(table: Table) -> int:
    return len(table.refresh().current_snapshot().manifests(table.io))


def _rows(table: Table) -> list[dict]:
    return table.refresh().scan().to_arrow().to_pylist()


def _build_table(catalog: Catalog, name: str, **properties: str) -> tuple[Table, dict[int, Path]]:
    """A table fully replaced `BUILDS` times, 30 days ago, and the data file each build wrote."""
    data_files = {}
    now = time.time
    with pytest.MonkeyPatch.context() as clock:
        clock.setattr(time, "time", lambda: now() - 30 * DAY)  # PyIceberg stamps snapshots from it
        table = catalog.create_table(("sales_gold", name), pa.schema([("build", pa.int64())]), properties=properties)
        for build in range(1, BUILDS + 1):
            table.overwrite(pa.table({"build": [build]}))
            (data_file,) = table.inspect.files()["file_path"].to_pylist()
            data_files[build] = _path(data_file)
    return table, data_files


def _maintain(
    catalog: Catalog, clock: _Clock | None = None, *, dry_run: bool = False, compact: bool = False
) -> dict[str, dict]:
    """The job's default settings; one result per table name."""
    behind = 0
    if clock is not None:
        clock.stamp()
        behind = clock.behind
    results = maintain_tables(
        catalog,
        ["sales_gold"],
        compact=compact,
        older_than_days=7 + behind,
        retain_last=10,
        orphan_delay_days=7 + behind,
        dry_run=dry_run,
        log=lambda message, fields: None,
    )
    return {result["table"]: result for result in results}


def test_old_snapshots_and_their_unreferenced_files_go_while_every_ref_keeps_its_rows(
    tmp_path: Path, catalog: Catalog
) -> None:
    table, data_files = _build_table(catalog, "orders")
    first, _, second = [snapshot.snapshot_id for snapshot in table.metadata.snapshots[:3]]
    table.manage_snapshots().create_tag(first, "audit").create_branch(second, "replay").commit()
    old_stray = _stray(table, "old-stray.parquet", b"old")
    _age(tmp_path)
    young_stray = _stray(table, "young-stray.parquet", b"young")
    before = _files(tmp_path)

    result = _maintain(catalog)["orders"]

    table = catalog.load_table(("sales_gold", "orders"))
    assert "error" not in result
    # 23 snapshots, less the newest 10 of each branch: 10 of main, and 3 of replay, the tagged one among them
    assert result["expired_snapshots"] == 10
    assert len(table.snapshots()) == 13
    # builds 1 and 2 are held by the refs, 8 to 12 by the newest 10 snapshots; the data files of those builds are left
    scans = [table.scan(snapshot_id=snapshot.snapshot_id).to_arrow() for snapshot in table.snapshots()]
    assert {row["build"] for rows in scans for row in rows.to_pylist()} == {1, 2, 8, 9, 10, 11, 12}
    assert {build for build, path in data_files.items() if path.exists()} == {1, 2, 8, 9, 10, 11, 12}
    assert not old_stray.exists()
    assert young_stray.exists()
    deleted = before.keys() - _files(tmp_path).keys()
    assert result["orphan_files"] == len(deleted)
    # Bergman does not know the size of a manifest list
    assert result["orphan_bytes"] == sum(before[path] for path in deleted if not path.name.startswith("snap-"))
    assert table.scan().to_arrow().to_pylist() == [{"build": 12}]
    refs = {name: table.scan(snapshot_id=ref.snapshot_id).to_arrow().to_pylist() for name, ref in table.refs().items()}
    assert refs == {"main": [{"build": 12}], "audit": [{"build": 1}], "replay": [{"build": 2}]}


def test_the_dry_run_reports_snapshots_and_orphan_files_and_changes_nothing(tmp_path: Path, catalog: Catalog) -> None:
    table, _ = _build_table(catalog, "orders")
    _stray(table, "one.parquet", b"123")
    _stray(table, "two.parquet", b"45678")
    _age(tmp_path)
    snapshots = [snapshot.snapshot_id for snapshot in table.snapshots()]
    before = _files(tmp_path)

    result = _maintain(catalog, dry_run=True)["orders"]

    assert "error" not in result
    assert result["expired_snapshots"] == 13
    assert result["orphan_files"] == 2
    assert [snapshot.snapshot_id for snapshot in catalog.load_table(("sales_gold", "orders")).snapshots()] == snapshots
    assert _files(tmp_path) == before


def test_metadata_outside_the_table_location_is_kept(tmp_path: Path, catalog: Catalog) -> None:
    table, _ = _build_table(catalog, "orders", **{"write.metadata.path": f"file://{tmp_path}/elsewhere"})
    stray = _stray(table, "stray.parquet", b"stray")
    _age(tmp_path)

    result = _maintain(catalog)["orders"]

    assert "error" not in result
    assert result["expired_snapshots"] == 13
    assert not stray.exists()
    table = catalog.load_table(("sales_gold", "orders"))
    assert all(table.scan(snapshot_id=snapshot.snapshot_id).to_arrow() is not None for snapshot in table.snapshots())
    assert _rows(table) == [{"build": 12}]


def test_a_rerun_straight_after_a_run_finds_nothing_left_to_do(tmp_path: Path, catalog: Catalog) -> None:
    _build_table(catalog, "orders")
    _age(tmp_path)
    assert _maintain(catalog)["orders"]["orphan_files"] > 0
    before = _files(tmp_path)

    result = _maintain(catalog)["orders"]

    assert "error" not in result
    assert (result["expired_snapshots"], result["orphan_files"], result["orphan_bytes"]) == (0, 0, 0)
    assert _files(tmp_path) == before


def _kinds(table: Table) -> dict[str, list[int]]:
    """The size of every file under the table location, by what it is."""
    kinds: dict[str, list[int]] = {"data": [], "manifest list": [], "manifest": [], "metadata": []}
    for path, size in _files(_path(table.location())).items():
        if path.suffix == ".parquet":
            kind = "data"
        elif path.name.endswith(".metadata.json"):
            kind = "metadata"
        else:
            kind = "manifest list" if path.name.startswith("snap-") else "manifest"
        kinds[kind].append(size)
    return kinds


def test_weekly_maintenance_bounds_the_storage_of_a_table_replaced_daily(
    tmp_path: Path, catalog: Catalog, clock: _Clock
) -> None:
    # A replace is two snapshots, so the 7-day window (14) decides what stays, not the newest 10. The metadata log keeps
    # 20 earlier files here, each listing that log: at 8 commits a week, every kept file has a full log, and the bytes
    # level off, from commit 40, in week 5.
    bounds = {"data": 7, "manifest list": 14, "manifest": 14, "metadata": 21}
    settled, weeks, control_weeks = 6, 10, 6
    catalog.create_namespace("unmaintained")
    schema = pa.schema([("build", pa.int64())])
    table, control = [
        catalog.create_table((space, "orders"), schema, properties={"write.metadata.previous-versions-max": "20"})
        for space in ("sales_gold", "unmaintained")
    ]
    sizes, control_sizes = [], []
    for week in range(weeks):
        for day in range(7):
            clock.advance(1)
            build = pa.table({"build": [week * 7 + day] * 1000})
            table.overwrite(build)
            if week < control_weeks:
                control.overwrite(build)
        assert "error" not in _maintain(catalog, clock)["orders"]
        table.refresh()
        kinds = _kinds(table)
        assert {kind: len(files) for kind, files in kinds.items() if len(files) > bounds[kind]} == {}, week + 1
        sizes.append(sum(map(sum, kinds.values())))
        if week < control_weeks:
            control_sizes.append(sum(map(sum, _kinds(control).values())))

    assert max(sizes[settled:]) <= sizes[settled - 1] * 1.01
    # the same builds without maintenance: more files and more bytes every week
    assert control_sizes == sorted(set(control_sizes))
    assert control_sizes[-1] > 2 * sizes[control_weeks - 1]
    assert len(_kinds(control)["data"]) == control_weeks * 7
    assert _rows(table) == [{"build": weeks * 7 - 1}] * 1000


def test_daily_appends_lose_no_row_and_keep_little_besides_the_current_data(
    tmp_path: Path, catalog: Catalog, clock: _Clock
) -> None:
    table = catalog.create_table(("sales_gold", "events"), pa.schema([("id", pa.int64()), ("payload", pa.binary())]))
    rows = 0
    for week in range(10):
        for _ in range(7):
            clock.advance(1)
            # about 200 kB a day that does not compress: smaller files would make the metadata the larger part
            payload = [os.urandom(100) for _ in range(2000)]
            table.append(pa.table({"id": range(rows, rows + 2000), "payload": payload}))
            rows += 2000
        assert "error" not in _maintain(catalog, clock)["events"]
        files = _files(_path(table.refresh().location()))
        current = table.inspect.files()
        # no dead data: the data on disk is exactly what the current snapshot reads
        assert {path for path in files if path.suffix == ".parquet"} == {
            _path(uri) for uri in current["file_path"].to_pylist()
        }, week + 1
        assert sum(files.values()) <= 1.25 * sum(current["file_size_in_bytes"].to_pylist()), week + 1

    assert sorted(table.scan(selected_fields=("id",)).to_arrow()["id"].to_pylist()) == list(range(rows))


def test_weekly_maintenance_merges_the_manifests_dbt_polars_leaves(
    tmp_path: Path, catalog: Catalog, clock: _Clock
) -> None:
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    builds, counts = {}, []
    for week in range(6):
        for day in range(7):
            build = week * 7 + day
            builds[_replaced_in_one_snapshot(clock, table, build)] = build
        before = _manifests(table)
        planned = _maintain(catalog, clock, dry_run=True)["orders"]
        result = _maintain(catalog, clock)["orders"]
        assert "error" not in result
        assert result["expired_snapshots"] <= planned["expired_snapshots"]
        counts.append((before, _manifests(table)))
        assert result.get("manifests_after") == (1 if before >= 10 else None)
        kept = {snapshot.snapshot_id for snapshot in table.snapshots()} & builds.keys()
        assert len(kept) >= 7
        for snapshot in kept:
            assert table.scan(snapshot_id=snapshot).to_arrow().to_pylist() == [{"build": builds[snapshot]}]

    # one more manifest a build until there are 10 at maintenance; without the merge the last week would end with 42
    assert counts == [(7, 7), (14, 1), (8, 8), (15, 1), (8, 8), (15, 1)]
    assert _rows(table) == [{"build": 41}]


def test_a_table_written_a_moment_ago_is_compacted_and_the_commit_lists_the_files_it_replaced(catalog: Catalog) -> None:
    table = catalog.create_table(("sales_gold", "events"), pa.schema([("id", pa.int64())]))
    for batch in range(6):
        table.append(pa.table({"id": [batch]}))
    replaced = set(table.inspect.files()["file_path"].to_pylist())

    assert _maintain(catalog, compact=True)["events"]["compaction"] == "succeeded"

    assert sorted(row["id"] for row in _rows(table)) == list(range(6))
    assert len(table.inspect.files()) == 1
    # Trino checks this list before it commits a MERGE planned on the old files. Bergman 0.7.0 left it out, so the
    # MERGE committed and every row it had updated was there twice.
    removed = {
        entry.data_file.file_path
        for manifest in table.current_snapshot().manifests(table.io)
        for entry in manifest.fetch_manifest_entry(table.io, discard_deleted=False)
        if entry.status == ManifestEntryStatus.DELETED
    }
    assert removed == replaced


def test_a_build_in_progress_while_its_manifests_are_merged_still_commits(
    tmp_path: Path, catalog: Catalog, clock: _Clock
) -> None:
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    for build in range(12):
        _replaced_in_one_snapshot(clock, table, build)
    slow = table.transaction()
    slow.overwrite(pa.table({"build": [99]}))

    assert _maintain(catalog, clock)["orders"]["manifests_after"] == 1
    slow.commit_transaction()

    assert _rows(table) == [{"build": 99}]


def test_an_interrupted_build_is_removed_only_after_the_orphan_delay(
    tmp_path: Path, catalog: Catalog, clock: _Clock
) -> None:
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    _replaced_daily(clock, table, range(1, 4))
    clock.advance(1)
    committed = _files(tmp_path).keys()
    # the build writes its data and manifests, and dies before the commit
    table.transaction().overwrite(pa.table({"build": [99]}))
    left = _files(tmp_path).keys() - committed
    assert {path.suffix for path in left} == {".parquet", ".avro"}

    assert _maintain(catalog, clock)["orders"]["orphan_files"] == 0
    assert left <= _files(tmp_path).keys()
    clock.advance(7)
    before = _files(tmp_path).keys()
    result = _maintain(catalog, clock)["orders"]

    assert "error" not in result
    assert before - _files(tmp_path).keys() == left
    assert _rows(table) == [{"build": 3}]


def test_a_slow_build_that_maintenance_overtakes_still_commits(tmp_path: Path, catalog: Catalog, clock: _Clock) -> None:
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    _replaced_daily(clock, table, range(1, 9))
    clock.advance(1)
    slow = table.transaction()
    slow.overwrite(pa.table({"build": [99]}))
    clock.advance(6)

    assert _maintain(catalog, clock)["orders"]["expired_snapshots"] > 0
    slow.commit_transaction()

    assert _rows(table) == [{"build": 99}]


def test_a_scan_planned_before_maintenance_still_reads_its_rows(
    tmp_path: Path, catalog: Catalog, clock: _Clock
) -> None:
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    snapshots = _replaced_daily(clock, table, range(1, 15))
    # 6 days old, and no longer among the newest 10 snapshots: only its age keeps it
    scan = table.scan(snapshot_id=snapshots[8])
    tasks = list(scan.plan_files())

    assert _maintain(catalog, clock)["orders"]["orphan_files"] > 0

    read = ArrowScan(table.metadata, table.io, scan.projection(), AlwaysTrue()).to_table(tasks)
    assert read.to_pylist() == [{"build": 8}]
