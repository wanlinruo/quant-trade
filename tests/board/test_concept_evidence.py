import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime

import polars as pl
import pytest

from qsys.data.board.concept_evidence import Unavailable, read_concept_evidence
from qsys.data.board.concepts import build_snapshot
from qsys.data.board.store import BOARD_SCHEMA, BoardStore

DAY = date(2026, 12, 17)
INDEX = pl.DataFrame({
    "ts_code": ["885517.TI", "885338.TI"], "name": ["机器人", "融资融券"],
    "type": ["N", "N"], "count": [99, 101], "exchange": ["A", "A"],
    "list_date": ["20150101", "20100331"],
})


def snapshot(stamp="2026-12-17T08:30", index=INDEX, symbols=("600000.SH", "920001.BJ")):
    members = {
        "885517.TI": pl.DataFrame({"con_code": list(symbols)}),
        "885338.TI": pl.DataFrame({"con_code": []}),
    }
    return build_snapshot(DAY, index, members, datetime.fromisoformat(stamp))


def save(store, snap, day=DAY):
    store.save_preparation(
        day, prev_day=None, limits={"600000.SH": (11, 9)}, prev_heights=None,
        heights_error=None, st_symbols=None, concepts=snap,
        concept_names={"885517.TI": "机器人", "885338.TI": "融资融券"},
        concept_error=None, prepared_at=datetime(2026, 12, 17, 9))


def test_complete_snapshot_including_excluded_empty_set(tmp_path):
    store = BoardStore(tmp_path)
    snap = snapshot()
    save(store, snap)
    assert read_concept_evidence(store.path, DAY) == snap
    assert store.load_board_day(DAY).concepts.members == snap.members


@pytest.mark.parametrize("stamp,valid", [
    ("2026-12-17T09:14:59.999999", True), ("2026-12-17T09:15", False),
    ("2026-12-17T01:14:59+00:00", True), ("2026-12-17T01:15:00+00:00", False),
    ("2026-12-16T08:30", False), ("2026-12-17T16:00+00:00", False),
])
def test_shanghai_cutoff(tmp_path, stamp, valid):
    store = BoardStore(tmp_path)
    snap = snapshot(stamp)
    save(store, snap)
    result = read_concept_evidence(store.path, DAY)
    assert result == (snap if valid else Unavailable("未在当日 09:15 前取得概念快照"))


@pytest.mark.parametrize("sql,reason", [
    ("UPDATE concept_members SET symbol='000001.SZ' WHERE symbol='600000.SH'", "指纹"),
    ("UPDATE concepts SET member_rows=3", "实际成员数"),
    ("UPDATE concepts SET index_count=1", "标称数"),
    ("UPDATE concepts SET name='其他'", "名称"),
    ("DELETE FROM concepts WHERE code='885338.TI'", "集合"),
    ("INSERT INTO concept_members VALUES ('2026-12-17','885000.TI','600001.SH')", "归属"),
    ("UPDATE day_meta SET concept_fetched_at='2026-12-17T08:31:00'", "绑定"),
    ("UPDATE day_meta SET concept_error='failed'", "采集失败"),
    ("UPDATE concept_evidence SET version=2", "版本"),
    ("UPDATE concept_evidence SET index_rows='{'", "格式"),
    ("DELETE FROM concept_evidence", "缺失"),
])
def test_reject_changed_data(tmp_path, sql, reason):
    store = BoardStore(tmp_path)
    save(store, snapshot())
    with closing(sqlite3.connect(store.path)) as con, con:
        con.execute(sql)
    result = read_concept_evidence(store.path, DAY)
    assert isinstance(result, Unavailable) and reason in result.reason


@pytest.mark.parametrize("snap", [
    snapshot(index=INDEX.head(0)), snapshot(index=INDEX.tail(1)),
    snapshot(index=pl.concat([INDEX, INDEX])), snapshot(symbols=()),
    snapshot(symbols=("bad",)), replace(snapshot(), index_rows=None),
])
def test_invalid_or_legacy_inputs(tmp_path, snap):
    store = BoardStore(tmp_path)
    save(store, snap)
    assert isinstance(read_concept_evidence(store.path, DAY), Unavailable)


def test_missing_and_old_database_never_written(tmp_path):
    path = tmp_path / "old?#.sqlite3"
    assert isinstance(read_concept_evidence(path, DAY), Unavailable)
    assert not path.exists()
    with closing(sqlite3.connect(path)) as con:
        con.execute("CREATE TABLE day_meta(day TEXT PRIMARY KEY)")
    before = path.read_bytes()
    assert read_concept_evidence(path, DAY) == Unavailable("缺少概念证据表")
    assert path.read_bytes() == before


def test_mismatched_day_and_failed_evidence_insert(tmp_path):
    store = BoardStore(tmp_path)
    with pytest.raises(ValueError, match="日期"):
        save(store, replace(snapshot(), day=date(2026, 12, 16)))
    assert not store.path.exists()
    with closing(sqlite3.connect(store.path)) as con:
        con.executescript(BOARD_SCHEMA)
        con.execute("CREATE TRIGGER fail BEFORE INSERT ON concept_evidence "
                    "BEGIN SELECT RAISE(ABORT, 'evidence failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="evidence failure"):
        save(store, snapshot())
    with closing(sqlite3.connect(store.path)) as con:
        for table in ("day_meta", "limits", "concepts", "concept_members", "concept_evidence"):
            assert con.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


def test_upgrade_keeps_old_day_without_backfilling_evidence(tmp_path):
    store = BoardStore(tmp_path)
    previous = date(2026, 12, 16)
    old = replace(snapshot("2026-12-16T08:30"), day=previous, index_rows=None)
    save(store, old, previous)
    with closing(sqlite3.connect(store.path)) as con:
        con.execute("DROP TABLE concept_evidence")
    current = snapshot()
    save(store, current)
    assert store.load_board_day(previous).concepts == old
    assert isinstance(read_concept_evidence(store.path, previous), Unavailable)
    assert store.load_board_day(DAY).concepts == current
    verified = read_concept_evidence(store.path, DAY)
    assert verified == current
    assert verified.index_rows == current.index_rows and verified.index_rows
