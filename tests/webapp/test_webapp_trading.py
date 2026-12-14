from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from qsys.core.portfolio import Portfolio
from qsys.core.trading import Fill, Order, OrderType, Side
from qsys.core.types import Symbol
from qsys.live.kill_review import ReviewInputs, review
from qsys.live.messages import AccountSnapshot, DispatchStatusEvent, Heartbeat, OrderStatusEvent, PositionSnapshot
from qsys.live.store import LiveStore
from qsys.live.transport import MemoryTransport
from qsys.ops.journal import SessionJournal
from qsys.ops.strategy_log import RunReport, build_record
from qsys.webapp.live_kill_status import KillSource, LiveKillStatus
from qsys.webapp.queries.trading import TradingQuery
from qsys.webapp.routes.trading import trading_router

TZ = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 19, 14, 0, tzinfo=TZ)
SYM = Symbol.parse("600000.SH")


class Kill:
    def read(self):
        return LiveKillStatus("clear", "停机闸已解除", "只表示三道闸未生效", NOW.isoformat(), 5,
                              (KillSource("linux", "Linux", "clear", "未发现停机标记"),
                               KillSource("redis", "Redis", "clear", "停机闸未生效"),
                               KillSource("agent", "Windows", "clear", "停机闸未生效", NOW.isoformat())))


def query(warehouse, tmp_path: Path):
    journal = SessionJournal(warehouse)
    journal.record_equity(DAY, cash=90_000, market_value=10_000)
    journal.record_reconciliation(DAY, "eod", mode="live", is_consistent=True, at=NOW)
    state = tmp_path / "live.sqlite3"
    store = LiveStore(state)
    account = AccountSnapshot(at=NOW, cash=90_000, market_value=10_000, total_asset=100_000,
                              active_order_count=0,
                              positions={str(SYM): PositionSnapshot(total_qty=1000, available_qty=1000,
                                                                    avg_cost=10, market_value=10_000)})
    store.initialize(account)
    transport = MemoryTransport()
    transport.set_key("state:account", account.model_dump_json())
    for source in ("core", "agent", "market"):
        transport.set_key(f"state:heartbeat:{source}", Heartbeat(
            source=source, at=NOW, expected_interval_s=5,
            trading_mode="live" if source == "agent" else None,
            orders_enabled=True if source == "agent" else None,
            account_protected=True if source == "agent" else None,
            local_kill_engaged=False if source == "agent" else None).model_dump_json())
    return TradingQuery(journal=journal, store=store, transport=transport, kill_reader=Kill(),
                        review_path=tmp_path / "review.json", clock=lambda: NOW), store, journal


def test_live_keeps_return_missing_and_uses_direct_market_value(warehouse, tmp_path):
    q, _, _ = query(warehouse, tmp_path)
    got = q.live(DAY)
    assert got.observation.total_value == 100_000
    assert got.observation.return_ratio is None
    assert got.positions[0].market_value == 10_000
    assert "资金变动流水" in got.missing["return_ratio"]
    assert {h.source: h.fresh for h in got.heartbeats} == {
        "core": True, "redis_rtt": None, "agent": True, "executor": None,
    }


def test_orders_do_not_infer_broker_acceptance_and_unknown_is_not_retried(warehouse, tmp_path):
    q, store, journal = query(warehouse, tmp_path)
    order = Order("o1", SYM, Side.BUY, 100, OrderType.LIMIT, 10.0, NOW)
    store.record_orders(f"{DAY}:auction:09:30:00", [order])
    dispatch = DispatchStatusEvent(client_order_id="o1", strategy_id="s", session_id=str(DAY),
                                   attempt_id="1" * 32, session_nonce="2" * 32,
                                   command_sha256="3" * 64, state="unknown", at=NOW, reason="timeout")
    fill = Fill("o1", SYM, Side.BUY, 100, 10, 5, NOW + timedelta(seconds=3),
                broker_order_id="b1", broker_trade_id="t1")
    portfolio = Portfolio(100_000)
    store.commit_reports(portfolio, {}, {}, [fill], [], [], {"o1": 0}, at=NOW, dispatches=[dispatch])
    journal.record_fills(DAY, [fill])
    got = q.orders(DAY)
    assert got.orders[0].broker_accepted_at is None  # 成交时刻不能冒充券商受理时刻
    assert got.orders[0].broker_order_id == "b1"
    assert got.orders[0].unknown_no_retry is True
    assert "不重发" not in got.missing["broker_accepted_at"]  # 两条口径分别表达


def test_reconciliation_does_not_invent_order_layer_and_reads_review(warehouse, tmp_path):
    q, _, _ = query(warehouse, tmp_path)
    account = AccountSnapshot(at=NOW, cash=100_000, total_asset=100_000, active_order_count=0,
                              positions={})
    inputs = ReviewInputs(None, None, True,
                          Heartbeat(source="agent", at=NOW, trading_mode="live", orders_enabled=True,
                                    account_protected=True, local_kill_engaged=False),
                          Heartbeat(source="market", at=NOW), account, Portfolio(100_000), 0)
    q.review_path.write_text(review(inputs, confirmed_by="维护者", now=NOW).model_dump_json(), encoding="utf-8")
    got = q.reconciliation(DAY)
    cells = {c.layer: c.state for c in got.heatmap if c.day == DAY}
    assert cells == {"cash": "consistent", "positions": "consistent", "orders": "unknown"}
    assert got.review and got.review.overall == "ready" and got.review.stale is False


def test_trading_routes_disabled_without_query():
    app = FastAPI()
    app.include_router(trading_router(None))
    client = TestClient(app)
    for url in ("/api/app/trading/live", "/api/app/trading/orders",
                "/api/app/trading/reconciliation", "/api/app/trading/runs",
                "/api/app/trading/paper"):
        assert client.get(url).json() == {"schema_version": 1, "enabled": False}


def test_action_request_rejects_extra_fields(warehouse, tmp_path):
    q, _, _ = query(warehouse, tmp_path)
    q.paper = object()  # 只需证明请求体先按 extra=forbid 校验
    app = FastAPI()
    app.include_router(trading_router(q))
    response = TestClient(app).post("/api/app/trading/paper/x/action",
                                    json={"action": "pause", "force": True})
    assert response.status_code == 422


class _Paper:
    """模拟账户读取器替身：只实现列表需要的三个方法。"""

    def __init__(self, daily, *, broken=False):
        self.daily, self.broken = daily, broken

    def accounts(self):
        from types import SimpleNamespace
        return [SimpleNamespace(id="a1", name="甲", strategy_name="s", version_id="v1", status="running",
                                activation_date="2026-09-01", error="")]

    def summary(self, ident):
        return {"total_value": 101.0, "return_pct": 1.0, "max_drawdown_pct": 2.0, "position_count": 1}

    def equity_daily(self, ident):
        if self.broken:
            raise OSError("db locked")
        return self.daily


def test_paper_list_recent_nav_is_last_40_settled_days():
    from qsys.webapp.queries.trading import PAPER_NAV_DAYS, TradingQuery
    daily = [{"session": f"d{i}", "total_value": 100 + i} for i in range(55)]
    row = TradingQuery(paper=_Paper(daily)).paper_accounts().accounts[0]
    assert PAPER_NAV_DAYS == 40 and len(row.recent_nav) == 40
    assert row.recent_nav[0] == 115.0 and row.recent_nav[-1] == 154.0


def test_paper_list_recent_nav_unreadable_is_empty_not_error():
    from qsys.webapp.queries.trading import TradingQuery
    row = TradingQuery(paper=_Paper([], broken=True)).paper_accounts().accounts[0]
    assert row.recent_nav == [] and row.total_value == 101.0


def test_live_positions_name_and_pre_close_by_snapshot_day(warehouse, tmp_path):
    q, _, _ = query(warehouse, tmp_path)
    seen = {}

    def pre_close(symbols, as_of):
        seen["args"] = (list(symbols), as_of)
        return {"600000.SH": (date(2026, 11, 19), 9.8)}

    q.names, q.pre_close = (lambda s, d: "浦发银行" if s == "600000.SH" else ""), pre_close
    p = q.live(DAY).positions[0]
    assert seen["args"] == (["600000.SH"], DAY)  # 快照所在的上海交易日
    assert p.name == "浦发银行" and p.pre_close == 9.8 and p.pre_close_day == date(2026, 11, 19)


def test_live_positions_facts_missing_or_failing_stay_null(warehouse, tmp_path):
    q, _, _ = query(warehouse, tmp_path)
    p = q.live(DAY).positions[0]
    assert p.name is None and p.pre_close is None and p.pre_close_day is None

    def boom(*a):
        raise OSError("warehouse busy")
    q.names, q.pre_close = boom, boom
    got = q.live(DAY)
    p = got.positions[0]
    assert p.name is None and p.pre_close is None and p.market_value == 10_000
    assert "17:00" in got.missing["pre_close"]


def test_warehouse_pre_close_uses_latest_row_without_falling_back(tmp_path):
    from qsys.data.storage import Warehouse
    from qsys.data.schema import PRICE_LIMITS_DAILY
    from qsys.webapp.cli import _warehouse_pre_close
    import polars as pl
    wh = Warehouse(tmp_path / "wh")
    rows = pl.DataFrame({"symbol": ["600000.SH", "600000.SH", "000001.SZ", "000001.SZ"],
                         "dt": [date(2026, 11, 18), date(2026, 11, 19), date(2026, 11, 18), date(2026, 11, 19)],
                         "pre_close": [9.5, 9.8, 11.0, None], "limit_up": [1.0] * 4, "limit_down": [1.0] * 4})
    wh.write("price_limits_daily", rows.to_arrow().cast(PRICE_LIMITS_DAILY), year=2026)
    got = _warehouse_pre_close(wh)(["600000.SH", "000001.SZ"], date(2026, 11, 22))
    assert got == {"600000.SH": (date(2026, 11, 19), 9.8)}  # 000001 最新一行为空：缺失，不退回 11-18


def test_runs_binding_reads_lineage_and_release_pointer(warehouse, tmp_path):
    import json as _json
    from types import SimpleNamespace
    q, _, _ = query(warehouse, tmp_path)
    comp = tmp_path / "components" / "live-core"
    rel = comp / "releases" / ("a" * 40)
    rel.mkdir(parents=True)
    (rel / "release.json").write_text(_json.dumps({"source_sha": "a" * 40}), encoding="utf-8")
    (comp / "current").symlink_to(rel)
    q.lineage = lambda: SimpleNamespace(
        version_id="24f79413abcd",
        paper_account_name="结构模拟",
        strategy_id="strat-structural-v12",
        strategy_name="Structural V1.2",
    )
    q.live_release = comp / "current" / "release.json"
    b = q.runs(DAY).binding
    assert (b.version_id, b.paper_account_name, b.release_sha) == ("24f79413abcd", "结构模拟", "a" * 40)
    assert (b.strategy_id, b.strategy_name) == ("strat-structural-v12", "Structural V1.2")
    assert b.released_at is not None and b.released_at.tzinfo is not None

    # 空串策略字段应归一为 None（#857）
    q.lineage = lambda: SimpleNamespace(
        version_id="24f79413abcd", paper_account_name="  ", strategy_id="  ", strategy_name="",
    )
    b2 = q.runs(DAY).binding
    assert b2.paper_account_name is None and b2.strategy_id is None and b2.strategy_name is None


def test_runs_binding_missing_sources_are_null_with_reasons(warehouse, tmp_path):
    q, _, _ = query(warehouse, tmp_path)
    got = q.runs(DAY)
    assert got.binding.version_id is None and got.binding.release_sha is None
    assert got.binding.released_at is None
    assert got.missing["binding_version"] and got.missing["binding_release"]


def test_runs_expose_symbol_details_names_and_exact_order_binding(warehouse, tmp_path):
    q, store, _ = query(warehouse, tmp_path)
    report = RunReport()
    report.report(candidates=2, routed=1, passed=1, details=[
        {"symbol": "600000.SH", "step": "allowed", "reason": "闸门通过"},
        {"symbol": "000001.SZ", "step": "route", "reason": "不在低开/高开价格带"},
    ])
    store.record_run(build_record(
        report, event_key=f"{DAY}:auction:09:30:00", session=DAY, phase="auction",
        started_at=NOW, finished_at=NOW, cash=90_000, market_value=10_000,
        position_count=1, orders=1, rejects=0,
    ))
    order = Order("o-run", SYM, Side.BUY, 100, OrderType.LIMIT, 10.0, NOW)
    store.record_orders(f"{DAY}:auction:09:30:00", [order])
    q.names = lambda symbol, day: "浦发银行" if symbol == "600000.SH" else None
    got = q.runs(DAY).runs[0].details
    assert got[0]["name"] == "浦发银行"
    assert got[0]["order_id"] == "o-run" and got[0]["qty"] == 100
    assert got[0]["order_side"] == "buy" and got[0]["order_status"] == "pending"
    assert got[1]["name"] is None and "order_id" not in got[1]


def test_runs_details_cover_four_funnel_paths_and_window_bound_rejects(warehouse, tmp_path):
    from qsys.core.events import Reject

    q, store, _ = query(warehouse, tmp_path)
    report = RunReport()
    report.report(candidates=4, routed=3, passed=2, details=[
        {"symbol": "000001.SZ", "step": "route", "reason": "不在低开/高开价格带"},
        {"symbol": "000002.SZ", "step": "gate", "reason": "盘中情绪闸门拦截"},
        {"symbol": "600000.SH", "step": "allowed", "reason": "闸门通过"},
        {"symbol": "600519.SH", "step": "allowed", "reason": "闸门通过"},
    ])
    started = NOW
    finished = NOW + timedelta(seconds=3)
    store.record_run(build_record(
        report, event_key=f"{DAY}:auction:09:25:00", session=DAY, phase="auction",
        started_at=started, finished_at=finished, cash=90_000, market_value=10_000,
        position_count=1, orders=1, rejects=1,
    ))
    store.record_orders(f"{DAY}:auction:09:25:00", [
        Order("o-ok", Symbol.parse("600000.SH"), Side.BUY, 300, OrderType.LIMIT, 10.5, started + timedelta(seconds=1)),
    ])
    # 窗口内的风控拦截精确挂接到 600519.SH；窗口外的拦截不得误挂接到 000002.SZ
    store.record_results([], [
        Reject("o-rej", Symbol.parse("600519.SH"), Side.BUY, 100, "单笔委托超限额", started + timedelta(seconds=2)),
        Reject("o-late", Symbol.parse("000002.SZ"), Side.BUY, 100, "其他时点拦截", finished + timedelta(minutes=5)),
    ], {})
    by_sym = {d["symbol"]: d for d in q.runs(DAY).runs[0].details}
    assert by_sym["000001.SZ"]["step"] == "route" and "order_id" not in by_sym["000001.SZ"]
    assert by_sym["000002.SZ"]["step"] == "gate" and "reject_reason" not in by_sym["000002.SZ"]
    assert by_sym["600000.SH"]["order_id"] == "o-ok" and by_sym["600000.SH"]["limit_price"] == 10.5
    assert by_sym["600519.SH"]["order_status"] == "rejected"
    assert by_sym["600519.SH"]["reject_reason"] == "单笔委托超限额"
    assert by_sym["600519.SH"]["reject_order_id"] == "o-rej"


def test_live_link_faults_count_only_link_down_events_of_the_day(warehouse, tmp_path):
    from qsys.ops.alert_events import AlertEvent, AlertEventLog
    from qsys.ops.alerts import Severity
    q, _, _ = query(warehouse, tmp_path)
    assert q.live(DAY).link_faults is None and q.live(DAY).missing["link_faults"]
    root = tmp_path / "alerts"
    log_ = AlertEventLog(root)

    def ev(key, subject="", state="firing", at=NOW):
        log_.append(AlertEvent(event_id=f"{key}-{subject}-{state}-{at:%d}", key=key, source="t",
                               subject=subject, severity=Severity.CRITICAL, state=state, title="t",
                               occurred_at=at))
    ev("live.heartbeat.timeout", "agent")
    ev("live.heartbeat.timeout", "agent", state="resolved")     # 恢复不算
    ev("observer.chain.down", "live-core")
    ev("observer.chain.down", "paper")                          # 模拟账户链路不算实盘
    ev("observer.chain.degraded", "live-core")                  # 事件延迟不是断线
    ev("live.heartbeat.timeout", "market", at=NOW - timedelta(days=1))  # 前一日
    q.alert_roots = (root,)
    got = q.live(DAY)
    assert got.link_faults == 2 and "link_faults" not in got.missing


def test_live_intraday_and_recon_kill_events_from_health_store(warehouse, tmp_path):
    from qsys.ops.health import AccountSample, HealthStore, HealthStoreReader, KillSourceState
    q, _, _ = query(warehouse, tmp_path)
    got = q.live(DAY)
    assert got.intraday is None and got.missing["intraday"]
    assert q.reconciliation(DAY).kill_events is None
    path = tmp_path / "health.sqlite3"
    store = HealthStore(path)
    store.record_account_sample(AccountSample(NOW - timedelta(minutes=1), 90_000, 10_000, 100_000), now=NOW)
    store.record_account_sample(AccountSample(NOW, 90_000, 10_100, 100_100), now=NOW)
    store.record_account_sample(AccountSample(NOW - timedelta(days=1), 1, 1, 1), now=NOW)  # 前一日不计
    store.record_kill_states([KillSourceState("redis", "clear")], now=NOW - timedelta(hours=1), baseline=True)
    store.record_kill_states([KillSourceState("redis", "engaged", "拒单熔断", NOW - timedelta(minutes=5))],
                             now=NOW - timedelta(minutes=5))
    q.health = HealthStoreReader((path,))
    points = q.live(DAY).intraday
    assert [p.total_value for p in points] == [100_000, 100_100]
    events = q.reconciliation(DAY).kill_events
    assert [(e.state, e.baseline) for e in events] == [("engaged", False), ("clear", True)]
    assert events[0].reason == "拒单熔断" and events[0].stamp is not None


def test_live_history_never_substitutes_current_account_and_uses_recorded_chain(warehouse, tmp_path):
    from qsys.ops.health import AccountSample, HealthStore, HealthStoreReader, LinkSample

    q, _, _ = query(warehouse, tmp_path)
    previous = DAY - timedelta(days=1)
    at = NOW - timedelta(days=1)
    path = tmp_path / "history.sqlite3"
    store = HealthStore(path)
    store.record_account_sample(AccountSample(at, 80_000, 12_000, 92_000), now=at)
    store.record_link_samples([
        LinkSample("redis_rtt", None, 0.02, 1.0, True, {}),
        LinkSample("agent", at, 0.2, 3.0, True, {}),
        LinkSample("executor", at, 0.03, 5.0, True, {"epoch": "abc123def456"}),
        LinkSample("market", at, 0.1, 3.0, True, {}),
    ], now=at)
    q.health = HealthStoreReader((path,))

    got = q.live(previous)

    assert got.historical is True
    assert got.observation.total_value == 92_000
    assert got.observation.at.date() == previous
    assert got.positions == []
    assert got.kill.state == "unknown"
    assert got.missing["positions"].endswith("不以当前持仓替代")
    assert [h.source for h in got.heartbeats] == ["core", "redis_rtt", "agent", "executor"]
    assert got.heartbeats[-1].version == "abc123def456"
    assert got.risks[0].value is None  # 没有历史持仓明细，不能计算最大单票占比
    assert got.risks[1].value == 12_000 / 92_000


def test_unreadable_orders_are_not_an_empty_day(warehouse, tmp_path, monkeypatch):
    q, store, _ = query(warehouse, tmp_path)
    previous = DAY - timedelta(days=1)
    assert q.live(previous).order_count == 0
    assert "orders" not in q.orders(previous).missing
    original = store.read_rows

    def denied(table, **kwargs):
        if table == "orders":
            raise PermissionError("private-path")
        return original(table, **kwargs)

    monkeypatch.setattr(store, "read_rows", denied)
    assert "权限" in q.orders(previous).missing["orders"]
    history = q.live(previous)
    assert history.order_count is None and history.risks[-1].value is None
    live = q.live(DAY)
    assert live.order_count == 0  # 券商账户活动委托独立于状态库
    assert live.positions[0].reserved_qty is None and live.risks[-1].value is None


def test_order_read_window_marks_only_truncated_sources(warehouse, tmp_path, monkeypatch):
    q, store, _ = query(warehouse, tmp_path)
    original = store.read_rows

    def window(table, *, limit=1000):
        if table in ("orders", "fills", "rejects"):
            field = {"orders": "created_at", "fills": "filled_at", "rejects": "at"}[table]
            return [{field: NOW.isoformat()}] * min(limit, 1000 if table == "fills" else 1001)
        return original(table, limit=limit)

    monkeypatch.setattr(store, "read_rows", window)
    previous = DAY - timedelta(days=1)
    report = q.orders(previous)
    assert "1000" in report.missing["orders"] and "1000" in report.missing["rejects"]
    assert "fills" not in report.missing and "transitions" not in report.missing
    assert q.live(previous).order_count is None


def test_reconciliation_selected_day_outside_heatmap(warehouse, tmp_path, monkeypatch):
    q, _, journal = query(warehouse, tmp_path)
    newer = [DAY + timedelta(days=i) for i in range(1, 32)]
    monkeypatch.setattr(journal, "sessions", lambda: [DAY, *newer])
    report = q.reconciliation(DAY)
    assert report.day.selected == DAY and report.records[0].consistent
    assert {cell.day for cell in report.heatmap} == set(newer[-30:])
    original = journal.reconciliations

    def unavailable(day):
        if day == DAY:
            raise OSError("private-path")
        return original(day)

    monkeypatch.setattr(journal, "reconciliations", unavailable)
    failed = q.reconciliation(DAY)
    assert failed.records == [] and "读取失败" in failed.missing["reconciliation"]
    assert "private-path" not in str(failed.missing)


def test_order_journal_sources_fail_independently(warehouse, tmp_path, monkeypatch):
    _, _, journal = query(warehouse, tmp_path)
    q = TradingQuery(journal=journal, clock=lambda: NOW)

    def denied(day):
        raise PermissionError("private-path")

    for failed, available in (("fills", "rejects"), ("rejects", "fills")):
        with monkeypatch.context() as patch:
            patch.setattr(journal, failed, denied)
            report = q.orders(DAY)
            assert "读取失败" in report.missing[failed]
            assert available not in report.missing
            assert "orders" in report.missing


def test_session_listing_error_keeps_selected_reconciliation(warehouse, tmp_path, monkeypatch):
    q, _, journal = query(warehouse, tmp_path)

    def unavailable():
        raise OSError("private-path")

    monkeypatch.setattr(journal, "sessions", unavailable)
    report = q.reconciliation(DAY)
    assert report.records[0].consistent and report.heatmap == []
    assert {c.layer: c.state for c in report.selected_layers} == {
        "cash": "consistent", "positions": "consistent", "orders": "unknown",
    }
    assert "读取失败" in report.missing["heatmap"]
    assert "private-path" not in str(report.missing)


def test_reconciliation_shadow_mode_marks_cash_not_applicable(warehouse, tmp_path):
    q, _, journal = query(warehouse, tmp_path)
    day_valued = DAY - timedelta(days=2)
    day_unvalued = DAY - timedelta(days=1)
    journal.record_reconciliation(
        day_valued, "eod", mode="shadow", is_consistent=True, cash_diff=123.45,
        n_mismatches=0, detail="reconcile: consistent", at=NOW - timedelta(days=2),
    )
    journal.record_reconciliation(
        day_unvalued, "eod", mode="shadow", is_consistent=True, cash_diff=None,
        n_mismatches=0, detail="reconcile: consistent", at=NOW - timedelta(days=1),
    )
    r1 = q.reconciliation(day_valued)
    by_layer1 = {c.layer: c for c in r1.selected_layers}
    assert by_layer1["cash"].state == "not_applicable"
    assert "不参与一致性判定" in (by_layer1["cash"].reason or "")
    assert "123.45" in (by_layer1["cash"].reason or "")
    assert by_layer1["positions"].state == "consistent"
    assert by_layer1["orders"].state == "unknown"
    assert "无本地委托不自动免核" in (by_layer1["orders"].reason or "")
    assert "#804" in (by_layer1["orders"].reason or "")

    r2 = q.reconciliation(day_unvalued)
    by_layer2 = {c.layer: c for c in r2.selected_layers}
    assert by_layer2["cash"].state == "not_applicable"
    assert "现金等价物缺市值" in (by_layer2["cash"].reason or "")


def test_reconciliation_sticky_failure_does_not_wash_intraday_inconsistency(warehouse, tmp_path):
    q, _, journal = query(warehouse, tmp_path)
    day_pos = DAY - timedelta(days=2)
    day_cash = DAY - timedelta(days=1)
    journal.record_equity(day_pos, cash=90_000, market_value=10_000)
    journal.record_equity(day_cash, cash=90_000, market_value=10_000)
    # 上午持仓不符、收盘恢复一致：不得洗白
    journal.record_reconciliation(
        day_pos, "intraday", mode="live", is_consistent=False, cash_diff=0.0,
        n_mismatches=2, detail="reconcile: INCONSISTENT", at=NOW - timedelta(days=2, hours=3),
    )
    journal.record_reconciliation(
        day_pos, "eod", mode="live", is_consistent=True, cash_diff=0.0,
        n_mismatches=0, detail="reconcile: consistent", at=NOW - timedelta(days=2),
    )
    # 上午仅资金不符、收盘恢复一致：资金不得洗白
    journal.record_reconciliation(
        day_cash, "intraday", mode="live", is_consistent=False, cash_diff=50.0,
        n_mismatches=0, detail="reconcile: INCONSISTENT (cash diff 50.00)",
        at=NOW - timedelta(days=1, hours=3),
    )
    journal.record_reconciliation(
        day_cash, "eod", mode="live", is_consistent=True, cash_diff=0.0,
        n_mismatches=0, detail="reconcile: consistent", at=NOW - timedelta(days=1),
    )
    r_pos = q.reconciliation(day_pos)
    pos_layers = {c.layer: c for c in r_pos.selected_layers}
    assert pos_layers["positions"].state == "inconsistent"
    assert pos_layers["positions"].mismatch_count == 2
    assert "恢复" in (pos_layers["positions"].reason or "")
    assert pos_layers["cash"].state == "unknown"
    hm_pos = {c.layer: c.state for c in r_pos.heatmap if c.day == day_pos}
    assert hm_pos == {k: v.state for k, v in pos_layers.items()}

    r_cash = q.reconciliation(day_cash)
    cash_layers = {c.layer: c for c in r_cash.selected_layers}
    assert cash_layers["cash"].state == "inconsistent"
    assert "恢复" in (cash_layers["cash"].reason or "")
    assert cash_layers["positions"].state == "unknown"


def test_reconciliation_eod_open_orders_failure_does_not_misattribute_layers(warehouse, tmp_path):
    q, _, journal = query(warehouse, tmp_path)
    day_eod = DAY - timedelta(days=1)
    journal.record_reconciliation(
        day_eod, "eod", mode="live", is_consistent=False, cash_diff=0.0, n_mismatches=0,
        detail="reconcile: consistent; 1 orders still non-terminal after cancel request",
        at=NOW - timedelta(days=1),
    )
    report = q.reconciliation(day_eod)
    by_layer = {c.layer: c for c in report.selected_layers}
    assert {k: v.state for k, v in by_layer.items()} == {
        "cash": "unknown", "positions": "unknown", "orders": "unknown",
    }
    assert "未终结委托" in (by_layer["cash"].reason or "")
    assert report.records[0].consistent is False


def test_reconciliation_dirty_rows_and_unknown_layers_fail_closed(warehouse, tmp_path, monkeypatch):
    q, _, journal = query(warehouse, tmp_path)

    class _FakeFrame:
        def __init__(self, rows):
            self._rows = rows

        def iter_rows(self, named=True):
            return list(self._rows)

    dirty_cases = [
        [{"at": NOW.isoformat(), "layer": "sim_vs_live", "mode": "live", "is_consistent": True,
          "cash_diff": 0.0, "n_mismatches": 0, "detail": "sim"}],
        [{"at": None, "layer": "intraday", "mode": "live", "is_consistent": "false",
          "cash_diff": float("nan"), "n_mismatches": -1, "detail": "corrupt"}],
        [{"at": NOW.isoformat(), "layer": "eod", "mode": None, "is_consistent": True,
          "cash_diff": 0.0, "n_mismatches": 0, "detail": "no-mode"}],
        # 内部矛盾脏行（联合标记一致但持仓不符 > 0）：资金层必须 fail-closed
        [{"at": NOW.isoformat(), "layer": "eod", "mode": "live", "is_consistent": True,
          "cash_diff": 0.0, "n_mismatches": 2, "detail": "contradictory"}],
    ]
    for rows in dirty_cases:
        monkeypatch.setattr(journal, "reconciliations", lambda _d, r=rows: _FakeFrame(r))
        report = q.reconciliation(DAY)
        states = {c.layer: c.state for c in report.selected_layers}
        assert states["cash"] == "unknown"
        assert states["orders"] == "unknown"
        if rows[0]["detail"] == "corrupt":
            assert states["positions"] == "unknown"
            assert report.records[0].consistent is None
            assert report.records[0].mismatches is None
        elif rows[0]["detail"] == "contradictory":
            assert states["positions"] == "inconsistent"
            assert "矛盾" in (next(c.reason for c in report.selected_layers if c.layer == "cash") or "")
        elif rows[0]["layer"] != "eod":
            assert states["positions"] == "unknown"
        else:
            assert states["positions"] == "consistent"


def test_reconciliation_recovery_time_formats_in_shanghai_tz():
    day_utc = DAY - timedelta(days=3)
    rows = [
        {"at": "2026-11-16T02:00:00+00:00", "layer": "intraday", "mode": "live",
         "is_consistent": False, "cash_diff": 50.0, "n_mismatches": 0, "detail": "cash diff"},
        # 07:30 UTC == 15:30 Asia/Shanghai
        {"at": "2026-11-16T07:30:00+00:00", "layer": "eod", "mode": "live",
         "is_consistent": True, "cash_diff": 0.0, "n_mismatches": 0, "detail": "ok"},
    ]
    cells = TradingQuery._recon_layer_cells(day_utc, rows)
    cash_cell = next(c for c in cells if c.layer == "cash")
    assert cash_cell.state == "inconsistent"
    assert "15:30" in (cash_cell.reason or "")


def test_reconciliation_day_scope_and_outside_heatmap_share_derivation(warehouse, tmp_path, monkeypatch):
    q, _, journal = query(warehouse, tmp_path)
    past = DAY - timedelta(days=40)
    future = DAY + timedelta(days=2)
    journal.record_reconciliation(
        past, "eod", mode="shadow", is_consistent=True, cash_diff=10.0, n_mismatches=0,
        detail="reconcile: consistent", at=NOW - timedelta(days=40),
    )
    newer = [DAY - timedelta(days=i) for i in range(30, 0, -1)]
    monkeypatch.setattr(journal, "sessions", lambda: [past, *newer, DAY])

    r_past = q.reconciliation(past)
    assert r_past.day_scope == "historical"
    assert {c.layer: c.state for c in r_past.selected_layers} == {
        "cash": "not_applicable", "positions": "consistent", "orders": "unknown",
    }
    assert past not in {c.day for c in r_past.heatmap}

    assert q.reconciliation(DAY).day_scope == "today"
    assert q.reconciliation(future).day_scope == "future"


def test_paper_detail_cost_assumption_is_fail_closed_and_reads_source_backtest(warehouse, tmp_path):
    from types import SimpleNamespace

    class StubPaper:
        def __init__(self, config):
            self._acc = SimpleNamespace(
                id="a1b2c3d4e5f60001", name="主力模拟", strategy_name="Structural V1.2",
                version_id="ver123456789", status="running", activation_date="2026-11-10",
                error="", backtest_id="bt-1", strategy_id="strat-1",
                initial_cash=100_000.0, cash=100_000.0, config=config,
            )

        def account(self, ident):
            return self._acc if ident == self._acc.id else None

        def summary(self, ident):
            return {"total_value": 102_000.0, "return_pct": 2.0, "max_drawdown_pct": 0.5, "position_count": 1}

        def equity_daily(self, ident):
            return [{"session": "2026-11-18", "total_value": 101_000.0}, {"session": "2026-11-19", "total_value": 102_000.0}]

        def run_sessions(self, ident):
            return [DAY]

        def rows(self, ident, kind, limit=200):
            return []

        def strategy_runs(self, ident, day):
            return []

    class StubBacktests:
        def __init__(self, cost_label):
            self._cost = cost_label

        def run(self, name):
            return SimpleNamespace(initial_value=100_000.0, cost_model=self._cost)

        def nav(self, name):
            return [("2026-11-18", 101_500.0), ("2026-11-19", 102_500.0)]

    q, _, _ = query(warehouse, tmp_path)
    q.backtests = StubBacktests("qsys 实盘档位（佣金万0.75最低5元 / 滑点 0.05% / 印花税 0.05% / 含过户费）")

    # 显式布尔 False / True 返回对应费用档位
    q.paper = StubPaper({"jq_compat": False})
    d_qsys = q.paper_detail("a1b2c3d4e5f60001", DAY)
    assert d_qsys.cost_assumption and "qsys 实盘档位" in d_qsys.cost_assumption
    assert d_qsys.source_cost_assumption == d_qsys.cost_assumption

    q.paper = StubPaper({"jq_compat": True})
    d_jq = q.paper_detail("a1b2c3d4e5f60001", DAY)
    assert d_jq.cost_assumption and "聚宽默认" in d_jq.cost_assumption

    # 缺失或非布尔字符串 "false" 必须 fail-closed 返回 None，禁止默认猜实盘档位或误判 True
    for bad_cfg in ({}, {"jq_compat": "false"}, {"jq_compat": None}, {"jq_compat": 0}):
        q.paper = StubPaper(bad_cfg)
        q.backtests = StubBacktests("  ")
        d_bad = q.paper_detail("a1b2c3d4e5f60001", DAY)
        assert d_bad.cost_assumption is None
        assert d_bad.source_cost_assumption is None
