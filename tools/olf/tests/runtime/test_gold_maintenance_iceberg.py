"""`maintain_gold_iceberg` with the real Floe on real Iceberg tables on local disk."""

from __future__ import annotations

import os
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("floe")
pytest.importorskip("sqlalchemy")  # PyIceberg's SQL catalog stands in for Polaris
pa = pytest.importorskip("pyarrow")
from floe.config.storage import StorageDefinition  # noqa: E402
from openlakeforge_runtime.gold_maintenance import maintain_gold_iceberg  # noqa: E402
from pyiceberg.catalog import Catalog, load_catalog  # noqa: E402
from pyiceberg.expressions import AlwaysTrue  # noqa: E402
from pyiceberg.io.pyarrow import ArrowScan  # noqa: E402
from pyiceberg.table import Table  # noqa: E402

DAY = 86_400
BUILDS = 12  # 23 snapshots: the first build adds one, every full replace after it a delete and an append


def _catalog(tmp_path: Path) -> Catalog:
    catalog = load_catalog("test", type="sql", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}")
    catalog.create_namespace("sales_gold")
    return catalog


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
    """Simulated time: PyIceberg and Floe both read `time.time`, and files are stamped with it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
        self.root, self.now, self.stamped = root, time.time(), set()
        monkeypatch.setattr(time, "time", lambda: self.now)

    def advance(self, days: float) -> None:
        """Stamp the files written since the last call with the current time, then move on."""
        for path in _files(self.root).keys() - self.stamped:
            os.utime(path, (self.now, self.now))
            self.stamped.add(path)
        self.now += days * DAY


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


def _maintain(catalog: Catalog, *, dry_run: bool = False) -> dict[str, dict]:
    """The job's default settings; one result per table name."""
    results = maintain_gold_iceberg(
        catalog,
        ["sales_gold"],
        storage=StorageDefinition(
            name="lakehouse_gold",
            type="local",
            bucket=None,
            region=None,
            account=None,
            container=None,
            prefix=None,
            endpoint=None,
            path_style_access=None,
        ),
        older_than_days=7,
        retain_last=10,
        orphan_delay_days=7,
        dry_run=dry_run,
        log=lambda message, fields: None,
    )
    return {result["table"]: result for result in results}


def test_old_snapshots_and_their_unreferenced_files_go_while_every_ref_keeps_its_rows(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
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
    # 23 snapshots, less the newest 10, less the tagged and the branched one
    assert result["expired_snapshots"] == 11
    assert len(table.snapshots()) == 12
    # builds 1 and 2 are held by the refs, 8 to 12 by the newest 10 snapshots
    assert {build for build, path in data_files.items() if path.exists()} == {1, 2, 8, 9, 10, 11, 12}
    assert not old_stray.exists()
    assert young_stray.exists()
    deleted = before.keys() - _files(tmp_path).keys()
    assert (result["orphan_files"], result["orphan_bytes"]) == (len(deleted), sum(before[path] for path in deleted))
    assert table.scan().to_arrow().to_pylist() == [{"build": 12}]
    refs = {name: table.scan(snapshot_id=ref.snapshot_id).to_arrow().to_pylist() for name, ref in table.refs().items()}
    assert refs == {"main": [{"build": 12}], "audit": [{"build": 1}], "replay": [{"build": 2}]}


def test_the_dry_run_reports_snapshots_orphan_files_and_bytes_and_changes_nothing(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    table, _ = _build_table(catalog, "orders")
    _stray(table, "one.parquet", b"123")
    _stray(table, "two.parquet", b"45678")
    _age(tmp_path)
    snapshots = [snapshot.snapshot_id for snapshot in table.snapshots()]
    before = _files(tmp_path)

    result = _maintain(catalog, dry_run=True)["orders"]

    assert "error" not in result
    assert result["snapshots_past_window"] == 13
    assert (result["orphan_files"], result["orphan_bytes"]) == (2, 8)
    assert [snapshot.snapshot_id for snapshot in catalog.load_table(("sales_gold", "orders")).snapshots()] == snapshots
    assert _files(tmp_path) == before


def test_a_listing_without_the_current_metadata_deletes_nothing_and_fails_only_that_table(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
    # Metadata written outside the table location: listing the location cannot find the current metadata file.
    broken, _ = _build_table(catalog, "broken", **{"write.metadata.path": f"file://{tmp_path}/elsewhere"})
    healthy, _ = _build_table(catalog, "healthy")
    _stray(broken, "stray.parquet", b"stray")
    healthy_stray = _stray(healthy, "stray.parquet", b"stray")
    _age(tmp_path)
    before = _files(_path(broken.location())) | _files(tmp_path / "elsewhere")

    results = _maintain(catalog)

    assert "nothing was deleted" in results["broken"]["error"]
    assert before.keys() <= _files(tmp_path).keys()
    assert "error" not in results["healthy"]
    assert results["healthy"]["expired_snapshots"] == 13
    assert not healthy_stray.exists()


def test_a_rerun_straight_after_a_run_finds_nothing_left_to_do(tmp_path: Path) -> None:
    catalog = _catalog(tmp_path)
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


def test_weekly_maintenance_bounds_the_storage_of_a_table_replaced_daily(tmp_path: Path, clock: _Clock) -> None:
    # A replace is two snapshots, so the 7-day window (14) decides what stays, not the newest 10. The metadata log
    # keeps `write.metadata.previous-versions-max` (100) earlier files, each listing that log: at 8 commits a week,
    # every kept file has a full log, and the bytes level off, from commit 200, in week 25.
    bounds = {"data": 7, "manifest list": 14, "manifest": 14, "metadata": 101}
    settled, weeks, control_weeks = 25, 28, 6
    catalog = _catalog(tmp_path)
    catalog.create_namespace("unmaintained")
    schema = pa.schema([("build", pa.int64())])
    table, control = [catalog.create_table((space, "orders"), schema) for space in ("sales_gold", "unmaintained")]
    sizes, control_sizes = [], []
    for week in range(weeks):
        for day in range(7):
            clock.advance(1)
            build = pa.table({"build": [week * 7 + day] * 1000})
            table.overwrite(build)
            if week < control_weeks:
                control.overwrite(build)
        clock.advance(1 / 24)
        assert "error" not in _maintain(catalog)["orders"]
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


def test_daily_appends_lose_no_row_and_keep_little_besides_the_current_data(tmp_path: Path, clock: _Clock) -> None:
    catalog = _catalog(tmp_path)
    table = catalog.create_table(("sales_gold", "events"), pa.schema([("id", pa.int64()), ("payload", pa.binary())]))
    rows = 0
    for week in range(10):
        for _ in range(7):
            clock.advance(1)
            # about 200 kB a day that does not compress: smaller files would make the metadata the larger part
            payload = [os.urandom(100) for _ in range(2000)]
            table.append(pa.table({"id": range(rows, rows + 2000), "payload": payload}))
            rows += 2000
        clock.advance(1 / 24)
        assert "error" not in _maintain(catalog)["events"]
        files = _files(_path(table.refresh().location()))
        current = table.inspect.files()
        # no dead data: the data on disk is exactly what the current snapshot reads
        assert {path for path in files if path.suffix == ".parquet"} == {
            _path(uri) for uri in current["file_path"].to_pylist()
        }, week + 1
        assert sum(files.values()) <= 1.25 * sum(current["file_size_in_bytes"].to_pylist()), week + 1

    assert sorted(table.scan(selected_fields=("id",)).to_arrow()["id"].to_pylist()) == list(range(rows))


def test_an_interrupted_build_is_removed_only_after_the_orphan_delay(tmp_path: Path, clock: _Clock) -> None:
    catalog = _catalog(tmp_path)
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    _replaced_daily(clock, table, range(1, 4))
    clock.advance(1)
    committed = _files(tmp_path).keys()
    # the build writes its data and manifests, and dies before the commit
    table.transaction().overwrite(pa.table({"build": [99]}))
    left = _files(tmp_path).keys() - committed
    assert {path.suffix for path in left} == {".parquet", ".avro"}

    clock.advance(1 / 24)
    assert _maintain(catalog)["orders"]["orphan_files"] == 0
    assert left <= _files(tmp_path).keys()
    clock.advance(7)
    before = _files(tmp_path).keys()
    result = _maintain(catalog)["orders"]

    assert "error" not in result
    assert before - _files(tmp_path).keys() == left
    assert _rows(table) == [{"build": 3}]


def test_a_slow_build_that_maintenance_overtakes_still_commits(tmp_path: Path, clock: _Clock) -> None:
    catalog = _catalog(tmp_path)
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    _replaced_daily(clock, table, range(1, 9))
    clock.advance(1)
    slow = table.transaction()
    slow.overwrite(pa.table({"build": [99]}))
    clock.advance(6)

    assert _maintain(catalog)["orders"]["expired_snapshots"] > 0
    slow.commit_transaction()

    assert _rows(table) == [{"build": 99}]


def test_a_scan_planned_before_maintenance_still_reads_its_rows(tmp_path: Path, clock: _Clock) -> None:
    catalog = _catalog(tmp_path)
    table = catalog.create_table(("sales_gold", "orders"), pa.schema([("build", pa.int64())]))
    snapshots = _replaced_daily(clock, table, range(1, 15))
    clock.advance(1 / 24)
    # 6 days old, and no longer among the newest 10 snapshots: only its age keeps it
    scan = table.scan(snapshot_id=snapshots[8])
    tasks = list(scan.plan_files())

    assert _maintain(catalog)["orders"]["orphan_files"] > 0

    read = ArrowScan(table.metadata, table.io, scan.projection(), AlwaysTrue()).to_table(tasks)
    assert read.to_pylist() == [{"build": 8}]
