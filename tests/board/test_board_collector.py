import fcntl
import sqlite3
import time as time_mod
from datetime import date, datetime

import polars as pl
import pyarrow as pa
import pytest

from qsys.data import schema
from qsys.data.board.collector_cli import (
    PREPARE_RETRY_S,
    SESSIONS_RETRY_S,
    Collector,
    _parse_sessions,
    _trading_calendar_version,
    shared_lock,
)
from qsys.data.board.store import BoardStore
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.live.messages import MarketQuote, QuoteSnapshot

DAY, PREV = date(2026, 11, 13), date(2026, 11, 12)


class FakeQuery:
    def __init__(self, *, limits=True, limit_list_prev=True, calendar_days=None):
        self.limits = limits
        self.limit_list_prev = limit_list_prev
        self.direct_today = pl.DataFrame()
        self.calendar_days = [date(2026, 11, 11), PREV, DAY] if calendar_days is None else list(calendar_days)
        self.calendar_calls = 0
        self.price_limits_calls = 0
        self.calendar_error = None
        self.price_limits_error = None
        self.calendar_cost_s = 0.0
        self.price_limits_cost_s = 0.0
        self.mono = None
        self.on_calendar_read = None
        self.on_price_limits_read = None

    def trading_calendar(self, start, end, open_only=True):
        self.calendar_calls += 1
        if self.mono is not None and self.calendar_cost_s:
            self.mono.now += self.calendar_cost_s
        if self.calendar_error is not None:
            raise self.calendar_error
        res = pl.DataFrame({"dt": [d for d in self.calendar_days if start <= d <= end]},
                           schema={"dt": pl.Date})
        if self.on_calendar_read is not None:
            self.on_calendar_read()
        return res

    def price_limits(self, symbols, start, end):
        self.price_limits_calls += 1
        if self.mono is not None and self.price_limits_cost_s:
            self.mono.now += self.price_limits_cost_s
        if self.price_limits_error is not None:
            raise self.price_limits_error
        if self.on_price_limits_read is not None:
            self.on_price_limits_read()
        if not self.limits:
            return pl.DataFrame()
        return pl.DataFrame({"symbol": ["A.SH", "B.SZ"], "dt": [start, start],
                             "limit_up": [11.0, 22.0], "limit_down": [9.0, 18.0]})

    def daily_flags(self, start, end):
        return pl.DataFrame({
            "dt": [date(2026, 11, 11), PREV, date(2026, 11, 11), PREV],
            "symbol": ["A.SH", "A.SH", "B.SZ", "B.SZ"],
            "is_st": [False, False, False, False],
            "is_limit_up": [False, True, False, False]})

    def limit_list(self, symbols, start, end):
        if start == end == DAY:
            return self.direct_today
        if not self.limit_list_prev:
            return pl.DataFrame({"dt": [], "symbol": [], "limit_type": [], "limit_times": []},
                                schema={"dt": pl.Date, "symbol": pl.String,
                                        "limit_type": pl.String, "limit_times": pl.Int64})
        return pl.DataFrame({"dt": [PREV], "symbol": ["A.SH"], "limit_type": ["U"],
                             "limit_times": [1]})


class FakeProvider:
    def __init__(self, fail_concepts=False):
        self.fail = fail_concepts

    def ths_index(self):
        if self.fail:
            raise RuntimeError("积分不足")
        return pl.DataFrame({"ts_code": ["885001.TI", "885338.TI"], "name": ["机器人", "融资融券"],
                             "count": [2, 2], "type": ["N", "N"]})

    def ths_member(self, code):
        return pl.DataFrame({"con_code": ["A.SH", "B.SZ"]})

    def stock_st(self, day):
        return pl.DataFrame()


class FakeTransport:
    value = None

    def get_key(self, key):
        assert key == "state:quote_realtime_latest"
        return self.value


def snapshot(hhmmss, quotes):
    h, m, s = (int(x) for x in hhmmss.split(":"))
    return QuoteSnapshot(request_id="latest", published_at=datetime(2026, 11, 13, h, m, s),
                         quotes=quotes).model_dump_json()


def quote(symbol, hhmmss, price, prev, *, bidv=0, askv=0, high=None):
    h, m, s = (int(x) for x in hhmmss.split(":"))
    return MarketQuote(symbol=symbol, at=datetime(2026, 11, 13, h, m, s), price=price,
                       open=prev, high=high or price, low=prev, prev_close=prev, bid1=price,
                       bid1_volume=bidv, ask1_volume=askv)


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 13, 9, 0)

    def __call__(self):
        return self.now

    def at(self, hhmmss):
        h, m, s = (int(x) for x in hhmmss.split(":"))
        self.now = datetime(2026, 11, 13, h, m, s)


def make(tmp_path, query=None, provider=None):
    clock, transport = Clock(), FakeTransport()
    c = Collector(BoardStore(tmp_path), query or FakeQuery(), provider or FakeProvider(),
                  transport, "state:quote_realtime_latest", clock=clock, pause=lambda s: None)
    return c, clock, transport


def run_day(c, clock, transport):
    c.step()  # 09:00 准备
    clock.at("09:31:00")
    transport.value = snapshot("09:31:00", {
        "A.SH": quote("A.SH", "09:30:58", 11.0, 10.0, bidv=800),
        "B.SZ": quote("B.SZ", "09:30:58", 21.0, 20.0)})
    c.step()
    clock.at("09:31:05")
    c.step()  # 同一 published_at 不重复处理
    clock.at("09:31:15")
    transport.value = snapshot("09:31:15", {
        "A.SH": quote("A.SH", "09:31:13", 10.9, 10.0, high=11.0),
        "B.SZ": quote("B.SZ", "09:31:13", 22.0, 20.0, bidv=5)})
    c.step()


def test_full_day_prepare_collect_compact_reconcile(tmp_path):
    c, clock, transport = make(tmp_path)
    run_day(c, clock, transport)
    con = sqlite3.connect(tmp_path / "board.sqlite3")
    assert con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 2
    kinds = [r[0] for r in con.execute("SELECT kind FROM events ORDER BY seq")]
    assert kinds == ["enter", "seal", "open", "enter", "seal"]
    assert con.execute("SELECT concept FROM board WHERE symbol='A.SH'").fetchone()[0] == "885001.TI"
    # 融资融券在排除名单里，不进入归列候选
    assert con.execute("SELECT DISTINCT concept FROM board").fetchall() == [("885001.TI",)]

    clock.at("15:10:00")
    c.step()
    assert not c.store.raw_path(DAY).exists()
    assert con.execute("SELECT COUNT(*) FROM series").fetchone()[0] == 4
    assert con.execute("SELECT compact_error FROM day_meta").fetchone()[0] is None
    # 收盘压缩后同时执行分时保留清理（#757）；当日在保留期内
    assert not c.store.series_pruned(DAY)
    assert con.execute("SELECT COUNT(*) FROM series_retention").fetchone()[0] == 0

    c.query.direct_today = pl.DataFrame({
        "symbol": ["A.SH", "B.SZ"], "limit_type": ["U", "U"], "limit_times": [2, 1],
        "first_time": ["093058", "093113"], "open_times": [2, 0]})
    clock.at("17:30:00")
    c.step()
    mism = con.execute("SELECT symbol, field, observed, direct FROM mismatches").fetchall()
    assert mism == [("A.SH", "open_times", "1", "2")]
    assert c.store.reconciled(DAY)


def test_restart_replays_raw_and_recovers_unsaved_step(tmp_path):
    c, clock, transport = make(tmp_path)
    run_day(c, clock, transport)
    # 模拟上次在"全量已写、派生未存"之间退出：删掉最后一份派生结果
    con = sqlite3.connect(tmp_path / "board.sqlite3")
    with con:
        con.execute("DELETE FROM snapshots WHERE published_at='2026-11-13T09:31:15'")
        con.execute("DELETE FROM events WHERE published_at='2026-11-13T09:31:15'")
    c2, clock2, transport2 = make(tmp_path, query=c.query)
    clock2.at("09:31:20")
    transport2.value = transport.value
    c2.step()
    assert c2.board.tracked["A.SH"].open_times == 1
    assert con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 2
    clock2.at("15:10:00")
    c2.step()
    assert con.execute("SELECT compact_error FROM day_meta").fetchone()[0] is None


def test_compaction_keeps_raw_when_replay_disagrees(tmp_path):
    c, clock, transport = make(tmp_path)
    run_day(c, clock, transport)
    con = sqlite3.connect(tmp_path / "board.sqlite3")
    with con:
        con.execute("UPDATE snapshots SET sealed = sealed + 1")
    clock.at("15:10:00")
    c.step()
    assert c.store.raw_path(DAY).exists()
    assert "不一致" in con.execute("SELECT compact_error FROM day_meta").fetchone()[0]


def test_waits_for_direct_limits_before_preparing(tmp_path):
    query = FakeQuery(limits=False)
    c, clock, _ = make(tmp_path, query=query)
    mono = Monotonic()
    c.monotonic = mono
    c.step()
    assert not c.store.prepared(DAY) and c.status["phase"] == "preparing"
    assert query.price_limits_calls == 1

    # 退避窗口内（第 29 秒）不重复查库，即使数据已落盘也等到退避到期后的首轮查询
    query.limits = True
    mono.now = PREPARE_RETRY_S - 1.0
    c.step()
    assert not c.store.prepared(DAY) and query.price_limits_calls == 1

    # 第 30 秒退避到期，首轮查询发现数据并在同轮完成准备
    mono.now = PREPARE_RETRY_S
    c.step()
    assert c.store.prepared(DAY) and query.price_limits_calls == 2


def test_concept_failure_and_missing_prev_list_are_recorded_not_filled(tmp_path):
    c, clock, transport = make(tmp_path, query=FakeQuery(limit_list_prev=False),
                               provider=FakeProvider(fail_concepts=True))
    run_day(c, clock, transport)
    con = sqlite3.connect(tmp_path / "board.sqlite3")
    meta = con.execute("SELECT concept_error, heights_error FROM day_meta").fetchone()
    assert "积分不足" in meta[0] and "limit_list_d 未入库" in meta[1]
    assert con.execute("SELECT DISTINCT concept FROM board").fetchall() == [(None,)]
    row = con.execute("SELECT max_height, p12_from FROM snapshots ORDER BY published_at"
                      ).fetchone()
    assert row == (None, None)


def test_closed_day_does_nothing(tmp_path):
    c, clock, _ = make(tmp_path)
    clock.now = datetime(2026, 11, 14, 10, 0)
    c.step()
    assert c.status["phase"] == "closed" and not (tmp_path / "board.sqlite3").exists()


@pytest.mark.parametrize("hhmmss", ["08:00:00"])
def test_before_concept_window_does_nothing(tmp_path, hhmmss):
    c, clock, _ = make(tmp_path)
    clock.at(hhmmss)
    c.step()
    assert not (tmp_path / "board.sqlite3").exists()


class CountingTransport(FakeTransport):
    def __init__(self):
        self.calls = 0
        self.error = None
        self.mono = None

    def get_key(self, key):
        self.calls += 1
        self.mono.now += self.mono.cost  # 传输耗时
        if self.error is not None:
            raise self.error
        return super().get_key(key)


class Monotonic:
    def __init__(self):
        self.now, self.cost = 0.0, 0.0

    def __call__(self):
        return self.now


def make_counting(tmp_path):
    c, clock, _ = make(tmp_path)
    c.transport, c.monotonic = CountingTransport(), Monotonic()
    c.transport.mono = c.monotonic
    c.step()  # 09:00 准备
    return c, clock, c.transport


def steps(c, clock, *times):
    for hhmmss in times:
        clock.at(hhmmss)
        try:
            c.step()
        except TimeoutError:
            pass


def test_quote_fetch_follows_publish_interval_not_loop_interval(tmp_path):
    # #666：快照约 1.8 MB、网关每 15 秒发布一次；按循环间隔 5 秒拉取会占满共享隧道。
    c, clock, transport = make_counting(tmp_path)
    transport.value = snapshot("09:31:00", {"A.SH": quote("A.SH", "09:30:58", 11.0, 10.0)})
    steps(c, clock, "09:31:00", "09:31:05", "09:31:10")
    assert transport.calls == 1
    steps(c, clock, "09:31:15")
    assert transport.calls == 2
    assert c.status["fetch_backoff_s"] is None


def test_failed_quote_fetch_backs_off_and_doubles(tmp_path):
    c, clock, transport = make_counting(tmp_path)
    transport.error = TimeoutError("timed out")
    steps(c, clock, "09:31:00", "09:31:15", "09:31:25")
    assert transport.calls == 1  # 失败后 30 秒内不再占用隧道
    steps(c, clock, "09:31:30")
    assert transport.calls == 2
    steps(c, clock, "09:32:00", "09:32:25")
    assert transport.calls == 2  # 连续失败退避加倍到 60 秒
    steps(c, clock, "09:32:30")
    assert transport.calls == 3
    steps(c, clock, "09:34:25")
    assert transport.calls == 3  # 上限 120 秒
    steps(c, clock, "09:34:30")
    assert transport.calls == 4


def test_slow_quote_fetch_backs_off_then_recovers(tmp_path):
    c, clock, transport = make_counting(tmp_path)
    transport.value = snapshot("09:31:00", {"A.SH": quote("A.SH", "09:30:58", 11.0, 10.0)})
    c.monotonic.cost = 4.0  # 单次传输 4 秒：隧道已拥塞，让出带宽
    steps(c, clock, "09:31:00")
    assert c.status["fetch_seconds"] == 4.0 and c.status["fetch_backoff_s"] == 30.0
    assert c.status["last_published"] == "2026-11-13T09:31:00"  # 慢但成功的数据照常入库
    steps(c, clock, "09:31:15")
    assert transport.calls == 1
    c.monotonic.cost = 0.5
    transport.value = snapshot("09:31:30", {"A.SH": quote("A.SH", "09:31:28", 11.0, 10.0)})
    steps(c, clock, "09:31:30", "09:31:40")
    assert transport.calls == 2 and c.status["fetch_backoff_s"] is None
    steps(c, clock, "09:31:45")
    assert transport.calls == 3  # 恢复为发布间隔


def _write_calendar(wh: Warehouse, days: list[tuple[date, bool]]) -> None:
    table = pa.table(
        {
            "market": ["SSE"] * len(days),
            "dt": [d for d, _ in days],
            "is_open": [is_open for _, is_open in days],
            "pretrade_date": [None] * len(days),
        },
        schema=schema.TRADING_CALENDAR,
    )
    wh.write("trading_calendar", table, year=days[0][0].year)


def _write_limits(wh: Warehouse, day: date) -> None:
    table = pa.table(
        {
            "symbol": ["A.SH", "B.SZ"],
            "dt": [day, day],
            "pre_close": [10.0, 20.0],
            "limit_up": [11.0, 22.0],
            "limit_down": [9.0, 18.0],
        },
        schema=schema.PRICE_LIMITS_DAILY,
    )
    wh.write("price_limits_daily", table, year=day.year)


def test_sessions_cached_for_trading_day_and_invalidated_on_next_day(tmp_path):
    next_day = date(2026, 11, 16)
    query = FakeQuery(calendar_days=[date(2026, 11, 11), PREV, DAY, next_day])
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = Monotonic()
    c.calendar_version = lambda _day: ("v1",)

    c.step()  # 09:00 首次查询并准备
    assert query.calendar_calls == 1
    clock.at("09:24:00")
    c.step()
    clock.at("09:31:00")
    c.step()
    assert query.calendar_calls == 1  # 同日版本稳定时全部命中免锁缓存

    # 直接调用 sessions(day) 返回拷贝，外部修改不影响缓存
    got = c.sessions(DAY)
    got.clear()
    assert c.sessions(DAY)[-1] == DAY
    assert query.calendar_calls == 1

    # 跨日早于 08:30 返回时也清理旧日缓存；08:30 后重新查询一次
    clock.now = datetime(2026, 11, 16, 8, 0, 0)
    c.step()
    assert c._cached_sessions_day is None
    clock.now = datetime(2026, 11, 16, 8, 30, 0)
    c.step()
    assert query.calendar_calls == 2
    assert c.sessions(next_day)[-1] == next_day
    assert query.calendar_calls == 2


def test_calendar_revocation_invalidates_positive_cache_and_stops_collection(tmp_path):
    # H1：真实受管仓库覆盖写撤销当日开市事实时，下一轮立即感知版本变化并转入 closed
    wh = Warehouse(tmp_path / "wh")
    _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, True)])
    _write_limits(wh, DAY)
    board_dir = tmp_path / "board"
    board_dir.mkdir()
    query = WarehouseQuery(wh)
    clock, mono = Clock(), Monotonic()
    transport = CountingTransport()
    transport.mono = mono
    c = Collector(
        BoardStore(board_dir), query, FakeProvider(),
        transport, "state:quote_realtime_latest",
        clock=clock, pause=lambda s: None, monotonic=mono,
    )

    c.step()  # 09:00 准备完成并建立绑定文件版本的正缓存
    assert c.store.prepared(DAY)
    clock.at("09:31:00")
    transport.value = snapshot("09:31:00", {"A.SH": quote("A.SH", "09:30:58", 11.0, 10.0)})
    c.step()
    assert transport.calls == 1 and c.store.last_published(DAY) == datetime(2026, 11, 13, 9, 31, 0)

    # 覆盖写 trading_calendar 将 DAY 修订为休市（原子替换换 inode）
    _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, False)])
    clock.at("09:31:30")
    transport.value = snapshot("09:31:30", {"A.SH": quote("A.SH", "09:31:28", 11.0, 10.0)})
    c.step()
    assert c.status["phase"] == "closed"
    assert transport.calls == 1  # 未再触发行情采集
    assert c.store.last_published(DAY) == datetime(2026, 11, 13, 9, 31, 0)


def test_unverifiable_calendar_version_is_fail_closed(tmp_path):
    # H1/High：版本不可验证（返回 None）时禁止启用免锁正缓存，每轮及取数前都重查
    query = FakeQuery()
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = Monotonic()
    c.calendar_version = lambda _day: None

    c.step()
    assert query.calendar_calls == 2  # sessions() + prepare() 锁内重验
    clock.at("09:24:00")
    c.step()
    assert query.calendar_calls == 4  # step 开头 sessions() + 取数前 _calendar_still_open()


def test_unverifiable_or_downgraded_calendar_blocks_collect_on_revocation(tmp_path):
    # High：无正缓存（指纹为 None）或同轮从 v1 降级为 None 后撤销开市，取数前与写入前均拦住落盘
    query = FakeQuery(calendar_days=[date(2026, 11, 11), PREV, DAY])
    d1 = tmp_path / "none_revoke"
    d1.mkdir()
    c, clock, transport = make(d1, query=query)
    c.monotonic = Monotonic()
    c.calendar_version = lambda _day: None
    c.step()  # 09:00 准备完成（无正缓存）
    assert c.store.prepared(DAY) and c._cached_sessions_version is None

    # 1) 指纹持续 None 时，在取数中撤销开市 -> 写入前重查发现休市，不写 raw、不写派生
    orig_get_key = transport.get_key

    def _revoke_during_fetch(key):
        val = orig_get_key(key)
        query.calendar_days = [date(2026, 11, 11), PREV]
        return val

    transport.get_key = _revoke_during_fetch
    clock.at("09:31:00")
    transport.value = snapshot("09:31:00", {"A.SH": quote("A.SH", "09:30:58", 11.0, 10.0)})
    c.step()
    assert c.status["phase"] == "closed"
    assert not c.store.raw_path(DAY).exists()
    assert c.store.last_published(DAY) is None

    # 2) 同轮从 v1 正缓存降级到 None 并重查仍开市，随后在取数中撤销开市 -> 写入前再次重查并拦住落盘
    query2 = FakeQuery(calendar_days=[date(2026, 11, 11), PREV, DAY])
    ver2: list[object | None] = [("v1",)]
    d2 = tmp_path / "downgrade_revoke"
    d2.mkdir()
    c2, clock2, transport2 = make(d2, query=query2)
    c2.monotonic = Monotonic()
    c2.calendar_version = lambda _day: ver2[0]
    c2.step()  # 建立 v1 正缓存并准备完成
    assert c2.store.prepared(DAY) and c2._cached_sessions_version == ("v1",)

    orig_prepared = c2.store.prepared

    def _downgrade_before_fetch(d):
        res = orig_prepared(d)
        if clock2.now.time() >= datetime(2026, 11, 13, 9, 30).time():
            ver2[0] = None  # 降级为不可验证，但仍开市
        return res

    orig_get_key2 = transport2.get_key

    def _revoke_in_fetch2(key):
        val = orig_get_key2(key)
        query2.calendar_days = [date(2026, 11, 11), PREV]
        return val

    c2.store.prepared = _downgrade_before_fetch
    transport2.get_key = _revoke_in_fetch2
    clock2.at("09:31:00")
    transport2.value = snapshot("09:31:00", {"A.SH": quote("A.SH", "09:30:58", 11.0, 10.0)})
    c2.step()
    assert c2.status["phase"] == "closed"
    assert not c2.store.raw_path(DAY).exists()
    assert c2.store.last_published(DAY) is None


def test_prepare_revalidates_calendar_and_persists_updated_prev_day(tmp_path):
    # M1/M4：先建立 v1 正缓存；在 price_limits() 读取期间切到 v2 并补齐 PREV，
    # 此时 step() 传给 prepare() 的仍是旧 sessions，只有锁内重验能读到新 prev_day 并落库
    query = FakeQuery(limits=True, calendar_days=[date(2026, 11, 11), DAY])
    version = ["v1"]
    mono = Monotonic()
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: (version[0],)

    def _update_calendar_during_prepare():
        query.calendar_days = [date(2026, 11, 11), PREV, DAY]
        version[0] = "v2"

    query.on_price_limits_read = _update_calendar_during_prepare

    c.step()
    assert c.store.prepared(DAY)
    assert query.calendar_calls == 2  # sessions() v1 + prepare() 锁内重验 v2
    con = sqlite3.connect(tmp_path / "board.sqlite3")
    prev_day = con.execute("SELECT prev_day FROM day_meta WHERE day=?", (DAY.isoformat(),)).fetchone()[0]
    assert prev_day == PREV.isoformat()


def test_prepare_aborts_when_calendar_revoked_in_lock(tmp_path):
    # M4：sessions() 建立 v1 正缓存后，在 price_limits() 期间撤销 DAY 开市事实 -> 不落盘、不采集
    query = FakeQuery(limits=True, calendar_days=[date(2026, 11, 11), PREV, DAY])
    version = ["v1"]
    mono = Monotonic()
    c, clock, transport = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: (version[0],)
    transport.value = snapshot("09:20:00", {"A.SH": quote("A.SH", "09:20:00", 11.0, 10.0)})
    clock.at("09:20:00")

    def _revoke_during_prepare():
        query.calendar_days = [date(2026, 11, 11), PREV]
        version[0] = "v2"

    query.on_price_limits_read = _revoke_during_prepare
    c.step()
    assert not c.store.prepared(DAY)
    assert c.status["phase"] == "closed"
    assert c._prepare_retry_after is None
    assert not (tmp_path / "board.sqlite3").exists()

    # M3-1：即使 price_limits 返回空表，锁内撤销开市仍优先转入 closed 且不误设准备退避
    query_empty = FakeQuery(limits=False, calendar_days=[date(2026, 11, 11), PREV, DAY])
    ver_empty = ["v1"]
    c_empty, clock_empty, _ = make(tmp_path / "empty_revoke", query=query_empty)
    c_empty.monotonic = Monotonic()
    c_empty.calendar_version = lambda _day: (ver_empty[0],)

    def _revoke_on_empty_limits():
        query_empty.calendar_days = [date(2026, 11, 11), PREV]
        ver_empty[0] = "v2"

    query_empty.on_price_limits_read = _revoke_on_empty_limits
    c_empty.step()
    assert c_empty.status["phase"] == "closed"
    assert c_empty._prepare_retry_after is None

    # Low：已有准备退避到期重查时撤销开市，残留的 _prepare_retry_after 也会被清理
    query_exp = FakeQuery(limits=False, calendar_days=[date(2026, 11, 11), PREV, DAY])
    ver_exp = ["v1"]
    mono_exp = Monotonic()
    c_exp, _, _ = make(tmp_path / "exp_revoke", query=query_exp)
    c_exp.monotonic = mono_exp
    c_exp.calendar_version = lambda _day: (ver_exp[0],)
    c_exp.step()
    assert c_exp._prepare_retry_after is not None

    def _revoke_on_retry():
        query_exp.calendar_days = [date(2026, 11, 11), PREV]
        ver_exp[0] = "v2"

    query_exp.on_price_limits_read = _revoke_on_retry
    mono_exp.now = PREPARE_RETRY_S
    c_exp.step()
    assert c_exp.status["phase"] == "closed"
    assert c_exp._prepare_retry_after is None


def test_duplicate_or_null_calendar_days_raise_and_are_not_cached(tmp_path):
    # M1/M4：重复交易日与空值交易日均显式报错且绝不入缓存
    query = FakeQuery(calendar_days=[PREV, DAY, DAY])
    c, _, _ = make(tmp_path, query=query)
    c.monotonic = Monotonic()
    c.calendar_version = lambda _day: ("v1",)

    with pytest.raises(ValueError, match="重复或空"):
        c.step()
    assert c._cached_sessions_day is None
    assert c._cached_sessions is None

    with pytest.raises(ValueError, match="重复或空"):
        _parse_sessions(pl.DataFrame({"dt": [PREV, None, DAY]}, schema={"dt": pl.Date}))


def test_sessions_discards_stale_read_when_version_changes_mid_read(tmp_path):
    # H-1：查询返回后、读后指纹变化（v1->v2 撤销开市）时，绝不能把旧结果绑定到 v2
    query = FakeQuery(calendar_days=[date(2026, 11, 11), PREV, DAY])
    version = ["v1"]
    c, clock, transport = make(tmp_path, query=query)
    c.monotonic = Monotonic()
    c.calendar_version = lambda _day: (version[0],)

    def _mutate_mid_first_read():
        if version[0] == "v1":
            query.calendar_days = [date(2026, 11, 11), PREV]
            version[0] = "v2"

    query.on_calendar_read = _mutate_mid_first_read
    clock.at("09:20:00")
    transport.value = snapshot("09:20:00", {"A.SH": quote("A.SH", "09:20:00", 11.0, 10.0)})
    c.step()
    assert c.status["phase"] == "closed"
    assert query.calendar_calls == 2  # 首次读脏被丢弃，有界重查得到 v2 休市
    assert c._cached_sessions_day is None
    assert not c.store.prepared(DAY)

    # 持续变更超出重试上限时显式失败，不缓存
    counter = [0]
    query2 = FakeQuery(calendar_days=[date(2026, 11, 11), PREV, DAY])
    c2, _, _ = make(tmp_path / "c2", query=query2)
    c2.monotonic = Monotonic()

    def _always_changing(_day):
        counter[0] += 1
        return (f"v{counter[0]}",)

    c2.calendar_version = _always_changing
    with pytest.raises(RuntimeError, match="持续变更"):
        c2.sessions(DAY)
    assert query2.calendar_calls == 2
    assert c2._cached_sessions_day is None

    # H3-1：单边 None 换版（v1 -> None）也丢弃旧结果并重查，绝不拿旧开市结果继续采集
    query3 = FakeQuery(calendar_days=[date(2026, 11, 11), PREV, DAY])
    ver3: list[object | None] = [("v1",)]
    c3, clock3, _ = make(tmp_path / "c3", query=query3)
    c3.monotonic = Monotonic()
    c3.calendar_version = lambda _day: ver3[0]

    def _v1_to_none():
        if ver3[0] is not None:
            query3.calendar_days = [date(2026, 11, 11), PREV]
            ver3[0] = None

    query3.on_calendar_read = _v1_to_none
    clock3.at("09:20:00")
    c3.step()
    assert c3.status["phase"] == "closed"
    assert query3.calendar_calls == 2
    assert not c3.store.prepared(DAY)

    # M3-3：首读返回重复脏数据且读取期间换版（v1->v2 正常数据），先丢弃脏版本并重查成功
    query4 = FakeQuery(calendar_days=[PREV, DAY, DAY])
    ver4 = ["v1"]
    c4, _, _ = make(tmp_path / "c4", query=query4)
    c4.monotonic = Monotonic()
    c4.calendar_version = lambda _day: (ver4[0],)

    def _heal_on_version_bump():
        if ver4[0] == "v1":
            query4.calendar_days = [date(2026, 11, 11), PREV, DAY]
            ver4[0] = "v2"

    query4.on_calendar_read = _heal_on_version_bump
    assert c4.sessions(DAY) == [date(2026, 11, 11), PREV, DAY]
    assert query4.calendar_calls == 2


def test_same_step_revocation_before_collect_or_write_stops_collection(tmp_path):
    # M-1：同轮通过 sessions() 正缓存后，若在取数前或取数中撤销开市事实，本轮放弃落盘并转入 closed
    wh = Warehouse(tmp_path / "wh")
    _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, True)])
    _write_limits(wh, DAY)
    board_dir = tmp_path / "board"
    board_dir.mkdir()
    clock, mono = Clock(), Monotonic()
    transport = CountingTransport()
    transport.mono = mono
    c = Collector(
        BoardStore(board_dir), WarehouseQuery(wh), FakeProvider(),
        transport, "state:quote_realtime_latest",
        clock=clock, pause=lambda s: None, monotonic=mono,
    )
    c.step()  # 09:00 准备完成
    assert c.store.prepared(DAY)

    # 1) M3-4：取数前（store.prepared 返回后、collect 前）撤销开市 -> transport.calls == 0，不触发行情传输
    orig_prepared = c.store.prepared
    revoked_before_fetch = [False]

    def _revoke_after_prepared(d):
        res = orig_prepared(d)
        if not revoked_before_fetch[0] and clock.now.time() >= datetime(2026, 11, 13, 9, 30).time():
            revoked_before_fetch[0] = True
            _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, False)])
        return res

    c.store.prepared = _revoke_after_prepared
    clock.at("09:30:30")
    transport.value = snapshot("09:30:30", {"A.SH": quote("A.SH", "09:30:28", 11.0, 10.0)})
    c.step()
    assert c.status["phase"] == "closed"
    assert transport.calls == 0
    assert not c.store.raw_path(DAY).exists()

    # 恢复开市事实并建立正缓存，再测取数中撤销开市
    c.store.prepared = orig_prepared
    _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, True)])
    orig_get_key = transport.get_key

    def _revoke_during_fetch(key):
        val = orig_get_key(key)
        _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, False)])
        return val

    transport.get_key = _revoke_during_fetch
    clock.at("09:31:00")
    transport.value = snapshot("09:31:00", {"A.SH": quote("A.SH", "09:30:58", 11.0, 10.0)})
    c.step()
    assert c.status["phase"] == "closed"
    assert transport.calls == 1
    assert not c.store.raw_path(DAY).exists()
    assert c.store.last_published(DAY) is None


def test_negative_backoff_bypasses_on_verifiability_transition(tmp_path):
    # M-2 / Medium：指纹为 None 时不复用休市退避（开市恢复立即生效）；仅非空稳定指纹复用 60s 退避
    query = FakeQuery(calendar_days=[])
    version: list[object | None] = [None]
    mono = Monotonic()
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: version[0]

    c.step()
    assert c.status["phase"] == "closed" and query.calendar_calls == 1

    # 指纹持续为 None 时不复用退避，开市恢复后第 5 秒即可发现并准备
    query.calendar_days = [date(2026, 11, 11), PREV, DAY]
    mono.now = 5.0
    c.step()
    assert query.calendar_calls >= 2 and c.store.prepared(DAY)

    # 反向：休市 v1 进入退避后，版本稳定时保持退避，版本变为 None（已知 -> None）立即绕过退避重查
    query2 = FakeQuery(calendar_days=[date(2026, 11, 11), PREV])
    version2: list[object | None] = [("v1",)]
    mono2 = Monotonic()
    c2, _, _ = make(tmp_path / "c2", query=query2)
    c2.monotonic = mono2
    c2.calendar_version = lambda _day: version2[0]
    c2.step()
    assert query2.calendar_calls == 1
    mono2.now = 1.0
    c2.step()
    assert query2.calendar_calls == 1  # v1 未变，命中退避
    version2[0] = None
    mono2.now = 2.0
    c2.step()
    assert query2.calendar_calls == 2


def test_trading_calendar_version_rejects_symlinks_empty_and_non_regular_files(tmp_path):
    # M-3：受管目录/分区存在 symlink、空文件或非普通文件时一律返回 None（fail-closed）
    wh = Warehouse(tmp_path / "wh")
    _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, True)])
    q = WarehouseQuery(wh)
    assert _trading_calendar_version(q, DAY) is not None

    # 1) 空文件 -> None
    part = wh.path_for("trading_calendar", 2026)
    orig_bytes = part.read_bytes()
    part.write_bytes(b"")
    assert _trading_calendar_version(q, DAY) is None

    # 2) symlink 分区文件 -> None
    real_target = tmp_path / "outside.parquet"
    real_target.write_bytes(orig_bytes)
    part.unlink()
    part.symlink_to(real_target)
    assert _trading_calendar_version(q, DAY) is None
    part.unlink()

    # 3) 非普通文件（目录冒充 part.parquet）-> None
    part.mkdir()
    assert _trading_calendar_version(q, DAY) is None
    part.rmdir()

    # 4) symlink 年份目录 -> None
    part.write_bytes(orig_bytes)
    extra_target = tmp_path / "outside_year"
    extra_target.mkdir()
    link_year = wh.root / "trading_calendar" / "year=2025"
    link_year.symlink_to(extra_target)
    assert _trading_calendar_version(q, DAY) is None
    link_year.unlink()

    # 5) M3-2：已枚举年份目录缺少 part.parquet（FileNotFoundError）-> None，不返回部分指纹
    empty_year = wh.root / "trading_calendar" / "year=2025"
    empty_year.mkdir()
    assert _trading_calendar_version(q, DAY) is None


def test_hot_cache_becoming_unverifiable_falls_back_to_lock(tmp_path):
    # M-4：已热正缓存转为不可验证（v1 -> None）时，必须退回共享锁校验（遇排他锁即超时失败）
    wh = Warehouse(tmp_path / "wh")
    _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, True)])
    _write_limits(wh, DAY)
    board_dir = tmp_path / "board"
    board_dir.mkdir()
    lock_file = tmp_path / "warehouse-write.lock"
    lock_file.touch()

    clock, mono = Clock(), Monotonic()
    c = Collector(
        BoardStore(board_dir), WarehouseQuery(wh), FakeProvider(),
        FakeTransport(), "state:quote_realtime_latest",
        lock=lock_file, lock_timeout_s=0.1,
        clock=clock, pause=lambda s: None, monotonic=mono,
    )
    c.step()  # 建立热正缓存
    assert c.store.prepared(DAY) and c._cached_sessions_day == DAY

    # 破坏分区文件为 0 字节使其不可验证，同时持有真实排他锁
    wh.path_for("trading_calendar", 2026).write_bytes(b"")
    with lock_file.open("r") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            clock.at("09:24:00")
            with pytest.raises(TimeoutError, match="warehouse 写锁长时间被占用"):
                c.step()
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def test_shared_lock_validates_timeout_and_respects_short_deadline(tmp_path):
    # L-1：校验非法 timeout_s，并确认短超时不会睡满 1 秒
    lock_file = tmp_path / "warehouse-write.lock"
    lock_file.touch()
    for bad in (-0.1, float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="有限非负数"):
            with shared_lock(lock_file, timeout_s=bad):
                pass

    with lock_file.open("r") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            t0 = time_mod.monotonic()
            with pytest.raises(TimeoutError, match="warehouse 写锁长时间被占用"):
                with shared_lock(lock_file, timeout_s=0.15):
                    pass
            elapsed = time_mod.monotonic() - t0
            assert 0.14 <= elapsed < 0.5
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # L3-1：短超时窗口内提前释放锁时，能在截止前成功拿到锁而非睡满报错
    import threading

    with lock_file.open("r") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        released = threading.Event()

        def _release_soon():
            time_mod.sleep(0.03)
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            released.set()

        t = threading.Thread(target=_release_soon)
        t.start()
        try:
            with shared_lock(lock_file, timeout_s=0.3):
                pass
        finally:
            t.join(timeout=2.0)
            if not released.is_set():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def test_shared_lock_rejects_late_wakeup_past_deadline(tmp_path, monkeypatch):
    # Low：调度延迟导致唤醒晚于截止点时，即使锁已释放也不进入临界区
    from qsys.data.board import collector_cli

    lock_file = tmp_path / "warehouse-write.lock"
    lock_file.touch()
    fake_now = [0.0]

    with lock_file.open("r") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def _fake_sleep(_s):
            # 模拟调度延迟晚唤醒，同时持锁方已释放
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            fake_now[0] = 0.45

        monkeypatch.setattr(collector_cli.time_mod, "monotonic", lambda: fake_now[0])
        monkeypatch.setattr(collector_cli.time_mod, "sleep", _fake_sleep)
        try:
            with pytest.raises(TimeoutError, match="warehouse 写锁长时间被占用"):
                with shared_lock(lock_file, timeout_s=0.3):
                    pass
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def test_sessions_backoff_on_closed_empty_and_slow_query_and_recovers(tmp_path):
    # L2：空结果（带 pl.Date schema）+ 慢查询单调时钟精确到期点 + 补采恢复
    query = FakeQuery(calendar_days=[])
    mono = Monotonic()
    query.mono = mono
    query.calendar_cost_s = 15.0  # 查询耗时 15s，返回时 mono.now == 15.0，退避应到 75.0
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: ("v1",)

    c.step()
    assert c.status["phase"] == "closed" and query.calendar_calls == 1
    assert mono.now == 15.0

    # 精确边界：74.0 仍在退避窗口内，零新增查询
    mono.now = 15.0 + SESSIONS_RETRY_S - 1.0
    query.calendar_days = [date(2026, 11, 11), PREV, DAY]
    c.step()
    assert c.status["phase"] == "closed" and query.calendar_calls == 1

    # 75.0 到期后重查，发现补采的交易日并转入正缓存与准备
    mono.now = 15.0 + SESSIONS_RETRY_S
    query.calendar_cost_s = 0.0
    c.step()
    assert query.calendar_calls == 2 and c.store.prepared(DAY)

    # 后续同日版本未变不再查日历
    mono.now += SESSIONS_RETRY_S * 5
    c.step()
    assert query.calendar_calls == 2


def test_both_backoffs_reset_on_day_change_before_expiry(tmp_path):
    # L2：两种退避在到期前跨自然日立即失效
    next_day = date(2026, 11, 16)
    query = FakeQuery(limits=False, calendar_days=[date(2026, 11, 11), PREV])
    mono = Monotonic()
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: ("v1",)

    # 1) 日历退避尚未到期时跨日 -> 立即重查
    c.step()
    assert query.calendar_calls == 1
    query.calendar_days = [date(2026, 11, 11), PREV, DAY, next_day]
    clock.now = datetime(2026, 11, 16, 9, 0, 0)
    mono.now = 1.0  # 远早于 SESSIONS_RETRY_S
    c.step()
    assert query.calendar_calls == 2 and query.price_limits_calls == 1

    # 2) 准备退避尚未到期时跨日 -> 立即重查
    next_day_2 = date(2026, 11, 17)
    query.calendar_days.append(next_day_2)
    query.limits = True
    clock.now = datetime(2026, 11, 17, 9, 0, 0)
    mono.now = 2.0  # 远早于 PREPARE_RETRY_S
    c.step()
    assert query.price_limits_calls == 2 and c.store.prepared(next_day_2)


def test_direct_sessions_call_for_other_day_does_not_clear_prepare_backoff(tmp_path):
    # L1：直接调用 sessions(other_day) 不影响当前日期的准备退避
    other_day = date(2026, 11, 16)
    query = FakeQuery(limits=False, calendar_days=[date(2026, 11, 11), PREV, DAY, other_day])
    mono = Monotonic()
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: ("v1",)

    c.step()
    assert query.price_limits_calls == 1
    c.sessions(other_day)
    # 仍在单调时钟 0.0，DAY 的准备退避必须保持有效
    query.limits = True
    c.step()
    assert query.price_limits_calls == 1 and not c.store.prepared(DAY)


def test_backoff_uses_post_query_monotonic_and_ignores_wall_clock_jumps(tmp_path):
    query = FakeQuery(limits=False)
    mono = Monotonic()
    query.mono = mono
    query.price_limits_cost_s = 40.0  # 首次查询耗时 40s，超过 30s 退避窗口
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: ("v1",)

    c.step()  # 09:00 启动，返回时 mono.now == 40.0，退避应到 70.0
    assert query.price_limits_calls == 1
    assert mono.now == 40.0

    # 同日墙钟前跳 10 分钟或回拨 10 分钟都不影响单调时钟退避
    clock.at("09:10:00")
    mono.now = 69.0
    c.step()
    assert query.price_limits_calls == 1

    clock.at("08:50:00")
    mono.now = 70.0
    query.price_limits_cost_s = 0.0
    query.limits = True
    c.step()
    assert query.price_limits_calls == 2 and c.store.prepared(DAY)


def test_errors_are_not_cached_or_backed_off(tmp_path):
    query = FakeQuery(limits=True)
    mono = Monotonic()
    c, clock, _ = make(tmp_path, query=query)
    c.monotonic = mono
    c.calendar_version = lambda _day: ("v1",)

    # trading_calendar 失败不缓存、不退避，下一轮立刻重查
    query.calendar_error = TimeoutError("warehouse 写锁长时间被占用")
    with pytest.raises(TimeoutError):
        c.step()
    assert query.calendar_calls == 1
    query.calendar_error = None
    query.price_limits_error = TimeoutError("warehouse 写锁长时间被占用")
    with pytest.raises(TimeoutError):
        c.step()
    assert query.calendar_calls == 2 and query.price_limits_calls == 1

    # price_limits 失败同样不设退避，下一轮立刻重查并成功（日历已命中正缓存）
    query.price_limits_error = None
    c.step()
    assert query.calendar_calls == 2 and query.price_limits_calls == 2
    assert c.store.prepared(DAY)


def test_cached_trading_day_collects_and_persists_under_exclusive_warehouse_lock(tmp_path):
    # M2：真实 Warehouse + 真实排他 flock + 短锁超时 + 业务断言（传输调用与落库时间）
    wh = Warehouse(tmp_path / "wh")
    _write_calendar(wh, [(date(2026, 11, 11), True), (PREV, True), (DAY, True)])
    _write_limits(wh, DAY)
    board_dir = tmp_path / "board"
    board_dir.mkdir()
    lock_file = tmp_path / "warehouse-write.lock"
    lock_file.touch()

    clock, mono = Clock(), Monotonic()
    transport = CountingTransport()
    transport.mono = mono
    c = Collector(
        BoardStore(board_dir), WarehouseQuery(wh), FakeProvider(),
        transport, "state:quote_realtime_latest",
        lock=lock_file, lock_timeout_s=0.2,
        clock=clock, pause=lambda s: None, monotonic=mono,
    )

    c.step()  # 09:00 准备完成，交易日已绑定文件版本缓存
    assert c.store.prepared(DAY)

    # 模拟 09:24 premarket-limits 持有排他写锁期间，看板循环不再碰锁，正常拉取快照并入库
    with lock_file.open("r") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            clock.at("09:24:00")
            transport.value = snapshot("09:24:00", {"A.SH": quote("A.SH", "09:24:00", 11.0, 10.0)})
            c.step()
            assert c.status["phase"] == "collecting" and c.status["error"] is None
            assert transport.calls == 1
            assert c.store.last_published(DAY) == datetime(2026, 11, 13, 9, 24, 0)
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@pytest.fixture
def raw_disk_available(monkeypatch):
    from qsys.data.board import collector_cli
    from qsys.ops.storage import DiskStatus, GIB

    monkeypatch.setattr(collector_cli, "disk_status", lambda path: DiskStatus(32 * GIB, 16 * GIB, 16 * GIB))


def test_missing_limits_collects_through_backoff_and_replays_once(tmp_path, raw_disk_available):
    from qsys.research.limit_up_v2.arena_route_b import extract_board_raw_0925_quotes

    q = FakeQuery(limits=False)
    c, clock, _ = make(tmp_path, query=q)
    c.transport, c.monotonic = CountingTransport(), Monotonic()
    c.transport.mono = c.monotonic
    c.step()
    c.transport.value = snapshot("09:25:10", {"A.SH": quote("A.SH", "09:25:00", 11, 10, bidv=10)})
    steps(c, clock, "09:25:10", "09:25:15")
    assert c.transport.calls == 1 and q.price_limits_calls == 1
    assert not c.store.prepared(DAY) and c.board is None
    frame, published = extract_board_raw_0925_quotes(tmp_path, DAY)
    assert frame["symbol"].to_list() == ["A.SH"] and published.second == 10

    # 重启后同一发布时间换了证券集合也不能混帧，更旧的快照不能倒灌。
    c, clock, transport = make(tmp_path, query=q)
    c.monotonic = Monotonic()
    for now, ts in [("09:25:11", "09:25:10"), ("09:25:26", "09:25:05"),
                    ("09:25:41", "09:25:41")]:
        clock.at(now)
        transport.value = snapshot(ts, {"B.SZ": quote("B.SZ", ts, 21, 20)})
        c.step()
    assert [(ts.second, list(rows)) for ts, rows in c.store.raw_snapshots(DAY)] == [
        (10, ["A.SH"]), (41, ["B.SZ"])]
    q.limits = True
    c.monotonic.now = PREPARE_RETRY_S
    clock.at("09:25:56")
    c.step()
    assert c.store.prepared(DAY) and c.board.last_published.second == 41
    with sqlite3.connect(c.store.path) as con:
        assert con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 2
    clock.at("15:11:00")
    c.step()
    assert c.store.compacted(DAY) and not c.store.raw_path(DAY).exists()


def test_prepare_lock_busy_keeps_verified_calendar_raw_only(tmp_path, raw_disk_available):
    c, clock, transport = make(tmp_path, query=FakeQuery(limits=False))
    c.lock = tmp_path / "warehouse.lock"
    c.lock.touch()
    c.calendar_version = lambda day: ("v1",)
    c.monotonic = Monotonic()
    c.step()
    c.monotonic.now = PREPARE_RETRY_S
    c.lock_timeout_s = 0.1
    clock.at("09:25:15")
    transport.value = snapshot("09:25:15", {"A.SH": quote("A.SH", "09:25:00", 11, 10)})
    with c.lock.open("r") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        c.step()
    assert not c.store.prepared(DAY) and c.board is None
    assert [ts for ts, _ in c.store.raw_snapshots(DAY)] == [clock()]
    c.query.limits = True
    c.monotonic.now += PREPARE_RETRY_S
    clock.at("15:11:00")
    c.step()
    assert c.store.last_published(DAY) == datetime(2026, 11, 13, 9, 25, 15)
    assert c.store.compacted(DAY)


def test_waiting_for_limits_rechecks_calendar_after_fetch(tmp_path, raw_disk_available):
    c, clock, transport = make(tmp_path, query=FakeQuery(limits=False))
    c.monotonic = Monotonic()
    c.step()
    clock.at("09:25:15")

    def revoke(key):
        c.query.calendar_days = [PREV]
        return snapshot("09:25:15", {"A.SH": quote("A.SH", "09:25:00", 11, 10)})

    transport.get_key = revoke
    c.step()
    assert c.status["phase"] == "closed"
    assert not c.store.raw_path(DAY).exists()


def test_unprepared_raw_respects_disk_reserve_and_keeps_prior_day(tmp_path, monkeypatch):
    from qsys.data.board import collector_cli
    from qsys.ops.storage import DiskStatus, FREE_FAIL_BYTES, GIB

    c, clock, transport = make(tmp_path, query=FakeQuery(limits=False))
    c.monotonic = Monotonic()
    old = c.store.raw_path(PREV)
    old.parent.mkdir()
    old.write_bytes(b"prior evidence")
    free = FREE_FAIL_BYTES + GIB - 1

    def usage(path):
        assert path == old.parent
        return DiskStatus(20 * GIB, 20 * GIB - free, free)

    monkeypatch.setattr(collector_cli, "disk_status", usage)
    clock.at("09:25:15")
    transport.value = snapshot("09:25:15", {"A.SH": quote("A.SH", "09:25:00", 11, 10)})
    with pytest.raises(OSError, match="原始行情盘不足"):
        c.step()
    assert not c.store.raw_path(DAY).exists() and not c.store.prepared(DAY)
    free += 1
    c.step()
    assert [ts for ts, _ in c.store.raw_snapshots(DAY)] == [clock()]
    assert old.read_bytes() == b"prior evidence"
