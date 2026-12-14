from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient

from qsys.webapp.contracts.market import MarketOverview
from qsys.webapp.contracts.trading import LiveTradingOverview, TradingOrders, TradingRuns
from qsys.webapp.contracts.today import TodayLinkPoint
from qsys.webapp.queries.operations import OperationsQuery
from qsys.webapp.queries.today import TodayQuery
from qsys.webapp.routes.today import today_router

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=TZ)
DAY = date(2026, 11, 19)


class Trading:
    def live(self, day):
        return LiveTradingOverview.model_validate({
            "day": {"selected": str(DAY), "available": [str(DAY)]}, "posture": "trading", "posture_label": "可下单",
            "observation": {"at": NOW.isoformat(), "cash": 90000, "market_value": 10000, "total_value": 100000, "return_ratio": None},
            "positions": [], "heartbeats": [], "kill": {"state": "clear", "label": "已解除", "message": "", "sources": []},
            "risks": [], "equity": [], "intraday": None, "order_count": 0, "link_faults": 0, "missing": {"return_ratio": "缺流水"}})

    def orders(self, day):
        return TradingOrders(day={"selected": DAY, "available": [DAY]}, orders=[], fills=[], rejects=[], missing={})

    def runs(self, day):
        return TradingRuns(day={"selected": DAY, "available": [DAY]}, runs=[{
            "event_key": "auction", "phase": "auction", "scheduled_at": "2026-11-19T09:25:00+08:00",
            "started_at": "2026-11-19T09:25:01+08:00", "finished_at": "2026-11-19T09:25:02+08:00",
            "duration_ms": 1000, "status": "completed", "candidates": 1, "routed": 0, "passed": 0,
            "orders": 0, "rejects": 0, "summary": "未下单", "reasons": {}, "note": "", "error": "",
            "event_status": "completed", "event_detail": ""}], report_text=None, missing={},
                           binding={"version_id": None, "paper_account_name": None, "release_sha": None,
                                    "released_at": None})


class Market:
    def overview(self):
        return MarketOverview.model_validate({"live": {"available": True, "stale": False, "snapshot": {
            "session": str(DAY), "published_at": NOW.isoformat(), "indices": [{"symbol": "000001.SH", "name": "上证指数", "price": 3400, "change_pct": .01, "amount": 1}],
            "valid_stock_count": 1, "advance_count": 1, "decline_count": 0, "flat_count": 0,
            "limit_up_count": 10, "limit_down_count": 2, "touched_limit_up_count": 12, "broken_board_count": 2,
            "broken_board_rate": 1 / 6, "market_advance_ratio": 1, "market_median_return_1d": .01,
            "market_total_money": 1, "limit_price_missing_count": 0, "limit_up_unknown_count": 0,
            "limit_down_unknown_count": 0, "coverage": None}},
            "schedule": {"checked_at": NOW.isoformat(), "is_trading_day": True, "is_open": True, "next_open_at": None},
            "limit_check": None, "regime": [], "missing": {}, "errors": {}})


class Health:
    def link_samples(self, since):
        # 与真实 HealthStore 一致：时间戳是 UTC ISO 字符串
        return [{"sampled_at_utc": NOW.astimezone(ZoneInfo("UTC")).isoformat(), "source": "agent",
                 "age_s": 1.0, "threshold_s": 10.0, "fresh": True}]


def test_today_combines_direct_facts_without_inventing_intraday():
    got = TodayQuery(trading=Trading(), market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert got.kpis.account_total == 100000
    assert got.kpis.index_change_ratio == .01
    assert got.kpis.seal_ratio == 5 / 6
    assert got.state == "running"
    assert got.events[0].state == "completed"
    assert got.index_intraday is None and "index_intraday" in got.missing
    assert got.links[0].points[0].fresh is True


def test_today_does_not_warn_that_market_snapshot_is_stale_after_close():
    closed = datetime(2026, 11, 19, 16, 0, tzinfo=TZ)

    class ClosedMarket(Market):
        def overview(self):
            value = super().overview()
            return value.model_copy(update={
                "live": value.live.model_copy(update={"stale": True}),
                "schedule": value.schedule.model_copy(update={"is_open": False}),
            })

    got = TodayQuery(trading=Trading(), market=ClosedMarket(), health=Health(), clock=lambda: closed).overview(DAY)
    assert got.state == "closed"
    assert "market:stale" not in {item.id for item in got.concerns}


def test_today_keeps_stale_market_warning_while_market_is_open():
    class StaleMarket(Market):
        def overview(self):
            value = super().overview()
            return value.model_copy(update={"live": value.live.model_copy(update={"stale": True})})

    got = TodayQuery(trading=Trading(), market=StaleMarket(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert "market:stale" in {item.id for item in got.concerns}


def test_empty_current_phase_is_unknown_instead_of_fake_zero_of_zero_progress():
    phases = TodayQuery._phases(DAY, datetime(2026, 11, 19, 20, 0, tzinfo=TZ), [])
    evening = next(item for item in phases if item.id == "evening")
    assert (evening.state, evening.completed, evening.recorded) == ("unknown", 0, 0)


def test_evening_phase_uses_managed_service_plan_and_marks_overdue_missing_run_unknown(tmp_path):
    operations = OperationsQuery(
        tmp_path / "service-runs", now=lambda: datetime(2026, 11, 19, 20, 40, tzinfo=TZ),
        trading_days=lambda start, end: {DAY: True},
    )
    services = operations.services(DAY)
    phases = TodayQuery._phases(DAY, datetime(2026, 11, 19, 20, 40, tzinfo=TZ), [], services)
    evening = next(item for item in phases if item.id == "evening")
    assert evening.recorded == 5  # 4 个交易日晚间 timer + 每日汇报；月度任务当日不应运行（#785 退役 limit-up-shadow）
    assert evening.completed == 0
    assert evening.state == "unknown"  # 已过 due 仍无 ServiceRun，不能显示“进行中”


def test_link_points_are_thinned_but_keep_state_transitions_and_last_sample():
    points = [TodayLinkPoint(
        sampled_at=NOW + timedelta(seconds=30 * i), age_seconds=1, threshold_seconds=10,
        fresh=False if i == 3 else True,
    ) for i in range(10)]
    got = TodayQuery._thin_link_points(points)
    assert [point.fresh for point in got] == [True, False, True, True, True]
    assert got[-1].sampled_at == points[-1].sampled_at


def test_today_link_timeline_combines_four_transport_samples_and_two_service_histories():
    class FullHealth:
        def link_samples(self, since):
            return [{"sampled_at_utc": NOW.isoformat(), "source": source,
                     "age_s": 1.0, "threshold_s": 10.0, "fresh": True}
                    for source in ("agent", "market", "executor", "redis_rtt")]

        def history(self, start, end, service_id):
            return [{"observed_at_utc": NOW, "state": "healthy"}]

    links = TodayQuery(health=FullHealth())._links(DAY)
    assert {link.source for link in links} == {
        "agent", "market", "executor", "redis_rtt", "live-core", "watchdog",
    }


def test_today_keeps_independent_sources_available_when_one_fails():
    class BadMarket:
        def overview(self): raise RuntimeError("secret path")
    got = TodayQuery(trading=Trading(), market=BadMarket(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert got.kpis.account_total == 100000
    assert got.kpis.index_price is None
    assert got.missing["market"] == "市场状态不可读或未配置"
    assert "secret" not in str(got.model_dump())


def test_today_route_disabled_without_sources():
    app = FastAPI(); app.include_router(today_router(None))
    response = TestClient(app).get("/api/app/today")
    assert response.json() == {"schema_version": 1, "enabled": False}
    assert response.headers["cache-control"] == "no-store"


def test_today_links_read_real_health_store_iso_timestamps(tmp_path):
    """真实健康库返回 ISO 字符串时间戳（不是 datetime）；11-23 生产今日页因此 500。"""
    from datetime import timedelta

    from qsys.ops.health import HealthStore, HealthStoreReader, LinkSample

    path = tmp_path / "health.sqlite3"
    store = HealthStore(path)
    store.record_link_samples([LinkSample("agent", NOW - timedelta(seconds=2), 2.0, 10.0, True, {})], now=NOW)
    # 前一个交易日的采样不得混进当天
    store.record_link_samples([LinkSample("agent", NOW, 1.0, 10.0, False, {})], now=NOW - timedelta(days=1))
    reader = HealthStoreReader((path,))
    got = TodayQuery(trading=Trading(), market=Market(), health=reader, clock=lambda: NOW).overview(DAY)
    assert [(link.source, len(link.points)) for link in got.links] == [("agent", 1)]
    point = got.links[0].points[0]
    assert point.fresh is True and point.sampled_at == NOW


class EmptyIndex(Health):
    def index_samples(self, start, end, symbol):
        return []


def test_closed_calendar_keeps_real_service_failure_and_evening_plan(tmp_path):
    class Down:
        def daily_latest(self, start, end):
            return [{"service_id": "daily-archive", "observed_at_utc": NOW, "state": "down"}]

    class FailedClose:
        def runs(self, day):
            runs = Trading().runs(day)
            event = runs.runs[0].model_copy(update={
                "event_key": "close", "phase": "close", "status": "failed",
                "scheduled_at": NOW.replace(hour=15), "started_at": NOW.replace(hour=15),
                "finished_at": NOW.replace(hour=15, second=1), "summary": "失败",
            })
            return runs.model_copy(update={"runs": [event]})

    # 月末另有休市日，查看日无需月度演练。归档按登记的 17:00 截止时间归入晚间。
    ops = OperationsQuery(tmp_path, Down(), now=lambda: NOW.replace(hour=20),
                          trading_days=lambda a, b: {DAY: False, b: False})
    got = TodayQuery(operations=ops, trading=FailedClose(), health=EmptyIndex(),
                     clock=lambda: NOW.replace(hour=20)).overview()
    assert got.is_trading_day is False and got.state == "closed" and "休市" in got.title
    assert [p.state for p in got.phases[:3]] == ["not_due"] * 3
    assert got.phases[3].state == "failed"
    assert got.phases[-1].recorded > 0
    assert got.phases[-1].state == "failed" and got.phases[-1].recorded >= 2
    assert got.index_not_due and "index_intraday" not in got.missing


def test_weekend_needs_calendar_and_read_errors_survive_closure(tmp_path):
    sunday = DAY + timedelta(days=3)
    ops = OperationsQuery(tmp_path, now=lambda: NOW, trading_days=lambda a, b: {DAY: False})
    query = TodayQuery(operations=ops, health=Health(), clock=lambda: NOW + timedelta(days=4))
    unknown = query.overview(sunday)
    assert unknown.is_trading_day is None and "calendar" in unknown.missing
    assert unknown.phases[0].state == "unknown"
    closed = query.overview(DAY)
    assert closed.is_trading_day is False and not closed.index_not_due
    assert "读取失败" in closed.missing["index_intraday"]


def test_history_excludes_later_market_snapshot_and_sentiment():
    from qsys.webapp.contracts.market import RegimeDay

    previous = DAY - timedelta(days=1)

    class History(Market):
        def overview(self):
            rows = [RegimeDay(**{k: dt if k == "dt" else None for k in RegimeDay.model_fields})
                    for dt in (previous, DAY)]
            return super().overview().model_copy(update={"regime": rows})

    got = TodayQuery(market=History(), clock=lambda: NOW).overview(previous)
    assert got.market_session == DAY and got.market_published_at == NOW
    assert got.kpis.index_price is got.kpis.index_change_ratio is None
    assert got.kpis.limit_up is got.kpis.limit_down is got.kpis.seal_ratio is None
    assert "market" in got.missing and [r.day for r in got.sentiment] == [previous]
    older = TodayQuery(market=History(), clock=lambda: NOW).overview(previous - timedelta(days=1))
    assert older.sentiment == [] and "sentiment" in older.missing


def test_market_monitoring_independent_of_kill_and_conflicting_calendar(tmp_path):
    class Stopped(Trading):
        def live(self, day):
            item = super().live(day)
            return item.model_copy(update={"kill": item.kill.model_copy(update={"state": "stopped"})})

    class PriorSession(Market):
        def overview(self):
            item = super().overview()
            snap = item.live.snapshot.model_copy(update={"session": DAY - timedelta(days=1)})
            return item.model_copy(update={"live": item.live.model_copy(update={"snapshot": snap})})

    ops = OperationsQuery(tmp_path, now=lambda: NOW, trading_days=lambda a, b: {DAY: False})
    got = TodayQuery(trading=Stopped(), market=PriorSession(), operations=ops,
                     health=EmptyIndex(), clock=lambda: NOW).overview()
    assert got.state == "reduce_only" and "冲突" in got.missing["calendar"]
    assert got.kpis.index_price is None and not got.index_not_due
    assert "market:stale" in {item.id for item in got.concerns}


def test_shanghai_day_ignores_prior_schedule_and_stale_service_cache(tmp_path):
    clock = datetime(2026, 11, 19, 16, 10, tzinfo=ZoneInfo("UTC"))
    tomorrow = DAY + timedelta(days=1)
    ops = OperationsQuery(tmp_path, now=lambda: clock, trading_days=lambda a, b: {tomorrow: False})
    stale = ops._stale_services(ops.services(tomorrow), OSError())
    class Cached:
        def services(self, day):
            return stale

    got = TodayQuery(operations=Cached(), market=Market(), clock=lambda: clock).overview()
    assert got.day == tomorrow and got.state == "unknown"
    assert got.is_trading_day is None and "刷新失败" in got.missing["calendar"]
    assert got.kpis.index_price is None


def test_account_date_mismatch_cannot_hide_current_stop_or_seed_history():
    class Stopped:
        def live(self, day):
            item = Trading().live(day)
            return item.model_copy(update={"kill": item.kill.model_copy(update={"state": "stopped"})})

    query = TodayQuery(trading=Stopped(), clock=lambda: NOW + timedelta(days=1))
    current = query.overview()
    assert current.state == "reduce_only" and current.kpis.account_total is None
    history = query.overview(DAY - timedelta(days=1))
    assert history.kill is None and history.kpis.account_total is None


def test_frozen_schedule_cannot_hide_open_window_or_extend_it_after_close(tmp_path):
    class Frozen(Market):
        def overview(self):
            item = super().overview()
            schedule = item.schedule.model_copy(update={"checked_at": NOW.replace(hour=12), "is_open": False})
            return item.model_copy(update={"schedule": schedule, "live": item.live.model_copy(update={"stale": True})})

    class StaleMarketLink:
        def link_samples(self, start):
            return [{"source": "market", "sampled_at_utc": NOW, "fresh": False}]

    afternoon = NOW.replace(hour=13, minute=10)
    ops = OperationsQuery(tmp_path, now=lambda: afternoon, trading_days=lambda a, b: {DAY: True})
    for market in (Frozen(), None):
        got = TodayQuery(operations=ops, market=market, health=StaleMarketLink(), clock=lambda: afternoon).overview()
        assert got.state == "unknown"
        assert {"market:stale", "links:stale"} <= {item.id for item in got.concerns}
    after = TodayQuery(market=Market(), health=StaleMarketLink(), clock=lambda: NOW.replace(hour=16)).overview()
    assert after.state == "closed"
    assert not {"market:stale", "links:stale"}.intersection(item.id for item in after.concerns)


def test_confirmed_trading_day_keeps_monitoring_when_gateway_reports_holiday(tmp_path):
    class Holiday(Market):
        def overview(self):
            item = super().overview()
            schedule = item.schedule.model_copy(update={"is_trading_day": False, "is_open": False})
            return item.model_copy(update={"schedule": schedule, "live": item.live.model_copy(update={"stale": True})})

    class StaleLink:
        def link_samples(self, start):
            return [{"source": "market", "sampled_at_utc": NOW, "fresh": False}]

    ops = OperationsQuery(tmp_path, now=lambda: NOW, trading_days=lambda a, b: {DAY: True})
    got = TodayQuery(operations=ops, market=Holiday(), health=StaleLink(), clock=lambda: NOW).overview()
    assert got.is_trading_day is None and "冲突" in got.missing["calendar"]
    assert {"market:stale", "links:stale"} <= {item.id for item in got.concerns}


def test_account_observation_must_match_day_even_if_request_matches():
    class OldAccount(Trading):
        def live(self, day):
            item = super().live(day)
            observation = item.observation.model_copy(update={"at": NOW - timedelta(days=1)})
            return item.model_copy(update={"observation": observation})

    got = TodayQuery(trading=OldAccount(), clock=lambda: NOW).overview()
    assert got.kpis.account_total is None and got.kpis.account_at == NOW - timedelta(days=1)
    assert "观测" in got.missing["live"] and got.kill.state == "clear"


def test_today_and_market_share_same_seal_rate_definition_and_zero_denominator():
    """#850：市场页与今日页共用同一口径；零触板不可算（非 100%），未知不计入封板分子。"""
    import pytest
    from qsys.live.messages import MarketOverviewSnapshot
    from qsys.webapp.queries.market import MarketQuery
    from tests.webapp.test_webapp_market import FakeTransport, regime_frame

    for limit_up, touched, broken, unknown, exp_seal, exp_broken in [
        (0, 0, 0, 0, None, None),          # 零触板：绝不能算出 1.0
        (0, 3, 3, 0, 0.0, 1.0),            # 未曾封住
        (6, 10, 3, 1, 0.6, 0.3),           # 封后打开 + 未知：封板率 6/10，非 1 - 0.3
        (2, 4, 0, None, 0.5, 0.0),         # 旧快照未知为 None
        (5, 4, 0, 0, None, None),          # 异常计数：fail-closed
    ]:
        t = FakeTransport()
        t.keys["state:market_overview"] = MarketOverviewSnapshot(
            session=DAY, published_at=NOW, indices=[], valid_stock_count=100,
            advance_count=50, decline_count=40, flat_count=10,
            limit_up_count=limit_up, limit_down_count=1,
            touched_limit_up_count=touched, broken_board_count=broken,
            broken_board_rate=0.0 if touched == 0 else broken / touched,
            market_advance_ratio=0.55, market_median_return_1d=0.01,
            market_total_money=1e11, limit_up_unknown_count=unknown,
        ).model_dump_json()
        mq = MarketQuery(t, regime_source=lambda: regime_frame([]),
                         roster_source=frozenset, now=lambda: NOW, clock=lambda: 0.0)
        mkt = mq.overview().live.snapshot
        today_view = TodayQuery(market=mq, clock=lambda: NOW).overview()
        assert today_view.market_published_at == mkt.published_at
        assert today_view.kpis.touched_limit_up == touched
        assert today_view.kpis.broken_board == broken
        assert today_view.kpis.limit_up_unknown is unknown
        assert today_view.kpis.seal_ratio == mkt.seal_rate
        assert today_view.kpis.broken_board_ratio == mkt.broken_board_rate
        if exp_seal is None:
            assert today_view.kpis.seal_ratio is None and today_view.kpis.broken_board_ratio is None
        else:
            assert today_view.kpis.seal_ratio == pytest.approx(exp_seal)
            assert today_view.kpis.broken_board_ratio == pytest.approx(exp_broken)


def test_today_disk_concern_carries_source_time_and_aligns_ops_snapshot():
    """#855：当日磁盘告警携带来源与时刻并对齐 ops-snapshot；历史日与过期快照不伪造对齐。"""
    from types import SimpleNamespace
    from qsys.webapp.contracts.alerts import AlertCenter, AlertItem
    from qsys.webapp.contracts.operations import DiskInfo, NodeInfo, NodesView

    alert_at = NOW - timedelta(minutes=10)
    snap_at = NOW - timedelta(minutes=1)

    class _Alerts:
        def __init__(self, items):
            self._items = items

        def center(self, day):
            return AlertCenter(
                state="warning", day=day, window_start=day, window_end=day,
                unhandled=len(self._items), unhandled_critical=0, acknowledged=0, notices=0,
                items=self._items,
                trend=[], missing={},
            )

    def _item(key: str, subject: str, title: str = "磁盘警告") -> AlertItem:
        return AlertItem(
            key=key, subject=subject, source="health-observer",
            kind="incident", severity="WARNING", status="unhandled",
            first_at=alert_at, last_at=alert_at, resolved_at=None, count=1,
            title=title, detail="剩余 11.3 GiB", description=None, ack=None,
        )

    def _ops(stale: bool):
        nv = NodesView(
            captured_at=snap_at, ttl_seconds=300, stale=stale,
            nodes=[NodeInfo(
                id="linux", label="Linux 主节点", platform="linux", state="warning",
                cpu=[], memory=[], io=[],
                disks=[
                    DiskInfo(id="system", label="系统盘", mount="/", free_bytes=20 * 2**30,
                             total_bytes=100 * 2**30, fail_below_bytes=10 * 2**30, state="ok"),
                    DiskInfo(id="data", label="数据盘", mount="/data/qsys", free_bytes=int(11.1 * 2**30),
                             total_bytes=100 * 2**30, fail_below_bytes=10 * 2**30, state="warning"),
                ],
            )],
            links=[], processes=[], security=[], missing={},
        )
        return SimpleNamespace(nodes=lambda: nv, services=lambda _d: None)

    # 生产受管键（空 subject）精确匹配各自磁盘，不落入兜底张冠李戴
    got = TodayQuery(
        alerts=_Alerts([
            _item("infra.disk.system", "", "系统盘警告"),
            _item("infra.disk.data", "", "数据盘警告"),
            _item("infra.disk.free", "C:", "Windows C 盘警告"),
            _item("infra.disk.free", "/mnt/unknown", "未知盘警告"),
        ]),
        operations=_ops(stale=False),
        clock=lambda: NOW,
    ).overview()
    c_sys, c_data, c_win, c_unk = got.concerns
    assert c_sys.source == "health-observer" and c_sys.at == alert_at and c_sys.snapshot_at == snap_at
    assert "系统盘余 20.0 GiB" in (c_sys.snapshot_note or "") and "距失败线余 +10.0 GiB" in (c_sys.snapshot_note or "")
    assert c_data.snapshot_at == snap_at
    assert "数据盘余 11.1 GiB" in (c_data.snapshot_note or "") and "距失败线余 +1.1 GiB" in (c_data.snapshot_note or "")
    # Windows C: 与未知挂载点必须 fail-closed，绝不误对齐到 Linux 磁盘
    assert c_win.snapshot_at is None and c_win.snapshot_note is None
    assert c_unk.snapshot_at is None and c_unk.snapshot_note is None

    # 过期快照不伪造对齐
    stale_got = TodayQuery(alerts=_Alerts([_item("infra.disk.data", "")]), operations=_ops(stale=True), clock=lambda: NOW).overview()
    assert stale_got.concerns[0].snapshot_at is None and stale_got.concerns[0].snapshot_note is None

    # 历史日不拿当前快照冒充
    hist_got = TodayQuery(alerts=_Alerts([_item("infra.disk.data", "")]), operations=_ops(stale=False), clock=lambda: NOW).overview(DAY - timedelta(days=1))
    assert hist_got.concerns[0].snapshot_at is None and hist_got.concerns[0].snapshot_note is None


def test_today_propagates_order_query_scope_gaps_and_coexists_with_unknown_orders():
    """#865：独立提示未启用、不可读、错日、权限不足、阶段截断与未知缺证键，并保留已读未知委托及不重发提醒。"""
    from qsys.webapp.contracts.trading import TradingDisabled, TradingOrder

    def _unknown_order(oid: str = "u1") -> TradingOrder:
        return TradingOrder(
            id=oid, event_key="auction", symbol="600000.SH", side="buy", qty=100, remaining_qty=100,
            order_type="limit", limit_price=10.0, status="unknown", created_at=NOW, updated_at=None,
            broker_order_id=None, broker_accepted_at=None, unknown_no_retry=True, stages=[],
        )

    # 1) 完整空单（含常量 broker_accepted_at 说明及无关 fills 缺证）：无 orders:* concern 且不写 missing["orders"]
    class CleanEmptyOrders(Trading):
        def orders(self, day):
            return TradingOrders(
                day={"selected": day, "available": [day]}, orders=[], fills=[], rejects=[],
                missing={"broker_accepted_at": "券商受理时刻未记录时保持缺失", "fills": "成交日志读取失败"},
            )

    clean = TodayQuery(trading=CleanEmptyOrders(), market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert "orders" not in clean.missing
    assert not [c for c in clean.concerns if c.id.startswith("orders:")]

    # 2) trading=None（未装配）：写入 missing["orders"] 但不污染 concerns
    no_trading = TodayQuery(market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert no_trading.missing["orders"] == "委托查询未启用"
    assert not [c for c in no_trading.concerns if c.id.startswith("orders:")]

    # 3) TradingDisabled（已装配但未启用）：写 missing["orders"] + info 级 orders:disabled
    class DisabledOrders(Trading):
        def orders(self, day):
            return TradingDisabled()

    disabled = TodayQuery(trading=DisabledOrders(), market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert disabled.missing["orders"] == "委托查询未启用"
    c_dis = next(c for c in disabled.concerns if c.id == "orders:disabled")
    assert c_dis.severity == "info" and "不自动重发" in (c_dis.detail or "")

    # 4) 读取异常与日期不一致（即使错日带 unknown_no_retry 也绝不误报 orders:unknown）
    class BrokenOrders(Trading):
        def orders(self, day):
            raise PermissionError("denied")

    broken = TodayQuery(trading=BrokenOrders(), market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert broken.missing["orders"] == "查看日委托记录不可读"
    c_brk = next(c for c in broken.concerns if c.id == "orders:unavailable")
    assert c_brk.severity == "warning" and "不自动重发" in (c_brk.detail or "")

    class WrongDayOrders(Trading):
        def orders(self, day):
            other = day - timedelta(days=1)
            return TradingOrders(day={"selected": other, "available": [other]}, orders=[_unknown_order()], fills=[], rejects=[], missing={})

    wrong = TodayQuery(trading=WrongDayOrders(), market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert wrong.missing["orders"] == "委托记录与查看日不一致"
    assert {c.id for c in wrong.concerns if c.id.startswith("orders:")} == {"orders:unavailable"}

    # 5) 权限不足（空单）+ 未知缺证键（保守传播）
    class PermissionGapOrders(Trading):
        def orders(self, day):
            return TradingOrders(
                day={"selected": day, "available": [day]}, orders=[], fills=[], rejects=[],
                missing={"orders": "委托记录读取权限不足", "future_shard": "分片索引缺失"},
            )

    perm = TodayQuery(trading=PermissionGapOrders(), market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert "委托记录读取权限不足" in perm.missing["orders"] and "分片索引缺失" in perm.missing["orders"]
    c_perm = next(c for c in perm.concerns if c.id == "orders:incomplete")
    assert c_perm.severity == "warning" and "仅已读范围" in c_perm.label and "不自动重发" in (c_perm.detail or "")

    # 6) 阶段截断与实际未知委托并存：orders:unknown 与 orders:incomplete 独立并存
    class TruncatedWithUnknownOrders(Trading):
        def orders(self, day):
            return TradingOrders(
                day={"selected": day, "available": [day]}, orders=[_unknown_order()], fills=[], rejects=[],
                missing={"transitions": "阶段记录只读取最近 500 条，所选日可能不完整"},
            )

    both = TodayQuery(trading=TruncatedWithUnknownOrders(), market=Market(), health=Health(), clock=lambda: NOW).overview(DAY)
    assert "阶段记录只读取最近 500 条" in both.missing["orders"]
    by_id = {c.id: c for c in both.concerns if c.id.startswith("orders:")}
    assert set(by_id) == {"orders:unknown", "orders:incomplete"}
    assert "1 笔委托状态未知（仅已读范围）" == by_id["orders:unknown"].label
    assert "不自动重发" in (by_id["orders:unknown"].detail or "")
    assert "阶段记录只读取最近 500 条" in (by_id["orders:incomplete"].detail or "")
