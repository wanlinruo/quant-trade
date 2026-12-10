import threading
from datetime import date, datetime

from qsys.live.config import StreamConfig
from qsys.live.messages import MarketOverviewSnapshot, MarketQuote, QuoteSnapshot
from qsys.live.transport import MemoryTransport
from qsys.data.pipeline.premarket import publish_key
from qsys.paper.quotes import (
    MarketGateway,
    QuoteClient,
    build_market_overview,
    build_market_schedule,
)


def test_quote_request_round_trip_is_read_only():
    transport, streams = MemoryTransport(), StreamConfig()

    def provider(symbols):
        return {s: MarketQuote(symbol=s, at=datetime.now(), price=10, open=9.8,
                               high=10.1, low=9.7, prev_close=9.7, volume=1000)
                for s in symbols}

    gateway = MarketGateway(transport, streams, provider)
    client = QuoteClient(transport, streams, consumer="test", timeout=1)
    output = {}
    thread = threading.Thread(target=lambda: output.update(client.request(["600036.SH"])))
    thread.start()
    while not transport.all_messages(streams.quote_requests):
        pass
    gateway.run_once()
    thread.join(2)
    assert output["600036.SH"].price == 10
    assert output["600036.SH"].received_at is not None
    assert transport.all_messages(streams.orders) == []


def test_quote_client_skips_a_persisted_response_group_backlog():
    """A restarted/idle client must spend its timeout on its own response."""
    transport, streams = MemoryTransport(), StreamConfig()
    group = "paper-quotes-shadow-core"
    transport.ensure_group(streams.quote_snapshots, group)
    for index in range(250):
        transport.append(streams.quote_snapshots, QuoteSnapshot(
            request_id=f"stale-{index}", published_at=datetime.now(), quotes={},
        ).to_payload())

    gateway = MarketGateway(transport, streams, lambda symbols: {
        symbol: MarketQuote(
            symbol=symbol, at=datetime.now(), price=10, open=9.8,
            high=10.1, low=9.7, prev_close=9.7, volume=1000,
        ) for symbol in symbols
    })
    client = QuoteClient(transport, streams, consumer="shadow-core", timeout=1)
    output = {}
    thread = threading.Thread(
        target=lambda: output.update(client.request(["600036.SH"]))
    )
    thread.start()
    while not transport.all_messages(streams.quote_requests):
        pass
    gateway.run_once()
    thread.join(2)

    assert output["600036.SH"].price == 10
    assert transport.pending(streams.quote_snapshots, group) == []


def _quote(symbol, price, previous=10, *, high=None, upper=None, lower=None,
           amount=100, suspended=False, bid1_volume=0, ask1_volume=0,
           bid1=None, ask1=None):
    return MarketQuote(symbol=symbol, at=datetime(2026, 9, 16, 10), price=price,
                       open=previous, high=high or price, low=price,
                       prev_close=previous, amount=amount, upper_limit=upper,
                       lower_limit=lower, suspended=suspended,
                       bid1=price if bid1 is None else bid1,
                       ask1=price if ask1 is None else ask1,
                       bid1_volume=bid1_volume, ask1_volume=ask1_volume)


def test_market_overview_aggregates_all_a_share_boards():
    now = datetime(2026, 9, 16, 10, 30)
    snapshot = build_market_overview({
        "000001.SH": _quote("000001.SH", 3300, 3270),
        "600001.SH": _quote("600001.SH", 11, high=11, bid1_volume=500),
        "000001.SZ": _quote("000001.SZ", 9, high=10.5, ask1_volume=800),
        "300001.SZ": _quote("300001.SZ", 10, ask1_volume=300),
        "688001.SH": _quote("688001.SH", 12, bid1_volume=20),
        "920001.BJ": _quote("920001.BJ", 13, bid1_volume=9),
        "600002.SH": _quote("600002.SH", 0, suspended=True),
    }, limits={"600001.SH": (11, 9), "000001.SZ": (11, 9), "300001.SZ": (12, 10),
               "688001.SH": (12, 8), "920001.BJ": (13, 7)}, now=now)
    assert snapshot.valid_stock_count == 5
    assert (snapshot.advance_count, snapshot.decline_count, snapshot.flat_count) == (3, 1, 1)
    assert snapshot.limit_up_count == 3
    assert snapshot.limit_down_count == 2
    assert snapshot.touched_limit_up_count == 3
    assert snapshot.broken_board_count == 0
    assert snapshot.limit_price_missing_count == 0
    assert (snapshot.limit_up_unknown_count, snapshot.limit_down_unknown_count) == (0, 0)
    assert snapshot.indices[0].name == "上证指数"
    dist = {b.label: b.count for b in snapshot.return_distribution.bins}
    assert dist["涨停"] == 3 and dist["跌停"] == 2 and sum(dist.values()) == 5
    assert snapshot.return_distribution.sample_count == snapshot.valid_stock_count


def test_return_distribution_boundaries_unknown_seal_and_total():
    """#675：边界值落唯一一档；封板未知 / 缺直取价按涨跌幅归档，合计 = 有效家数。"""
    prices = {  # 前收 10：涨跌幅 -8%,-7%,-5%,-3%,-0.1%,0,+0.1%,+3%,+5%,+7%,+9%
        "600101.SH": 9.2, "600102.SH": 9.3, "600103.SH": 9.5, "600104.SH": 9.7, "600105.SH": 9.99,
        "600106.SH": 10.0, "600107.SH": 10.01, "600108.SH": 10.3, "600109.SH": 10.5, "600110.SH": 10.7,
        "600111.SH": 10.9}
    quotes = {s: _quote(s, v) for s, v in prices.items()}
    quotes["600112.SH"] = _quote("600112.SH", 11, high=11)            # 涨停价但两侧无量：封板未知
    quotes["600113.SH"] = _quote("600113.SH", 11, high=11, bid1_volume=5)  # 封板涨停
    quotes["600114.SH"] = _quote("600114.SH", 9, bid1=8.99, ask1_volume=0, bid1_volume=0)  # 缺直取价
    limits = {"600112.SH": (11, 9), "600113.SH": (11, 9)}
    snap = build_market_overview(quotes, limits=limits, now=datetime(2026, 9, 16, 10, 30))
    dist = {b.label: b.count for b in snap.return_distribution.bins}
    assert dist == {"跌停": 0, "−7%以下": 2, "−7~−5": 1, "−5~−3": 1, "−3~0": 2, "平": 1, "0~3": 1,
                    "3~5": 1, "5~7": 1, "7%以上": 3, "涨停": 1}
    # −7%、−5%、−3%、+3%、+5%、+7% 恰在档界：各落含该下界的一档；−10%（缺直取价）落 −7%以下
    assert sum(dist.values()) == snap.valid_stock_count == snap.return_distribution.sample_count == 14
    assert dist["涨停"] == snap.limit_up_count
    flat = next(b for b in snap.return_distribution.bins if b.kind == "flat")
    assert (flat.lower, flat.upper, flat.lower_inclusive, flat.upper_inclusive) == (0.0, 0.0, True, True)


def test_old_snapshot_without_distribution_parses_as_none():
    raw = build_market_overview({"600101.SH": _quote("600101.SH", 10.1)}, now=datetime(2026, 9, 16, 10)
                                ).model_dump(exclude={"return_distribution"})
    assert MarketOverviewSnapshot.model_validate(raw).return_distribution is None


def test_market_overview_without_order_book_is_seal_unknown_not_limit_up():
    """#647：两侧盘口量都为 0 时不能按价格口径判封板，也不算炸板。"""
    snapshot = build_market_overview({
        "600001.SH": _quote("600001.SH", 11, high=11),
        "000001.SZ": _quote("000001.SZ", 9, high=9.5),
        "000002.SZ": _quote("000002.SZ", 11, high=11, bid1_volume=10, bid1=10.99),
    }, limits={"600001.SH": (11, 9), "000001.SZ": (11, 9), "000002.SZ": (11, 9)},
        now=datetime(2026, 9, 16, 10, 30))
    assert (snapshot.limit_up_count, snapshot.limit_down_count) == (0, 0)
    assert snapshot.limit_up_unknown_count == 2  # 买一不在涨停价也不是封板证据
    assert snapshot.limit_down_unknown_count == 1
    assert snapshot.touched_limit_up_count == 2
    assert snapshot.broken_board_count == 0


def test_gateway_publishes_one_atomic_overview_key():
    transport, streams = MemoryTransport(), StreamConfig()
    transport.set_key(publish_key(streams, date(2026, 9, 16)), '{"600001.SH": [11, 9]}')
    gateway = MarketGateway(transport, streams, lambda symbols: {})
    gateway.publish_overview({"600001.SH": _quote("600001.SH", 11, bid1_volume=1)},
                             now=datetime(2026, 9, 16, 10, 30))
    raw = transport.get_key(streams.market_snapshot)
    assert raw is not None
    assert MarketOverviewSnapshot.model_validate_json(raw).limit_up_count == 1


def test_gateway_publishes_stable_latest_quote_snapshot_and_rejects_empty_replace():
    transport, streams = MemoryTransport(), StreamConfig()
    gateway = MarketGateway(transport, streams, lambda symbols: {})
    now = datetime(2026, 9, 16, 10, 30)
    gateway.publish_latest_quotes({"600001.SH": _quote("600001.SH", 11)}, now=now)
    raw = transport.get_key(streams.quote_latest)
    assert QuoteSnapshot.model_validate_json(raw).published_at == now
    import pytest
    from qsys.paper.quotes import QuoteUnavailable
    with pytest.raises(QuoteUnavailable, match="为空"):
        gateway.publish_latest_quotes({}, now=now)
    assert transport.get_key(streams.quote_latest) == raw


def test_market_overview_treats_limit_price_with_remaining_ask_as_broken():
    snapshot = build_market_overview({
        "002631.SZ": _quote(
            "002631.SZ", 13.23, previous=12.03, high=13.23,
            ask1_volume=2_830_000,
        ),
    }, limits={"002631.SZ": (13.23, 10.83)},
        now=datetime(2026, 9, 18, 15, 30))

    assert snapshot.limit_up_count == 0
    assert snapshot.touched_limit_up_count == 1
    assert snapshot.broken_board_count == 1


def test_market_overview_uses_direct_limits_and_never_derives_them():
    """D-19：QMT get_full_tick 不给涨跌停价。只认盘前发布的 stk_limit，缺价不计入并计数。

    主板 ST 在 2026-07-06 前是 5% 档：按板块 10% 自算会把封在 5% 涨停的票算成未涨停。
    """
    snapshot = build_market_overview({
        "600001.SH": _quote("600001.SH", 10.5, high=10.5, bid1_volume=3),  # ST，直取涨停 10.50
        "300001.SZ": _quote("300001.SZ", 12, high=12),       # 无直取价
        "000001.SZ": _quote("000001.SZ", 10.5, high=11),
    }, limits={"600001.SH": (10.5, 9.5), "000001.SZ": (11, 9)},
        now=datetime(2026, 9, 16, 10, 30))
    assert snapshot.limit_up_count == 1
    assert snapshot.touched_limit_up_count == 2
    assert snapshot.broken_board_count == 1
    assert snapshot.limit_price_missing_count == 1


def test_market_schedule_uses_the_operational_overview_windows():
    sessions = [date(2026, 9, 16), date(2026, 9, 18)]
    before = build_market_schedule(datetime(2026, 9, 16, 8, 59, 59), sessions)
    morning_start = build_market_schedule(datetime(2026, 9, 16, 9), sessions)
    lunch = build_market_schedule(datetime(2026, 9, 16, 12), sessions)
    afternoon_end = build_market_schedule(datetime(2026, 9, 16, 15, 30), sessions)
    after = build_market_schedule(datetime(2026, 9, 16, 15, 30, 1), sessions)
    holiday = build_market_schedule(datetime(2026, 9, 17, 10), sessions)
    assert before.is_open is False
    assert before.next_open_at == datetime(2026, 9, 16, 9)
    assert morning_start.is_open is True
    assert lunch.is_open is False
    assert lunch.next_open_at == datetime(2026, 9, 16, 13)
    assert afternoon_end.is_open is True
    assert after.is_open is False
    assert after.next_open_at == datetime(2026, 9, 18, 9)
    assert holiday.is_trading_day is False
    assert holiday.next_open_at == datetime(2026, 9, 18, 9)


# --- D-19：盘前 Tushare stk_limit 与 QMT get_instrument_detail 逐只核对 -------

def test_limit_check_runs_in_batches_and_publishes_once_complete():
    import json

    transport, streams = MemoryTransport(), StreamConfig()
    day = date(2026, 9, 17)
    transport.set_key(publish_key(streams, day), json.dumps({
        "600000.SH": [10.01, 8.19], "000010.SZ": [1.73, 1.41], "300001.SZ": [12.0, 8.0],
    }))
    qmt = {"600000.SH": (10.01, 8.19), "000010.SZ": (1.74, 1.41)}  # 300001.SZ QMT 无数据
    calls = []

    def detail(symbols):
        calls.append(list(symbols))
        return {s: qmt[s] for s in symbols if s in qmt}

    gateway = MarketGateway(transport, streams, lambda symbols: {})
    assert gateway.check_limits_step(detail, day, batch=2) is False
    assert transport.get_key(f"{streams.price_limits}_check:20260917") is None
    assert gateway.check_limits_step(detail, day, batch=2) is True
    report = json.loads(transport.get_key(f"{streams.price_limits}_check:20260917"))
    assert report["checked"] == 3
    assert report["mismatched"] == 1 and report["missing_in_qmt"] == 1
    assert report["samples"][0]["symbol"] == "000010.SZ"
    # 当日核对完成后不再重复调用 QMT
    assert gateway.check_limits_step(detail, day, batch=2) is True
    assert len(calls) == 2


def _run_limit_check(published, qmt):
    import json

    transport, streams = MemoryTransport(), StreamConfig()
    day = date(2026, 10, 13)
    transport.set_key(publish_key(streams, day), json.dumps(published))
    gateway = MarketGateway(transport, streams, lambda symbols: {})
    assert gateway.check_limits_step(lambda s: {k: qmt[k] for k in s if k in qmt}, day) is True
    return json.loads(transport.get_key(f"{streams.price_limits}_check:20261013"))


def test_limit_check_treats_both_unbounded_sentinels_as_equivalent():
    """#283：新股无涨跌幅限制时两边用不同哨兵，语义相同，不算不一致。"""
    report = _run_limit_check(
        {"001246.SZ": [999999.999, 0.01], "301660.SZ": [1000000.0, 0.01],
         "600000.SH": [10.01, 8.19]},
        {"001246.SZ": (100000.0, 0.0), "301660.SZ": (100000.0, 0.0),
         "600000.SH": (10.01, 8.19)},
    )
    assert report["mismatched"] == 0 and report["samples"] == []
    assert report["unbounded_equivalent"] == 2
    assert report["checked"] == 3 and report["missing_in_qmt"] == 0


def test_limit_check_flags_one_sided_or_real_price_differences():
    report = _run_limit_check(
        {"001246.SZ": [999999.999, 0.01], "000010.SZ": [1.73, 1.41],
         "300001.SZ": [12.0, 8.0]},
        # 只有一边无限制、或实际价格不同，都是真实不一致
        {"001246.SZ": (11.0, 9.0), "000010.SZ": (1.74, 1.41),
         "300001.SZ": (100000.0, 0.0)},
    )
    assert report["unbounded_equivalent"] == 0
    assert report["mismatched"] == 3
    assert {r["symbol"] for r in report["samples"]} == {"001246.SZ", "000010.SZ", "300001.SZ"}


def test_limit_check_keeps_missing_qmt_symbols_for_follow_up():
    published = {f"{i:06d}.SZ": [10.0, 8.0] for i in range(205)}
    report = _run_limit_check(published, {"000000.SZ": (10.0, 8.0)})
    assert report["missing_in_qmt"] == 204
    assert len(report["missing_samples"]) == 200
    assert report["missing_samples"][0] == {"symbol": "000001.SZ", "tushare": [10.0, 8.0], "qmt": None}


def test_limit_check_waits_until_tushare_limits_are_published():
    transport, streams = MemoryTransport(), StreamConfig()
    gateway = MarketGateway(transport, streams, lambda symbols: {})
    assert gateway.check_limits_step(lambda s: {}, date(2026, 9, 17)) is False


def test_redis_connection_loss_is_a_retryable_quote_outage():
    """#636：Windows 重启时 Redis 隧道断开，不能把模拟账户直接打成 error。"""
    import pytest
    import redis.exceptions

    from qsys.paper.quotes import QuoteUnavailable

    class Dropping(MemoryTransport):
        def __init__(self, exc):
            super().__init__()
            self.exc = exc

        def append(self, stream, payload, *, maxlen=None):
            raise self.exc

    streams = StreamConfig()
    for exc in (redis.exceptions.ConnectionError("Connection closed by server."),
                redis.exceptions.TimeoutError("Timeout reading from socket"),
                ConnectionResetError(104, "Connection reset by peer")):
        client = QuoteClient(Dropping(exc), streams, consumer="test", timeout=1)
        with pytest.raises(QuoteUnavailable, match="Redis 连接中断"):
            client.request(["600036.SH"])


def test_market_heartbeat_carries_order_book_ratio_of_latest_quotes():
    """#651：健康观察器只能读心跳，网关把全推盘口覆盖写进行情心跳。"""
    from qsys.live.messages import Heartbeat

    transport, streams = MemoryTransport(), StreamConfig()
    gateway = MarketGateway(transport, streams, lambda symbols: {})
    gateway.beat(expected_interval_s=1, phase="afternoon")
    first = Heartbeat.model_validate_json(transport.get_key(f"{streams.heartbeat}:market"))
    assert first.order_book_ratio is None and first.order_book_at is None  # 未统计不冒充

    booked = _quote("600001.SH", 11).model_copy(update={"bid1": 10.99, "ask1": 11.0})
    bare = _quote("600002.SH", 11).model_copy(update={"bid1": 0.0, "ask1": 0.0})
    now = datetime(2026, 11, 12, 13, 44, 38)
    gateway.publish_latest_quotes({"600001.SH": booked, "600002.SH": bare}, now=now)
    gateway.beat(expected_interval_s=1, phase="afternoon")
    beat = Heartbeat.model_validate_json(transport.get_key(f"{streams.heartbeat}:market"))
    assert beat.order_book_ratio == 0.5 and beat.order_book_at == now


def test_old_heartbeat_consumers_ignore_the_new_fields():
    from qsys.live.messages import Heartbeat

    raw = Heartbeat(source="market", at=datetime(2026, 11, 12, 13, 0),
                    order_book_ratio=0.99, order_book_at=datetime(2026, 11, 12, 13, 0)
                    ).model_dump_json()
    assert '"order_book_ratio":0.99' in raw.replace(" ", "")


def test_quote_streams_are_bounded_but_requests_still_round_trip():
    """#535：行情请求/响应流带长度上限；其他流不受影响。"""
    from qsys.paper.quotes import QUOTE_STREAM_MAXLEN

    calls = []

    class Recording(MemoryTransport):
        def append(self, stream, payload, *, maxlen=None):
            calls.append((stream, maxlen))
            return super().append(stream, payload, maxlen=maxlen)

    transport, streams = Recording(), StreamConfig()
    gateway = MarketGateway(transport, streams, lambda symbols: {s: _quote(s, 11) for s in symbols})
    from qsys.live.messages import QuoteRequest
    transport.append(streams.quote_requests, QuoteRequest(
        request_id="r1", symbols=["600001.SH"], requested_at=datetime(2026, 9, 16, 10)).to_payload(),
        maxlen=QUOTE_STREAM_MAXLEN)
    assert gateway.run_once() == 1
    assert (streams.quote_snapshots, QUOTE_STREAM_MAXLEN) in calls


def test_limit_check_step_yields_when_time_budget_exceeded_and_preserves_pending_on_error():
    """#823: 慢速 QMT 核对必须在 time_budget_s 耗尽后让出，且异常时不丢失待核对标的。"""
    import json
    import pytest

    transport, streams = MemoryTransport(), StreamConfig()
    day = date(2026, 12, 10)
    published = {f"{i:06d}.SZ": [10.0, 8.0] for i in range(6)}
    transport.set_key(f"{streams.price_limits}:20261210", json.dumps(published))
    gateway = MarketGateway(transport, streams, lambda symbols: {})

    now_t = [0.0]
    calls = []

    def slow_detail(symbols):
        calls.append(list(symbols))
        now_t[0] += 0.6  # 单次 sub_batch 即超过 0.5s 预算
        return {s: (10.0, 8.0) for s in symbols}

    # 第一轮只查 1 个 sub_batch=2 即让出（不会一次卡满 batch=500）
    assert gateway.check_limits_step(
        slow_detail, day, batch=500, time_budget_s=0.5, sub_batch=2, clock=lambda: now_t[0],
    ) is False
    assert len(calls) == 1 and len(calls[0]) == 2

    # 模拟下一次 RPC 抛异常：剩余 4 只标的必须完整保留在 pending 中
    def failing_detail(symbols):
        raise RuntimeError("qmt rpc transient error")

    with pytest.raises(RuntimeError, match="transient"):
        gateway.check_limits_step(
            failing_detail, day, batch=500, time_budget_s=0.5, sub_batch=2, clock=lambda: now_t[0],
        )

    # 恢复后继续完成全部剩余 4 只，最终报告 checked == 6 且无遗漏
    assert gateway.check_limits_step(
        slow_detail, day, batch=500, time_budget_s=0.5, sub_batch=2, clock=lambda: now_t[0],
    ) is False
    assert gateway.check_limits_step(
        slow_detail, day, batch=500, time_budget_s=0.5, sub_batch=2, clock=lambda: now_t[0],
    ) is True
    report = json.loads(transport.get_key(f"{streams.price_limits}_check:20261210"))
    assert report["checked"] == 6 and report["mismatched"] == 0 and report["missing_in_qmt"] == 0


def test_market_heartbeat_keepalive_beats_during_activity_and_stops_after_timeout():
    """#823: 活动窗口内保活心跳带 activity=event；超过上限后停止保活且不刷新 at，不掩盖真死锁。"""
    import importlib.util
    import sys
    import pytest
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "run_market_gateway",
        Path(__file__).resolve().parents[2] / "scripts" / "run_market_gateway.py",
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    beats = []
    now_m = [100.0]
    keepalive = mod.MarketHeartbeatKeepalive(
        lambda **kw: beats.append(kw),
        max_keepalive_s=10.0,
        poll_interval_s=0.05,
        monotonic=lambda: now_m[0],
        now=lambda: datetime(2026, 12, 10, 8, 58, 0),
    )

    # 非活动期间不发保活心跳
    assert keepalive.pulse_if_due() is False
    assert beats == []

    with keepalive.activity("limit_check", expected_interval_s=3.0, phase="prepare"):
        # 拒绝嵌套 activity
        with pytest.raises(RuntimeError, match="nested"):
            with keepalive.activity("nested", expected_interval_s=3.0, phase="prepare"):
                pass
        # 未到间隔不发
        now_m[0] = 102.0
        assert keepalive.pulse_if_due() is False
        # 到间隔发一次正常保活心跳
        now_m[0] = 103.5
        assert keepalive.pulse_if_due() is True
        assert beats[-1]["activity"] == "event"
        assert beats[-1]["event_key"] == "limit_check"
        assert beats[-1]["event_timed_out"] is False
        # 超过 max_keepalive_s=10s：停止保活且不再刷新 at（Audit High-2）
        now_m[0] = 111.0
        assert keepalive.pulse_if_due() is False
        now_m[0] = 120.0
        assert keepalive.pulse_if_due() is False
        assert len(beats) == 1

    # 离开活动窗口后单写者队列会先冲刷一条 idle 心跳，随后静默；真实线程 start/stop 可干净启停
    now_m[0] = 130.0
    assert keepalive.pulse_if_due() is True
    assert beats[-1]["activity"] == "idle"
    assert keepalive.pulse_if_due() is False
    keepalive.start()
    keepalive.stop()
    assert keepalive._thread is None

    # 非法 bool/非正参数 fail-fast（Audit Medium-3）
    transport, streams = MemoryTransport(), StreamConfig()
    gw = MarketGateway(transport, streams, lambda symbols: {})
    with pytest.raises(ValueError):
        gw.check_limits_step(lambda s: {}, date(2026, 12, 10), batch=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gw.check_limits_step(lambda s: {}, date(2026, 12, 10), sub_batch=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gw.check_limits_step(lambda s: {}, date(2026, 12, 10), time_budget_s=float("nan"))

    # 短活动（未发过 event）退出时不额外刷 idle 心跳（Audit R4 M1）
    with keepalive.activity("limit_check", expected_interval_s=30.0, phase="off_hours"):
        pass
    assert keepalive.pulse_if_due() is False

    # Audit R5/R6 High-1: closing idle transient error preserves retry AND retains original exit `at`
    flaky_calls: list[dict] = []
    fail_once = [True]

    def flaky_beat(**kw):
        act = str(kw.get("activity"))
        if act == "idle" and fail_once[0]:
            fail_once[0] = False
            raise OSError("transient redis timeout")
        flaky_calls.append(dict(kw))

    now_f = [100.0]
    exit_wall = datetime(2026, 12, 10, 8, 58, 0)
    wall_f = [exit_wall]
    ka_f = mod.MarketHeartbeatKeepalive(
        flaky_beat, max_keepalive_s=30.0, poll_interval_s=0.05,
        monotonic=lambda: now_f[0], now=lambda: wall_f[0],
    )
    with ka_f.activity("limit_check", expected_interval_s=1.0, phase="prepare"):
        now_f[0] = 102.0
        assert ka_f.pulse_if_due() is True
    with pytest.raises(OSError, match="transient"):
        ka_f.pulse_if_due()
    # Even if Redis recovers 181s later, retried closing idle MUST keep original exit_wall `at`
    wall_f[0] = datetime(2026, 12, 10, 9, 1, 1)
    assert ka_f.pulse_if_due() is True
    assert [c["activity"] for c in flaky_calls] == ["event", "idle"]
    assert flaky_calls[-1]["at"] == exit_wall
    assert ka_f.pulse_if_due() is False

    # Audit R2/R3/R4 High-1: single-writer non-blocking exit + delayed event A followed immediately
    # by new activity B still flushes closing idle before B's keepalive so old event never sticks.
    import threading
    import time as _time

    entered_beat = threading.Event()
    release_beat = threading.Event()
    written_activities: list[str] = []

    def slow_beat(**kw):
        if kw.get("activity") == "event":
            entered_beat.set()
            release_beat.wait(timeout=2.0)
        written_activities.append(str(kw.get("activity")))

    now_slow = [100.0]
    ka_slow = mod.MarketHeartbeatKeepalive(
        slow_beat, max_keepalive_s=30.0, poll_interval_s=0.01,
        monotonic=lambda: now_slow[0], now=lambda: datetime(2026, 12, 10, 8, 58, 0),
    )
    ka_slow.start()
    try:
        with ka_slow.activity("limit_check", expected_interval_s=1.0, phase="prepare"):
            now_slow[0] = 102.0
            assert entered_beat.wait(timeout=1.0)
            t0 = _time.monotonic()
        exit_elapsed = _time.monotonic() - t0
        assert exit_elapsed < 0.2
        # Immediately enter back-to-back activity B while activity A's slow event is still in flight
        with ka_slow.activity("limit_check", expected_interval_s=10.0, phase="prepare"):
            release_beat.set()
            deadline = _time.monotonic() + 1.0
            while _time.monotonic() < deadline and (not written_activities or written_activities[-1] != "idle"):
                _time.sleep(0.01)
            assert written_activities == ["event", "idle"]
    finally:
        release_beat.set()
        ka_slow.stop()

    # Audit R2 High-2 & R3 Low-1: kill_review._heartbeat rejects event at exact >= event_timeout_s boundary
    from datetime import timedelta, timezone
    from qsys.live.kill_review import _heartbeat
    from qsys.live.messages import Heartbeat

    sh = timezone(timedelta(hours=8))
    now_dt = datetime(2026, 12, 10, 9, 1, 0, tzinfo=sh)  # exact 180.0s boundary
    timed_out_beat = Heartbeat(
        source="market",
        at=datetime(2026, 12, 10, 9, 0, 59, tzinfo=sh),
        expected_interval_s=5.0,
        phase="prepare",
        activity="event",
        event_key="limit_check",
        event_started_at=datetime(2026, 12, 10, 8, 58, 0, tzinfo=sh),
        event_timeout_s=180.0,
        event_timed_out=False,
    )
    res = _heartbeat("link.market_heartbeat", "行情心跳", timed_out_beat, True, now_dt)
    assert res.state == "fail" and "超过上限" in res.detail
