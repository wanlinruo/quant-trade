"""#675：观察器按快照采样留存指数分时。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from qsys.live.messages import MarketIndexQuote, MarketOverviewSnapshot
from qsys.live.transport import MemoryTransport
from qsys.ops.health import HealthStore, HealthStoreReader
from qsys.ops.market_index_watch import MarketIndexWatch

DAY = date(2026, 11, 23)
KEY = "state:market_overview"


def snapshot(at: datetime, price: float = 3300.0, session: date = DAY) -> str:
    return MarketOverviewSnapshot(
        session=session, published_at=at,
        indices=[MarketIndexQuote(symbol="000001.SH", name="上证指数", price=price, change_pct=0.01, amount=1e9),
                 MarketIndexQuote(symbol="399001.SZ", name="深证成指", price=10500.0, change_pct=-0.002, amount=2e9)],
        valid_stock_count=1, advance_count=1, decline_count=0, flat_count=0, limit_up_count=0,
        limit_down_count=0, touched_limit_up_count=0, broken_board_count=0, broken_board_rate=0.0,
        market_advance_ratio=1.0, market_median_return_1d=0.01, market_total_money=1.0,
    ).model_dump_json()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_samples_once_per_interval_and_dedupes_snapshot_time(tmp_path):
    store = HealthStore(tmp_path / "h.sqlite3")
    t, clock = MemoryTransport(), Clock()
    watch = MarketIndexWatch(store, key=KEY, monotonic=clock)
    now = datetime(2026, 11, 23, 9, 31)
    t.set_key(KEY, snapshot(datetime(2026, 11, 23, 9, 30, 45)))
    assert watch.run(t, now, {DAY}) == 2                      # 两只指数
    clock.t = 30
    t.set_key(KEY, snapshot(datetime(2026, 11, 23, 9, 31, 0), price=3301))
    assert watch.run(t, now + timedelta(seconds=30), {DAY}) == 0   # 未到 60 秒，不读
    clock.t = 61
    t.set_key(KEY, snapshot(datetime(2026, 11, 23, 9, 30, 45)))
    assert watch.run(t, now + timedelta(seconds=61), {DAY}) == 0   # 快照时刻没变，不重复写
    clock.t = 122
    t.set_key(KEY, snapshot(datetime(2026, 11, 23, 9, 32, 45), price=3302))
    assert watch.run(t, now + timedelta(seconds=122), {DAY}) == 2
    rows = HealthStoreReader((tmp_path / "h.sqlite3",)).index_samples(
        datetime(2026, 11, 23), datetime(2026, 11, 24), "000001.SH")
    assert [r["price"] for r in rows] == [3300.0, 3302.0]
    assert rows[0]["snapshot_at_utc"] == "2026-11-23T01:30:45+00:00"   # 无时区按上海时间解释


def test_outside_window_non_session_stale_session_and_bad_payload_write_nothing(tmp_path):
    store = HealthStore(tmp_path / "h.sqlite3")
    t = MemoryTransport()
    t.set_key(KEY, snapshot(datetime(2026, 11, 23, 9, 0)))
    assert MarketIndexWatch(store, key=KEY).run(t, datetime(2026, 11, 23, 9, 10), {DAY}) == 0   # 早于 09:15
    assert MarketIndexWatch(store, key=KEY).run(t, datetime(2026, 11, 23, 10, 0), set()) == 0   # 非交易日
    assert MarketIndexWatch(store, key=KEY).run(t, datetime(2026, 11, 23, 10, 0), None) == 0    # 日历未知
    t.set_key(KEY, snapshot(datetime(2026, 11, 20, 15, 0), session=date(2026, 11, 20)))
    assert MarketIndexWatch(store, key=KEY).run(t, datetime(2026, 11, 23, 9, 20), {DAY}) == 0   # 上一会话的快照
    t.set_key(KEY, "{not json")
    assert MarketIndexWatch(store, key=KEY).run(t, datetime(2026, 11, 23, 10, 0), {DAY}) == 0
    assert MarketIndexWatch(store, key=KEY).run(None, datetime(2026, 11, 23, 10, 0), {DAY}) == 0
    assert HealthStoreReader((tmp_path / "h.sqlite3",)).index_samples(datetime(2026, 11, 1), datetime(2026, 12, 1)) == []


def test_old_store_without_table_reads_empty(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    sqlite3.connect(path).close()
    assert HealthStoreReader((path,)).index_samples(datetime(2026, 11, 1), datetime(2026, 12, 1)) == []
