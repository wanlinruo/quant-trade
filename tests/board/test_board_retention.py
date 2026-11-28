"""看板分时序列保留最近两周（#757）。"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta

from qsys.data.board.store import SERIES_RETENTION_DAYS, BoardStore

TODAY = date(2026, 11, 30)


def _seed(store: BoardStore, days):
    store.compacted(TODAY)  # 建库
    with sqlite3.connect(store.path) as con:
        for d in days:
            con.execute("INSERT INTO series VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "A.SH", f"{d}T09:31:00", f"{d}T09:30:58",
                         11.0, 11.0, 10.0, 100, 1000.0, 11.0, 5, 0))
            con.execute("INSERT INTO board VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (d.isoformat(), "A.SH", f"{d}T09:31:00", "seal", None, 0,
                         "sealed", None, 1, 1))


def _days(con, table):
    return [r[0] for r in con.execute(f"SELECT DISTINCT day FROM {table} ORDER BY day")]


def test_retention_is_two_weeks():
    assert SERIES_RETENTION_DAYS == 14


def test_prune_drops_only_series_older_than_two_weeks(tmp_path):
    store = BoardStore(tmp_path)
    keep_from = TODAY - timedelta(days=SERIES_RETENTION_DAYS - 1)  # 11-17
    days = [keep_from - timedelta(days=2), keep_from - timedelta(days=1), keep_from, TODAY]
    _seed(store, days)

    removed = store.prune_series(TODAY, datetime(2026, 11, 30, 15, 10))

    assert removed == 2
    with sqlite3.connect(store.path) as con:
        assert _days(con, "series") == [keep_from.isoformat(), TODAY.isoformat()]
        # 其余派生表不动（体量小，供历史回看）
        assert len(_days(con, "board")) == 4
    assert store.series_pruned(days[0]) and store.series_pruned(days[1])
    assert not store.series_pruned(keep_from)


def test_prune_is_idempotent_and_keeps_the_first_record(tmp_path):
    store = BoardStore(tmp_path)
    old = TODAY - timedelta(days=30)
    _seed(store, [old, TODAY])
    assert store.prune_series(TODAY, datetime(2026, 11, 30, 15, 10)) == 1
    assert store.prune_series(TODAY + timedelta(days=1), datetime(2026, 12, 1, 15, 10)) == 0
    with sqlite3.connect(store.path) as con:
        rows = con.execute("SELECT day, pruned_at, rows FROM series_retention").fetchall()
    assert rows == [(old.isoformat(), "2026-11-30T15:10:00", 1)]


def test_pruned_day_series_view_says_why(tmp_path):
    from tests.webapp.board_fixtures import DAY, build, reader

    store = build(tmp_path)
    store.compact(DAY, datetime(2026, 11, 13, 15, 10))
    assert reader(tmp_path).series(DAY, "A.SH").available
    store.prune_series(DAY + timedelta(days=SERIES_RETENTION_DAYS), datetime(2026, 11, 27, 15, 10))

    view = reader(tmp_path).series(DAY, "A.SH")
    assert not view.available
    assert "保留" in view.message and "#757" in view.message


def test_series_view_on_a_db_without_the_retention_table(tmp_path):
    from tests.webapp.board_fixtures import DAY, build, reader

    store = build(tmp_path)
    store.compact(DAY, datetime(2026, 11, 13, 15, 10))
    with sqlite3.connect(store.path) as con:
        con.execute("DROP TABLE IF EXISTS series_retention")
        con.execute("DELETE FROM series")
    view = reader(tmp_path).series(DAY, "A.SH")
    assert not view.available and "未入选" in view.message
