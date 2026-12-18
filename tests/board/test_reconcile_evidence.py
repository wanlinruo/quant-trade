"""#881 临时 Parquet 仓库、真实看板写入、只读对账与并发边界。"""

import fcntl
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pyarrow as pa
import pytest

from qsys.data import schema
from qsys.data.board.collector_cli import Collector
from qsys.data.board.reconcile_evidence import check_reconciliation
from qsys.data.board.store import BoardStore
from qsys.data.pipeline import limit_list_evidence as limits
from qsys.data.query import WarehouseQuery
from qsys.data.query_budget import query_budget
from qsys.live.messages import MarketQuote
from tests.data.pipeline.test_sync_attempts import DAY, START, attempt, encode, path

U, Z, EXTRA = "600001.SH", "000002.SZ", "600003.SH"
AT = datetime(2026, 12, 16, 9, 25, 16)
RECORDED = datetime(2026, 12, 16, 19, 10, 9, 116427)
LIST = [(U, "U", 1, 0, "92500"), (Z, "Z", None, 1, "0")]


def write(warehouse, rows):
    data = [dict(dt=DAY, symbol=s, limit_type=k, limit_times=h, open_times=o, first_time=t)
            for s, k, h, o, t in rows]
    warehouse.write("limit_list_daily", pa.Table.from_pylist(data, schema=schema.LIMIT_LIST_DAILY),
                    year=DAY.year)


def record(start=START, rows=LIST):
    run = attempt(start)
    summary = run["steps"][-1]["progress"]["sync_consistency"]
    receipt = run["steps"][8]["progress"]["limit_list_evidence"]["days"][DAY.isoformat()]
    for s, k, h, o, t in rows:
        digest = limits._digest([(DAY.isoformat(), s, k, h, o, t)])
        summary["limits"][k]["sha256"] = receipt["requests"][k]["sha256"] = digest
    return run


def arguments(tmp_path, warehouse, *, first="92500", height=0):
    lock = tmp_path / "warehouse.lock"
    lock.touch()
    rows = [(U, "U", 1, 0, first), LIST[1]]
    write(warehouse, rows)
    run = record(rows=rows)
    store = BoardStore(tmp_path)
    store.save_preparation(
        DAY, prev_day=DAY-timedelta(days=1), limits={s: (11., 9.) for s in (U, Z, EXTRA)},
        prev_heights={U: height, Z: 0, EXTRA: 0}, heights_error=None, st_symbols=set(),
        concepts=None, concept_names={}, concept_error=None, prepared_at=AT.replace(hour=9, minute=0))
    quotes = {
        s: MarketQuote(symbol=s, at=AT, price=p, open=10, low=10, high=high, prev_close=10,
                       bid1=p, bid1_volume=100) for s, p, high in (
            (U, 11., 11.), (Z, 10.8, 11.), (EXTRA, 10.9, 10.9))
    }
    assert store.append_raw(DAY, AT, quotes)
    query = WarehouseQuery(warehouse)
    with closing(query._con):
        collector = Collector(store, query, None, None, "unused", lock=lock)
        collector.board = collector.restore(DAY)
        assert store.compact(DAY, AT.replace(hour=15, minute=10)) is None
        assert collector.reconcile_day(DAY, RECORDED)
    return dict(session=DAY, first_day=DAY, cutoff=RECORDED, warehouse=warehouse,
                board_path=store.path, lock=lock, inventory=(path(run),), records={path(run): encode(run)})


@pytest.fixture
def args(tmp_path, warehouse):
    return arguments(tmp_path, warehouse)


def change(args, sql, params=()):
    with closing(sqlite3.connect(args["board_path"])) as con, con:
        con.execute(sql, params)


def test_real_collector_nonzero_differences_and_single_read(args):
    class Once(dict):
        reads = 0

        def __getitem__(self, key):
            self.reads += 1
            if self.reads > 1:
                raise AssertionError("重复读取原始记录")
            return super().__getitem__(key)

    args["records"] = Once(args["records"])
    db = args["board_path"]
    before = db.read_bytes()
    result = check_reconciliation(**args)
    assert result.status == "consistent"
    assert result.differences == 1
    assert (result.missing_up, result.missing_broken) == (0, 0)
    assert result.reconciled_at == RECORDED
    assert result.attempt.finished_at == START + timedelta(minutes=6)
    assert result.attempt.up.rows == result.attempt.broken.rows == 1
    assert args["records"].reads == 1
    assert db.read_bytes() == before


@pytest.mark.parametrize("first", ["092501", "0", None])
def test_fifteen_seconds_and_unavailable_direct_time(tmp_path, warehouse, first):
    result = check_reconciliation(**arguments(tmp_path, warehouse, first=first))
    assert result.status == "consistent"
    assert result.differences == 0


@pytest.mark.parametrize("value", ["true", "1.0", '"1"', None])
def test_unknown_height_and_exact_serialization(tmp_path, warehouse, value):
    options = arguments(tmp_path, warehouse, height=None)
    assert check_reconciliation(**options).differences == 2
    change(options, "UPDATE mismatches SET direct=? WHERE field='height'", (value,))
    assert check_reconciliation(**options).reason == "stored_differences_changed"


def test_late_retry_same_data_is_not_covered_by_old_reconciliation(args):
    late = record(START.replace(minute=13, second=29))
    late["finished_at"] = "2026-12-16T19:19:15"
    args["cutoff"] = START.replace(minute=30)
    args["records"][path(late)] = encode(late)
    args["inventory"] = tuple(args["records"])
    assert check_reconciliation(**args).reason == "stale_reconciliation"
    late["status"] = "failed"
    args["records"][path(late)] = encode(late)
    assert check_reconciliation(**args).reason == "unsuccessful_attempt"


@pytest.mark.parametrize("stamp", ["19:05:59", "19:06:00", "19:06:00.999999"])
def test_strictly_after_end_second(args, stamp):
    change(args, "UPDATE day_meta SET reconciled_at=?", (f"{DAY}T{stamp}",))
    assert check_reconciliation(**args).reason == "stale_reconciliation"


def test_cutoff_keeps_microseconds(args):
    args["cutoff"] -= timedelta(microseconds=1)
    assert check_reconciliation(**args).reason == "invalid_board_order"


@pytest.mark.parametrize("sql", [
    "DELETE FROM day_meta", "DELETE FROM board", "DELETE FROM prev_heights",
    "DROP TABLE mismatches", "UPDATE day_meta SET heights_error='missing'",
    "UPDATE day_meta SET compact_error='failed'", "UPDATE day_meta SET reconcile_error=''",
    "UPDATE day_meta SET compacted_at=prepared_at", "UPDATE day_meta SET prepared_at=''",
    "UPDATE day_meta SET reconciled_at='2026-12-17T19:08:00'",
    "UPDATE day_meta SET reconciled_at='2026-12-16T19:08:00+08:00'",
    "UPDATE day_meta SET compacted_at=NULL", "UPDATE day_meta SET prev_day=day",
    "UPDATE board SET open_times=-1", "UPDATE board SET ever_sealed=2",
    "UPDATE board SET first_seal=NULL", "UPDATE prev_heights SET height=-1",
    "UPDATE board SET entered_at='2026-12-16T20:00:00'",
    "UPDATE board SET first_seal='2026-12-15T09:25:16' WHERE ever_sealed=1",
    "DELETE FROM mismatches", "UPDATE mismatches SET direct='null'",
    "INSERT INTO mismatches VALUES ('2026-12-16','000002.SZ','height','0','1')",
])
def test_incomplete_or_bad_board_rejected(args, sql):
    change(args, sql)
    assert check_reconciliation(**args).status == "rejected"


@pytest.mark.parametrize("symbol,counts", [(U, (1, 0)), (Z, (0, 1))])
def test_direct_coverage_includes_broken_even_without_seal(args, symbol, counts):
    change(args, "DELETE FROM board WHERE symbol=?", (symbol,))
    result = check_reconciliation(**args)
    assert result.reason == "missing_observations"
    assert (result.missing_up, result.missing_broken) == counts


@pytest.mark.parametrize("rows", [
    LIST[:1], LIST[1:], [], LIST + LIST[:1],
    [LIST[0], (U, "Z", None, 1, "0")],
    [(EXTRA, "U", 1, 0, "92500"), LIST[1]],
    [LIST[0], (EXTRA, "Z", None, 1, "0")],
    [LIST[0], (Z, "Z", 1, 1, "0")],
])
def test_missing_duplicated_or_changed_direct_even_with_same_count(args, rows):
    write(args["warehouse"], rows)
    assert check_reconciliation(**args).status == "rejected"


@pytest.mark.parametrize("bad", [("bad", "Z", None, 1, "0"), (Z, "Z", -1, 1, "0"),
                                 (Z, "Z", None, 1, "256060")])
def test_invalid_direct_rejected_even_with_matching_hash(args, bad):
    rows = [LIST[0], bad]
    write(args["warehouse"], rows)
    run = record(rows=rows)
    args["records"][path(run)] = encode(run)
    assert check_reconciliation(**args).reason == "limit_mismatch_Z"


@pytest.mark.parametrize("table", ["board", "day_meta", "prev_heights", "mismatches"])
def test_duplicate_rows_even_when_identical(args, table):
    with closing(sqlite3.connect(args["board_path"])) as con, con:
        con.execute(f"ALTER TABLE {table} RENAME TO original")
        con.execute(f"CREATE TABLE {table} AS SELECT * FROM original UNION ALL SELECT * FROM original")
    assert check_reconciliation(**args).status == "rejected"


def test_missing_paths_and_symlinks_never_create_or_change_files(args, tmp_path):
    args["board_path"] = args["board_path"].rename(tmp_path / "board?#.sqlite3")
    assert check_reconciliation(**args).status == "consistent"
    for key in ("lock", "board_path"):
        link = tmp_path / (key + ".link")
        link.symlink_to(args[key])
        missing = tmp_path / (key + ".missing")
        for invalid in (None, link, tmp_path, missing):
            assert check_reconciliation(**{**args, key: invalid}).status == "rejected"
        assert not missing.exists()
    args["board_path"].write_bytes(b"not a database")
    assert check_reconciliation(**args).status == "rejected"
    assert args["board_path"].read_bytes() == b"not a database"


def test_no_wait_for_writer_and_no_unlocked_read(args, monkeypatch):
    reads = []

    def forbidden(*unused):
        reads.append(True)
        raise AssertionError("未持锁就读仓")

    monkeypatch.setattr(WarehouseQuery, "limit_list", forbidden)
    with args["lock"].open("rb") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert check_reconciliation(**args).reason == "warehouse_busy"
    assert not reads


def test_database_busy_fails_closed_and_releases_lock(args):
    with closing(sqlite3.connect(args["board_path"])) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        assert check_reconciliation(**args).status == "rejected"
        with args["lock"].open("rb") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    assert check_reconciliation(**args).status == "consistent"


def test_shared_lock_covers_read_and_releases_on_query_failure(args, monkeypatch):
    reads = []

    def fail(*unused):
        with args["lock"].open("rb") as fd, pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reads.append(True)
        raise OSError("private path")

    monkeypatch.setattr(WarehouseQuery, "limit_list", fail)
    result = check_reconciliation(**args)
    assert result.status == "rejected" and "private" not in repr(result)
    assert reads == [True]
    with args["lock"].open("rb") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with closing(sqlite3.connect(args["board_path"], timeout=0)) as writer:
        writer.execute("BEGIN EXCLUSIVE")


def test_snapshot_spans_board_and_differences_during_concurrent_commit(args, monkeypatch):
    original = WarehouseQuery.limit_list
    reads = []
    with closing(sqlite3.connect(args["board_path"], timeout=0)) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert writer.execute("SELECT count(*) FROM mismatches").fetchone() == (1,)

        def mutate_once(*params):
            reads.append(True)
            writer.execute("DELETE FROM mismatches")
            # DELETE 模式下读快照必须阻止并发提交，不能让后半段读取新差异。
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.commit()
            return original(*params)

        with monkeypatch.context() as patch:
            patch.setattr(WarehouseQuery, "limit_list", mutate_once)
            assert check_reconciliation(**args).differences == 1
            assert reads == [True]
        writer.commit()
        assert check_reconciliation(**args).reason == "stored_differences_changed"


def test_cold_wal_not_opened_and_no_sidecars_created(args):
    db = args["board_path"]
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = {p.name: p.read_bytes() for p in db.parent.glob(db.name + "*")}
    assert set(before) == {db.name}
    assert check_reconciliation(**args).status == "rejected"
    assert {p.name: p.read_bytes() for p in db.parent.glob(db.name + "*")} == before


def test_active_wal_rejected_before_sqlite_open_even_if_writer_closes(args, monkeypatch):
    db = args["board_path"]
    original = sqlite3.connect
    opened = []
    with closing(original(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        assert writer.execute("SELECT count(*) FROM mismatches").fetchone() == (1,)
        assert {p.name for p in db.parent.glob(db.name + "*")} == {
            db.name, db.name + "-wal", db.name + "-shm"}

        def close_before_open(*params, **kwargs):
            opened.append(True)
            writer.close()
            return original(*params, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", close_before_open)
        assert check_reconciliation(**args).reason == "invalid_database"
        assert not opened
    assert list(db.parent.glob(db.name + "*")) == [db]


def test_no_query_budget_directory_created(args, tmp_path, monkeypatch):
    root = tmp_path / "temp"
    with query_budget(memory_limit_mb=64, temp_root=root, max_temp_directory_mb=64, threads=1):
        assert check_reconciliation(**args).reason == "query_temp_required"
        assert not root.exists()
    monkeypatch.setenv("QSYS_QUERY_TEMP_ROOT", str(root))
    monkeypatch.setenv("QSYS_QUERY_MEMORY_MB", "64")
    monkeypatch.setenv("QSYS_QUERY_MAX_TEMP_MB", "64")
    monkeypatch.setenv("QSYS_QUERY_THREADS", "1")
    assert check_reconciliation(**args).reason == "query_temp_required"
    assert not root.exists()


def test_budget_enabled_at_connection_creation_never_creates_directory(args, tmp_path, monkeypatch):
    root = tmp_path / "late"
    original = WarehouseQuery.__init__

    def enable_budget(*params, **kwargs):
        monkeypatch.setenv("QSYS_QUERY_TEMP_ROOT", str(root))
        monkeypatch.setenv("QSYS_QUERY_MEMORY_MB", "64")
        monkeypatch.setenv("QSYS_QUERY_MAX_TEMP_MB", "64")
        monkeypatch.setenv("QSYS_QUERY_THREADS", "1")
        original(*params, **kwargs)

    monkeypatch.setattr(WarehouseQuery, "__init__", enable_budget)
    assert check_reconciliation(**args).reason == "query_temp_required"
    assert not root.exists()


def test_query_cannot_spill_to_disk(args, monkeypatch):
    original = WarehouseQuery.limit_list
    settings = []

    def inspect(query, *params):
        settings.append(query._con.execute("select current_setting('temp_directory')").fetchone())
        return original(query, *params)

    monkeypatch.setattr(WarehouseQuery, "limit_list", inspect)
    assert check_reconciliation(**args).status == "consistent"
    assert settings == [("",)]
