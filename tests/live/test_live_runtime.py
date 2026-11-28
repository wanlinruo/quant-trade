from datetime import date, datetime, time, timedelta

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.data.cutover import FacadeMode
from qsys.live.config import StreamConfig
from qsys.live.config import RiskConfig
from qsys.live.messages import AccountSnapshot, Heartbeat, MarketQuote
from qsys.live.runtime import LivePreflightError, LiveRuntime
from qsys.live.shadow_broker import ShadowBroker
from qsys.live.store import LiveStore
from qsys.live.transport import MemoryTransport


SOURCE = """
from qsys.strategy.base import Strategy
class Demo(Strategy):
    def on_session_start(self, ctx):
        ctx.state['starts'] = ctx.state.get('starts', 0) + 1
"""


class Quotes:
    def request(self, symbols):
        now = datetime.now()
        return {s: MarketQuote(symbol=s, at=now, price=10, open=10, high=10,
                               low=10, prev_close=10, bid1=9.99, ask1=10.01)
                for s in symbols}


def _runtime_with_store(warehouse, tmp_path):
    strategy = tmp_path / "strategy.py"
    strategy.write_text(SOURCE, encoding="utf-8")
    streams = StreamConfig()
    transport = MemoryTransport()
    now = datetime.now()
    transport.set_key(
        streams.account,
        AccountSnapshot(
            at=now, cash=100_000.0, total_asset=100_000.0, positions={}
        ).model_dump_json(),
    )
    for source in ("agent", "market"):
        transport.set_key(
            f"{streams.heartbeat}:{source}",
            Heartbeat(source=source, at=now).model_dump_json(),
        )
    store = LiveStore(tmp_path / "live.sqlite3")
    runtime = LiveRuntime(
        strategy,
        warehouse.root,
        AShareCalendar([date.today()]),
        Quotes(),
        transport,
        streams,
        store,
        local_kill_path=tmp_path / "K",
    )
    return runtime, store


def test_live_runtime_executes_event_once_and_recovers(warehouse, tmp_path):
    strategy = tmp_path / "strategy.py"
    strategy.write_text(SOURCE, encoding="utf-8")
    streams = StreamConfig()
    transport = MemoryTransport()
    now = datetime.now()
    transport.set_key(streams.account, AccountSnapshot(
        at=now, cash=100_000.0, total_asset=100_000.0, positions={}
    ).model_dump_json())
    for source in ("agent", "market"):
        transport.set_key(
            f"{streams.heartbeat}:{source}",
            Heartbeat(source=source, at=now).model_dump_json(),
        )
    runtime = LiveRuntime(
        strategy, warehouse.root, AShareCalendar([date.today()]), Quotes(),
        transport, streams, LiveStore(tmp_path / "live.sqlite3"),
        local_kill_path=tmp_path / "K",
    )
    moment = datetime.combine(date.today(), time(9, 15, 10))
    runtime.tick(moment)
    runtime.tick(moment)
    _, state, _, _ = runtime.store.load()
    assert state["starts"] == 1
    assert runtime.journal.sessions() == [date.today()]


def test_each_event_discards_the_previous_protected_price_quote(warehouse, tmp_path):
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime._latest_quotes["600036.SH"] = MarketQuote(
        symbol="600036.SH", at=datetime.now(), price=10, open=10, high=10,
        low=10, prev_close=10, bid1=9.99, ask1=10.01,
    )

    runtime.tick(datetime.combine(date.today(), time(9, 15, 10)))

    assert runtime._latest_quotes == {}


def test_after_session_end_does_not_request_qmt_quotes(warehouse, tmp_path, monkeypatch):
    """收盘后 QMT 停发行情不能被 live-core 误判为连续故障（#741）。"""
    from unittest.mock import Mock

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    refresh = Mock()
    monkeypatch.setattr(runtime, "_refresh_quotes", refresh)

    runtime.tick(datetime.combine(date.today(), time(16, 0)))

    refresh.assert_not_called()


def test_session_end_report_failure_does_not_retry_close_side_effects(warehouse, tmp_path, monkeypatch):
    """日报告警契约故障不能让收盘事件重复撤单/对账并触发熔断。"""
    from qsys.ops.alerts import AlertBus

    runtime, store = _runtime_with_store(warehouse, tmp_path)
    runtime.alerts = AlertBus([], source="test")
    monkeypatch.setattr(runtime, "_remote_account", lambda: AccountSnapshot(
        at=datetime.now(), cash=runtime.portfolio.cash, total_asset=runtime.portfolio.cash,
        positions={}, active_order_count=0,
    ))
    runtime.tick(datetime.combine(date.today(), time(15, 30)))

    row = [r for r in store.strategy_runs(date.today()) if r["phase"] == "session_end"][-1]
    assert row["error"] == ""
    assert runtime.kill_switch.is_engaged() is False


def test_live_runtime_honors_explicit_canonical_facade(
    warehouse, tmp_path, monkeypatch
):
    monkeypatch.setenv("QSYS_MARKET_DATA_FACADE", "canonical")
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    assert runtime.feed._market_data.config.mode is FacadeMode.CANONICAL


def _oversized(warehouse, tmp_path, name, risk):
    strategy = tmp_path / "strategy.py"
    strategy.write_text(SOURCE, encoding="utf-8")
    streams = StreamConfig()
    transport = MemoryTransport()
    now = datetime.now()
    transport.set_key(streams.account, AccountSnapshot(
        at=now, cash=100_001.0, total_asset=100_001.0, positions={}
    ).model_dump_json())
    return LiveRuntime(
        strategy, warehouse.root, AShareCalendar([date.today()]), Quotes(),
        transport, streams, LiveStore(tmp_path / name),
        local_kill_path=tmp_path / "K", risk=risk,
    )


def test_an_account_cap_is_enforced_when_one_is_configured(warehouse, tmp_path):
    import pytest

    with pytest.raises(LivePreflightError, match="超过首期上限"):
        _oversized(warehouse, tmp_path, "too-large.sqlite3",
                   RiskConfig(max_account_asset=100_000.0))


def test_no_account_cap_by_default(warehouse, tmp_path):
    """账户总资产默认不设上限：卡住敞口的是 enabled_capital，不是账户大小。

    账户会因为转入资金、创业板资产门槛、日后盈利自然长大，拿它当闸门只会误伤
    （2026-09-28 维护者为创业板权限转入 5 万，门禁立刻因超 10 万而失败）。
    """
    runtime = _oversized(warehouse, tmp_path, "uncapped.sqlite3", RiskConfig())

    assert runtime.enabled_capital == 10_000.0   # 敞口仍被启用资金卡住


def test_shadow_runtime_uses_separate_broker_and_kill_key(warehouse, tmp_path):
    strategy = tmp_path / "strategy.py"
    strategy.write_text(SOURCE, encoding="utf-8")
    streams = StreamConfig()
    transport = MemoryTransport()
    now = datetime.now()
    transport.set_key(streams.account, AccountSnapshot(
        at=now, cash=10_000.0, total_asset=10_000.0, positions={}
    ).model_dump_json())

    runtime = LiveRuntime(
        strategy, warehouse.root, AShareCalendar([date.today()]), Quotes(),
        transport, streams, LiveStore(tmp_path / "shadow.sqlite3"),
        local_kill_path=tmp_path / "SHADOW_KILL", shadow=True,
    )

    assert isinstance(runtime.broker, ShadowBroker)
    runtime.kill_switch.engage("test")
    assert transport.get_key("shadow:control:kill") is not None
    assert transport.get_key("control:kill") is None
    assert transport.all_messages(streams.orders) == []


def test_every_event_leaves_a_run_row_even_with_no_orders(warehouse, tmp_path):
    runtime, store = _runtime_with_store(warehouse, tmp_path)
    moment = datetime.combine(date.today(), time(9, 15, 10))

    runtime.tick(moment)

    rows = store.strategy_runs(moment.date())
    assert [row["phase"] for row in rows] == ["session_start"]
    assert rows[0]["orders"] == 0 and rows[0]["summary"]
    assert rows[0]["duration_ms"] >= 0


def test_a_failing_recorder_never_breaks_the_event(
    warehouse, tmp_path, monkeypatch
):
    runtime, store = _runtime_with_store(warehouse, tmp_path)

    def boom(record):
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(store, "record_run", boom)
    moment = datetime.combine(date.today(), time(9, 15, 10))

    runtime.tick(moment)

    _, state, _, _ = store.load()
    assert state["starts"] == 1
    assert store.strategy_runs(moment.date()) == []


def test_a_failing_strategy_still_leaves_an_error_row(
    warehouse, tmp_path, monkeypatch
):
    runtime, store = _runtime_with_store(warehouse, tmp_path)

    def boom(ctx):
        raise RuntimeError("策略坏了")

    monkeypatch.setattr(runtime.strategy, "on_session_start", boom)
    moment = datetime.combine(date.today(), time(9, 15, 10))

    with pytest.raises(RuntimeError, match="策略坏了"):
        runtime.tick(moment)

    rows = store.strategy_runs(moment.date())
    assert len(rows) == 1
    assert rows[0]["error"] == "策略坏了"
    assert rows[0]["summary"] == "事件失败：策略坏了"


def test_failed_event_stays_visible_when_retry_window_expires(
    warehouse, tmp_path, monkeypatch
):
    import sqlite3

    runtime, store = _runtime_with_store(warehouse, tmp_path)
    runtime.schedule.checkpoint("10:30")

    def boom(ctx, at):
        raise RuntimeError("行情响应积压")

    monkeypatch.setattr(runtime.strategy, "on_checkpoint", boom)
    day = date.today()
    with pytest.raises(RuntimeError, match="行情响应积压"):
        runtime.tick(datetime.combine(day, time(10, 30, 1)))
    runtime.tick(datetime.combine(day, time(10, 32, 2)))   # 超过 120 秒宽限

    with sqlite3.connect(store.path) as con:
        row = con.execute(
            "SELECT status,detail FROM live_events WHERE phase='checkpoint'"
        ).fetchone()
    assert row[0] == "failed" and "行情响应积压" in row[1]
    run = store.strategy_runs(day)[-1]
    assert run["error"] == "行情响应积压"


def test_retried_event_notifies_only_on_the_first_failure(
    warehouse, tmp_path, monkeypatch
):
    from qsys.ops.alerts import AlertBus, RecordingAlertSink
    from qsys.ops.notify import StrategyNotifier

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.schedule.checkpoint("10:30")
    sink = RecordingAlertSink()
    runtime.alerts = AlertBus([sink], source="test")
    runtime.notifier = StrategyNotifier(runtime.alerts, "实盘")

    def boom(ctx, at):
        raise RuntimeError("行情响应积压")

    monkeypatch.setattr(runtime.strategy, "on_checkpoint", boom)
    day = date.today()
    for second in (1, 3, 5):
        with pytest.raises(RuntimeError, match="行情响应积压"):
            runtime.tick(datetime.combine(day, time(10, 30, second)))

    assert len(sink.events) == 1
    assert sink.events[0].title == "实盘｜checkpoint 出错"


def test_an_expired_event_leaves_a_run_row(warehouse, tmp_path):
    runtime, store = _runtime_with_store(warehouse, tmp_path)
    runtime.schedule.checkpoint("10:30")
    moment = datetime.combine(date.today(), time(10, 32, 1))

    runtime.tick(moment)

    rows = store.strategy_runs(moment.date())
    assert [row["phase"] for row in rows] == ["session_start", "checkpoint"]
    assert rows[1]["note"] == "事件已过期，未补跑"


def test_a_transient_quote_timeout_is_retried_inside_the_grace_window(
    warehouse, tmp_path, monkeypatch
):
    """2026-09-21：影子核心在 09:30 请求行情超时，30 秒宽限期内没能重试，

    当天的竞价事件被判过期跳过。宽限期放宽到 120 秒后，同一事件要能重试成功。
    """
    from qsys.paper.quotes import QuoteTimeout

    runtime, store = _runtime_with_store(warehouse, tmp_path)
    runtime.schedule.checkpoint("10:30")
    calls = []

    def flaky(ctx, at):
        calls.append(at)
        if len(calls) == 1:
            raise QuoteTimeout("QMT 行情请求超时（41 个标的）")

    monkeypatch.setattr(runtime.strategy, "on_checkpoint", flaky)
    day = date.today()
    with pytest.raises(QuoteTimeout):
        runtime.tick(datetime.combine(day, time(10, 30, 6)))
    runtime.tick(datetime.combine(day, time(10, 30, 36)))

    assert len(calls) == 2
    rows = [r for r in store.strategy_runs(day) if r["phase"] == "checkpoint"]
    assert rows[-1]["error"] == ""


def test_event_longer_than_heartbeat_threshold_but_within_sla_stays_healthy(
    warehouse, tmp_path, monkeypatch
):
    from qsys.live.heartbeat import CoreHeartbeatPublisher

    runtime, store = _runtime_with_store(warehouse, tmp_path)
    elapsed = [0.0]
    runtime.heartbeats = CoreHeartbeatPublisher(
        runtime.transport, prefix=runtime.streams.heartbeat,
        event_timeout_s=runtime.EVENT_TIMEOUT_SECONDS,
        monotonic=lambda: elapsed[0], on_event_timeout=runtime._on_event_timeout,
    )

    def slow_but_legal(ctx):
        elapsed[0] = 20.0

    monkeypatch.setattr(runtime.strategy, "on_session_start", slow_but_legal)
    # Warehouse/strategy construction can exceed the production five-second
    # account freshness boundary on a small test node.  Refresh the fake input
    # immediately before the event; never weaken the runtime threshold.
    runtime.transport.set_key(
        runtime.streams.account,
        AccountSnapshot(
            at=datetime.now(), cash=runtime.portfolio.cash,
            total_asset=runtime.portfolio.cash, positions={},
        ).model_dump_json(),
    )
    runtime.tick(datetime.combine(date.today(), time(9, 15, 10)))

    assert runtime.kill_switch.is_engaged() is False
    assert store.strategy_runs(date.today())[-1]["error"] == ""


def test_event_exceeding_sla_engages_kill_and_is_not_committed(
    warehouse, tmp_path, monkeypatch
):
    from qsys.live.heartbeat import CoreHeartbeatPublisher

    runtime, store = _runtime_with_store(warehouse, tmp_path)
    elapsed = [0.0]
    runtime.heartbeats = CoreHeartbeatPublisher(
        runtime.transport, prefix=runtime.streams.heartbeat,
        event_timeout_s=runtime.EVENT_TIMEOUT_SECONDS,
        monotonic=lambda: elapsed[0], on_event_timeout=runtime._on_event_timeout,
    )

    def stuck(ctx):
        elapsed[0] = 31.0

    monkeypatch.setattr(runtime.strategy, "on_session_start", stuck)
    runtime.transport.set_key(
        runtime.streams.account,
        AccountSnapshot(
            at=datetime.now(), cash=runtime.portfolio.cash,
            total_asset=runtime.portfolio.cash, positions={},
        ).model_dump_json(),
    )
    with pytest.raises(LivePreflightError, match="策略事件超过 30s SLA"):
        runtime.tick(datetime.combine(date.today(), time(9, 15, 10)))

    assert runtime.kill_switch.is_engaged() is True
    assert "策略事件超过" in store.strategy_runs(date.today())[-1]["error"]


# ---- 对账不一致：实盘停机，影子只告警（2026-09-28）----

def _drifted(streams, cash=100_000.0):
    """券商账户里多出核心不知道的东西——维护者转账或买逆回购就会这样。"""
    from qsys.live.messages import PositionSnapshot

    return AccountSnapshot(
        at=datetime.now(), cash=cash, total_asset=cash + 5000.0,
        positions={"600036.SH": PositionSnapshot(
            total_qty=500, available_qty=500, avg_cost=10.0)},
    )


def test_a_drifted_account_halts_the_live_core(warehouse, tmp_path):
    """实盘核心是账户的唯一写入方，多出持仓就说明出事了，必须停。"""
    import pytest

    runtime, _ = _runtime_with_store(warehouse, tmp_path)

    with pytest.raises(LivePreflightError, match="INCONSISTENT"):
        runtime._assert_reconciled(_drifted(runtime.streams))

    assert runtime.kill_switch.is_engaged() is True


def test_a_drifted_account_only_warns_the_shadow_core(warehouse, tmp_path):
    """影子盘一张单都发不出去，而那个账户维护者自己还要用——停机是过度反应。

    2026-09-28 维护者转入 5 万并买了 7 天国债逆回购，影子核心当场停机，
    白丢一整天观察期。
    """
    strategy = tmp_path / "strategy.py"
    strategy.write_text(SOURCE, encoding="utf-8")
    streams = StreamConfig()
    transport = MemoryTransport()
    now = datetime.now()
    transport.set_key(streams.account, AccountSnapshot(
        at=now, cash=10_000.0, total_asset=10_000.0, positions={}
    ).model_dump_json())
    for source in ("agent", "market"):
        transport.set_key(f"{streams.heartbeat}:{source}",
                          Heartbeat(source=source, at=now).model_dump_json())
    runtime = LiveRuntime(
        strategy, warehouse.root, AShareCalendar([date.today()]), Quotes(),
        transport, streams, LiveStore(tmp_path / "shadow-drift.sqlite3"),
        local_kill_path=tmp_path / "SHADOW_KILL", shadow=True,
    )

    runtime._assert_reconciled(_drifted(streams))   # 不抛

    assert runtime.kill_switch.is_engaged() is False


def test_a_standing_difference_is_recorded_once_not_every_tick(warehouse, tmp_path):
    """2026-09-29：一个持续存在的差异写进 10,383 条对账记录（每 2 秒一条）。

    台账要的是「什么时候坏的、什么时候好的」，不是每次尝试都记一行——
    既撑爆仓库，又让 B4.arrival 永远红着；告警同理，同一句推一整天就没人看了。
    """
    from qsys.ops.alerts import AlertBus, RecordingAlertSink

    strategy = tmp_path / "strategy.py"
    strategy.write_text(SOURCE, encoding="utf-8")
    streams = StreamConfig()
    transport = MemoryTransport()
    now = datetime.now()
    transport.set_key(streams.account, AccountSnapshot(
        at=now, cash=10_000.0, total_asset=10_000.0, positions={}
    ).model_dump_json())
    for source in ("agent", "market"):
        transport.set_key(f"{streams.heartbeat}:{source}",
                          Heartbeat(source=source, at=now).model_dump_json())
    sink = RecordingAlertSink()
    runtime = LiveRuntime(
        strategy, warehouse.root, AShareCalendar([date.today()]), Quotes(),
        transport, streams, LiveStore(tmp_path / "dedup.sqlite3"),
        local_kill_path=tmp_path / "SHADOW_KILL", shadow=True,
        alerts=AlertBus([sink], source="test"),
    )

    drift = _drifted(streams)
    for _ in range(50):
        runtime._assert_reconciled(drift)

    assert len(sink.events) == 1


def test_the_recovery_is_recorded_too(warehouse, tmp_path):
    """只报变化，不等于坏了就沉默——好了也要说一声。"""
    from qsys.ops.alerts import AlertBus, RecordingAlertSink

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    sink = RecordingAlertSink()
    runtime.alerts = AlertBus([sink], source="test")
    runtime.shadow = True

    drift = _drifted(runtime.streams)
    runtime._assert_reconciled(drift)
    runtime._assert_reconciled(drift)          # 同样的差异，不再重复
    matching = AccountSnapshot(at=datetime.now(), cash=runtime.portfolio.cash,
                               total_asset=runtime.portfolio.cash, positions={})
    runtime._assert_reconciled(matching)       # 恢复一致

    assert len(sink.events) == 1               # 只有那次变坏；恢复走 journal 不告警


def test_the_live_core_keeps_refusing_on_every_attempt(warehouse, tmp_path):
    """去重只针对留痕与告警。实盘每次都必须挡住，不能第二次就放行。"""
    import pytest

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    drift = _drifted(runtime.streams)

    for _ in range(3):
        with pytest.raises(LivePreflightError, match="INCONSISTENT"):
            runtime._assert_reconciled(drift)


# ---- 对账留痕要带运行模式（#134，2026-10-06）----

def test_the_shadow_core_records_its_mode_in_the_ledger(warehouse, tmp_path):
    """质检要按模式分级，台账就得说清这条是谁写的。

    不写模式，影子盘的正当漂移会被 B4.arrival 当成阻断违规——生产 2026-09-28
    起每天一条假阻断就是这么来的。
    """
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.shadow = True

    runtime._assert_reconciled(_drifted(runtime.streams))

    # 构造 runtime 时已经记过一条一致的 live 行，这里要看的是刚写的那条
    row = runtime.journal.reconciliations(date.today()).tail(1).row(0, named=True)
    assert row["mode"] == "shadow"


def test_the_live_core_records_its_mode_in_the_ledger(warehouse, tmp_path):
    """实盘那条必须认得出来，否则分级会把它一起放过。"""
    import pytest

    runtime, _ = _runtime_with_store(warehouse, tmp_path)

    with pytest.raises(LivePreflightError):
        runtime._assert_reconciled(_drifted(runtime.streams))

    row = runtime.journal.reconciliations(date.today()).tail(1).row(0, named=True)
    assert row["mode"] == "live"


def test_the_shadow_core_records_a_cash_gap_but_does_not_call_it_inconsistent(
    warehouse, tmp_path
):
    """影子盘的账户不是核心独占的，现金会因为正当原因一直动：维护者转账、
    国债逆回购的利息、逆回购到期回款。把这些算进「不一致」，红灯就永远不灭——
    2026-09-28 转入 5 万那次是转账，10-13 逆回购到期还会再来一次（利息约 29 元，
    超过 10 元容差）。

    所以影子模式只比持仓；现金差照样记进台账与明细，但不参与判定。
    """
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.shadow = True
    richer = AccountSnapshot(
        at=datetime.now(), cash=runtime.portfolio.cash + 29.0,
        total_asset=runtime.portfolio.cash + 29.0, positions={},
    )

    runtime._assert_reconciled(richer)

    row = runtime.journal.reconciliations(date.today()).tail(1).row(0, named=True)
    assert row["is_consistent"] is True
    assert row["cash_diff"] == pytest.approx(29.0)
    assert "不参与判定" in row["detail"]


# ---- live_recon 只在交易日写入（#142，维护者 2026-10-20 裁决）----

def _non_trading_today():
    """今天在日历覆盖范围内，但不是交易日（前后各一个交易日）。"""
    today = date.today()
    return AShareCalendar([today - timedelta(days=1), today + timedelta(days=1)])


def _recon_rows(runtime):
    return runtime.journal.reconciliations(date.today()).height


def test_non_trading_day_reconcile_writes_no_ledger_row(warehouse, tmp_path):
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.calendar = _non_trading_today()
    before = _recon_rows(runtime)
    matching = AccountSnapshot(at=datetime.now(), cash=runtime.portfolio.cash,
                               total_asset=runtime.portfolio.cash, positions={})
    runtime._assert_reconciled(matching)
    runtime.shadow = True
    runtime._assert_reconciled(_drifted(runtime.streams))
    assert _recon_rows(runtime) == before


def test_non_trading_day_live_drift_still_halts_without_ledger_row(warehouse, tmp_path):
    """休市日不写台账，但实盘对不上照样停机——安全判定不随台账口径变化。"""
    import pytest

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.calendar = _non_trading_today()
    before = _recon_rows(runtime)
    with pytest.raises(LivePreflightError, match="INCONSISTENT"):
        runtime._assert_reconciled(_drifted(runtime.streams))
    assert runtime.kill_switch.is_engaged() is True
    assert _recon_rows(runtime) == before


def test_uncovered_calendar_writes_no_row_and_does_not_invent_a_session(warehouse, tmp_path):
    """日历未覆盖今天：不能判定为交易日，就不写；不按星期几或有无行情推断。"""
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.calendar = AShareCalendar([date.today() - timedelta(days=3)])
    before = _recon_rows(runtime)
    matching = AccountSnapshot(at=datetime.now(), cash=runtime.portfolio.cash,
                               total_asset=runtime.portfolio.cash, positions={})
    runtime._assert_reconciled(matching)
    assert _recon_rows(runtime) == before


def test_trading_day_still_records_each_change(warehouse, tmp_path):
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.shadow = True
    before = _recon_rows(runtime)
    runtime._assert_reconciled(_drifted(runtime.streams))
    assert _recon_rows(runtime) == before + 1


def test_first_trading_day_after_holiday_records_even_if_result_unchanged(warehouse, tmp_path):
    """休市日不写台账，不能顺带把交易日的第一条也去重掉：
    指纹要包含“是否写台账”，从休市日切到交易日算变化。"""
    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.shadow = True
    drift = _drifted(runtime.streams)
    runtime.calendar = _non_trading_today()
    before = _recon_rows(runtime)
    runtime._assert_reconciled(drift)          # 休市日：不写
    assert _recon_rows(runtime) == before
    runtime.calendar = AShareCalendar([date.today()])
    runtime._assert_reconciled(drift)          # 同样的差异，交易日第一次：要写
    runtime._assert_reconciled(drift)          # 之后照常去重
    assert _recon_rows(runtime) == before + 1


class _Limits:
    def __init__(self, table):
        self.table, self.days = table, []

    def on(self, day):
        self.days.append(day)
        return self.table


def test_constraint_context_takes_direct_limits_and_passes_the_pipeline(
    warehouse, tmp_path
):
    # 11-17 实盘竞价首笔下单：上下文仍传已删除的 prev_close，三连异常熔断（#670）。
    from qsys.markets.ashare import ashare_pre_trade_pipeline
    from qsys.core.trading import OrderIntent, OrderType, Side
    from qsys.core.types import Symbol

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    moment = datetime.combine(date.today(), time(9, 25, 10))
    runtime.clock.set(moment)
    runtime._limits = _Limits({"600036.SH": (11.0, 9.0)})
    intent = OrderIntent(Symbol.parse("600036.SH"), Side.BUY, 100, OrderType.LIMIT, 10.0)

    ctx = runtime._constraint_context(intent)

    assert (ctx.limit_up, ctx.limit_down) == (11.0, 9.0)
    assert runtime._limits.days == [moment.date()]
    assert ashare_pre_trade_pipeline().apply(intent, ctx).allowed_qty == 100


def test_constraint_context_without_direct_limit_leaves_limits_empty(warehouse, tmp_path):
    from qsys.core.trading import OrderIntent, OrderType, Side
    from qsys.core.types import Symbol

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime._limits = _Limits({})
    buy = OrderIntent(Symbol.parse("600036.SH"), Side.BUY, 100, OrderType.LIMIT, 10.0)

    ctx = runtime._constraint_context(buy)

    assert (ctx.limit_up, ctx.limit_down) == (None, None)


def test_a_live_buy_reaches_the_intent_stream(warehouse, tmp_path):
    # 实盘下单路径此前没有任何测试经过 broker.submit（#670）。
    from qsys.core.trading import Order, OrderType, Side
    from qsys.core.types import Symbol

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    moment = datetime.combine(date.today(), time(9, 31))
    runtime.clock.set(moment)
    runtime._limits = _Limits({"600036.SH": (11.0, 9.0)})
    order = Order("q-e2e-1", Symbol.parse("600036.SH"), Side.BUY, 100,
                  OrderType.LIMIT, 10.0, moment)

    runtime.broker.submit(order)

    assert runtime.broker.remaining("q-e2e-1") == 100
    sent = runtime.transport.all_messages(runtime.streams.orders)
    assert len(sent) == 1
    assert "q-e2e-1" in str(sent[0])


# ---- #746：两阶段定价、逐笔落库、重试去重、过期买入隔离 ----

class _Api:
    def __init__(self, intents):
        self.intents = list(intents)

    def drain(self):
        out, self.intents = self.intents, []
        return out


class _Broker:
    def __init__(self, fail_on=None):
        self.sent, self.fail_on = [], fail_on

    def submit(self, order):
        if self.fail_on is not None and len(self.sent) == self.fail_on:
            raise RuntimeError("redis timeout while sending")
        self.sent.append(order)

    def remaining(self, order_id):
        return next((o.qty for o in self.sent if o.order_id == order_id), 0)

    def pending(self):
        return list(self.sent)


def _quote(symbol, age):
    at = datetime.now() - timedelta(seconds=age)
    return MarketQuote(symbol=symbol, at=at, price=10, open=10, high=10, low=10,
                       prev_close=10, bid1=9.99, ask1=10.01)


def _flush_setup(warehouse, tmp_path, ages, *, graded=False, fail_on=None):
    runtime, store = _runtime_with_store(warehouse, tmp_path)
    runtime.graded_fuse = graded
    runtime.broker = _Broker(fail_on)
    runtime._limits = _Limits({s: (11.0, 9.0) for s in ages})
    runtime._latest_quotes.update({s: _quote(s, age) for s, age in ages.items()})
    return runtime, store


def _intent(symbol, side, qty=100):
    from qsys.core.trading import OrderIntent, OrderType, Side
    from qsys.core.types import Symbol

    # 限价放在保护价之外，不改变保护价
    limit = 11.0 if side == "buy" else 9.0
    return OrderIntent(Symbol.parse(symbol), Side(side), qty, OrderType.LIMIT, limit)


MOMENT = datetime.combine(date.today(), time(11, 25))
KEY = f"{date.today()}:checkpoint:11:25:00"


def test_one_stale_quote_submits_nothing_in_the_batch(warehouse, tmp_path):
    # 11-27 11:25：第一笔卖单已发出后第二笔行情过期，事件重试又发第一笔
    from qsys.live.pricing import QuoteError

    runtime, store = _flush_setup(warehouse, tmp_path, {"002275.SZ": 0, "300290.SZ": 10})
    api = _Api([_intent("002275.SZ", "sell"), _intent("300290.SZ", "sell")])
    with pytest.raises(QuoteError, match="STALE_QUOTE"):
        runtime._flush(api, KEY, MOMENT)
    assert runtime.broker.sent == []
    assert store.event_order_counts(KEY) == {}


def test_orders_sent_before_a_submit_failure_are_recorded(warehouse, tmp_path):
    runtime, store = _flush_setup(
        warehouse, tmp_path, {"002275.SZ": 0, "300290.SZ": 0}, fail_on=1)
    api = _Api([_intent("002275.SZ", "sell"), _intent("300290.SZ", "sell")])
    with pytest.raises(RuntimeError, match="redis timeout"):
        runtime._flush(api, KEY, MOMENT)
    assert store.event_order_counts(KEY) == {("002275.SZ", "sell"): 1}


def test_a_retried_event_does_not_resubmit_what_it_already_sent(warehouse, tmp_path):
    runtime, store = _flush_setup(
        warehouse, tmp_path, {"002275.SZ": 0, "300290.SZ": 0}, fail_on=1)
    with pytest.raises(RuntimeError):
        runtime._flush(_Api([_intent("002275.SZ", "sell"), _intent("300290.SZ", "sell")]),
                       KEY, MOMENT)
    runtime.broker.fail_on = None
    sent = runtime._flush(
        _Api([_intent("002275.SZ", "sell"), _intent("300290.SZ", "sell")]), KEY, MOMENT)
    assert sent == 1
    assert [str(o.symbol) for o in runtime.broker.sent] == ["002275.SZ", "300290.SZ"]


def test_retry_dedup_matches_symbol_and_side_not_quantity(warehouse, tmp_path):
    # 买入数量随价格重算；同一事件同一标的同方向已发过就不再发
    runtime, store = _flush_setup(warehouse, tmp_path, {"600036.SH": 0})
    runtime._flush(_Api([_intent("600036.SH", "buy", 200)]), KEY, MOMENT)
    assert runtime._flush(_Api([_intent("600036.SH", "buy", 100)]), KEY, MOMENT) == 0
    # 同一事件内两笔同向委托（分批）各自计数
    other = f"{date.today()}:checkpoint:14:00:00"
    runtime._flush(_Api([_intent("600036.SH", "sell")]), other, MOMENT)
    assert runtime._flush(
        _Api([_intent("600036.SH", "sell"), _intent("600036.SH", "sell")]), other, MOMENT) == 1


def test_graded_fuse_isolates_a_stale_buy_and_keeps_fresh_buys(warehouse, tmp_path):
    runtime, store = _flush_setup(
        warehouse, tmp_path, {"600036.SH": 0, "000001.SZ": 10}, graded=True)
    sent = runtime._flush(
        _Api([_intent("000001.SZ", "buy"), _intent("600036.SH", "buy")]), KEY, MOMENT)
    assert sent == 1
    assert [str(o.symbol) for o in runtime.broker.sent] == ["600036.SH"]


def test_graded_fuse_sends_fresh_sells_and_retries_only_the_stale_one(warehouse, tmp_path):
    from qsys.live.pricing import QuoteError

    runtime, store = _flush_setup(
        warehouse, tmp_path, {"002275.SZ": 0, "300290.SZ": 10}, graded=True)
    intents = lambda: [_intent("002275.SZ", "sell"), _intent("300290.SZ", "sell")]
    with pytest.raises(QuoteError, match="STALE_QUOTE"):
        runtime._flush(_Api(intents()), KEY, MOMENT)
    assert [str(o.symbol) for o in runtime.broker.sent] == ["002275.SZ"]
    runtime._latest_quotes["300290.SZ"] = _quote("300290.SZ", 0)
    assert runtime._flush(_Api(intents()), KEY, MOMENT) == 1
    assert [str(o.symbol) for o in runtime.broker.sent] == ["002275.SZ", "300290.SZ"]


def test_without_graded_fuse_a_stale_buy_still_fails_the_event(warehouse, tmp_path):
    from qsys.live.pricing import QuoteError

    runtime, _ = _flush_setup(warehouse, tmp_path, {"600036.SH": 0, "000001.SZ": 10})
    with pytest.raises(QuoteError):
        runtime._flush(
            _Api([_intent("600036.SH", "buy"), _intent("000001.SZ", "buy")]), KEY, MOMENT)
    assert runtime.broker.sent == []


def test_non_stale_quote_errors_are_never_isolated(warehouse, tmp_path):
    from qsys.live.pricing import QuoteError

    runtime, _ = _flush_setup(warehouse, tmp_path, {"600036.SH": 0}, graded=True)
    runtime._limits = _Limits({})  # 缺直取涨跌停价：NO_PRICE_LIMIT
    with pytest.raises(QuoteError, match="NO_PRICE_LIMIT"):
        runtime._flush(_Api([_intent("600036.SH", "buy")]), KEY, MOMENT)


# ---- #745 时间链证据与隔离告警 ----

class _TimedMarket:
    def __init__(self, lag):
        self.lag = lag

    def get(self, symbols):
        received = datetime.now() - timedelta(seconds=self.lag)
        return {s: MarketQuote(symbol=s, at=received, received_at=received, price=10, open=10,
                               high=10, low=10, prev_close=10, bid1=9.99, ask1=10.01)
                for s in symbols}


def test_quote_requests_record_the_time_chain(warehouse, tmp_path):
    from qsys.core.types import Symbol

    runtime, _ = _runtime_with_store(warehouse, tmp_path)
    runtime.market = _TimedMarket(0.0)
    runtime._quote(Symbol.parse("600036.SH"))
    timing = runtime._quote_timing["600036.SH"]
    assert set(timing) >= {"feed", "request_started_at", "request_completed_at", "round_trip_s",
                           "request_symbols", "gateway_lag_s", "transport_lag_s"}
    assert timing["request_symbols"] == 1 and timing["round_trip_s"] >= 0


def test_stale_quote_log_carries_the_time_chain(warehouse, tmp_path):
    from structlog.testing import capture_logs
    from qsys.live.pricing import QuoteError

    runtime, _ = _flush_setup(warehouse, tmp_path, {})
    runtime.market = _TimedMarket(10.0)
    runtime._limits = _Limits({"300290.SZ": (11.0, 9.0)})
    with capture_logs() as logs, pytest.raises(QuoteError):
        runtime._flush(_Api([_intent("300290.SZ", "sell")]), KEY, MOMENT)
    stale = [e for e in logs if e["event"] == "live.stale_quote"]
    assert stale and stale[0]["symbol"] == "300290.SZ"
    assert stale[0]["feed"] == "qmt-gateway:on-demand" and "transport_lag_s" in stale[0]


def test_isolated_stale_buy_raises_a_warning_alert(warehouse, tmp_path):
    from unittest.mock import Mock

    runtime, _ = _flush_setup(warehouse, tmp_path, {"000001.SZ": 10}, graded=True)
    runtime.alerts = Mock()
    assert runtime._flush(_Api([_intent("000001.SZ", "buy")]), KEY, MOMENT) == 0
    call = runtime.alerts.emit.call_args
    assert call.args[0] == "live.quote.buy_isolated" and call.kwargs["subject"] == "000001.SZ"


def test_an_alert_failure_never_blocks_isolation(warehouse, tmp_path):
    from unittest.mock import Mock

    runtime, _ = _flush_setup(warehouse, tmp_path, {"000001.SZ": 10, "600036.SH": 0}, graded=True)
    runtime.alerts = Mock(emit=Mock(side_effect=RuntimeError("webhook down")))
    assert runtime._flush(
        _Api([_intent("000001.SZ", "buy"), _intent("600036.SH", "buy")]), KEY, MOMENT) == 1
