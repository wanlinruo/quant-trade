"""今日运行组合查询；各来源独立失败，缺失不推算。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from qsys.ops.health import SHANGHAI
from qsys.ops.services import SERVICE_BY_ID
from qsys.webapp.contracts.operations import ServicesView
from qsys.webapp.contracts.today import (
    TodayConcern, TodayDisabled, TodayEvent, TodayKpis, TodayLink, TodayLinkPoint,
    TodayPhase, TodaySentimentPoint, TodayView,
)
from qsys.webapp.contracts.trading import LiveTradingOverview, TradingOrders, TradingRuns


TODAY_LINKS = ("agent", "market", "executor", "redis_rtt")
TODAY_SERVICE_LINKS = ("live-core", "watchdog")
LINK_POINT_MIN_INTERVAL = timedelta(minutes=2)


class TodayQuery:
    def __init__(self, *, trading=None, market=None, alerts=None, health=None,
                 operations=None, clock=lambda: datetime.now(SHANGHAI)) -> None:
        self.trading, self.market, self.alerts, self.health = trading, market, alerts, health
        self.operations = operations
        self.clock = clock

    def overview(self, selected: date | None = None) -> TodayView | TodayDisabled:
        if not any((self.trading, self.market, self.alerts, self.health)):
            return TodayDisabled()
        now = self.clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=SHANGHAI)
        day = selected or now.astimezone(SHANGHAI).date()
        live = self._call(self.trading, "live", day)
        orders = self._call(self.trading, "orders", day)
        runs = self._call(self.trading, "runs", day)
        market = self._call(self.market, "overview")
        alerts = self._call(self.alerts, "center", day)
        services = self._call(self.operations, "services", day)
        links = self._links(day)
        from qsys.webapp.queries.index_intraday import index_intraday
        intraday, why = index_intraday(self.health, day)
        missing: dict[str, str] = {} if intraday is not None else {"index_intraday": why or "指数分时不可用"}
        if not isinstance(live, LiveTradingOverview): missing["live"] = "实盘状态不可读或未启用"
        if market is None: missing["market"] = "市场状态不可读或未配置"
        if alerts is None: missing["alerts"] = "告警汇总不可读或未配置"
        if not links: missing["links"] = "所选日期没有链路采样"
        events = self._events(runs)
        kill = live.kill if isinstance(live, LiveTradingOverview) else None
        state, title = self._state(day, now, kill, market)
        concerns = self._concerns(alerts, orders, events, market, links, state)
        available = runs.day.available if isinstance(runs, TradingRuns) else [day]
        if day not in available: available = [day, *available]
        return TodayView(day=day, days=available, state=state, title=title, kill=kill, concerns=concerns,
                         kpis=self._kpis(live, market, links), phases=self._phases(day, now, events, services),
                         events=events, links=links, sentiment=self._sentiment(market),
                         index_intraday=intraday, missing=missing)

    @staticmethod
    def _call(obj, name: str, *args):
        if obj is None: return None
        try: return getattr(obj, name)(*args)
        except Exception: return None

    @staticmethod
    def _events(runs) -> list[TodayEvent]:
        if not isinstance(runs, TradingRuns): return []
        return [TodayEvent(event_key=r.event_key, phase=r.phase, scheduled_at=r.scheduled_at,
                           started_at=r.started_at, finished_at=r.finished_at, state=r.status,
                           summary=r.summary, detail=r.error or r.event_detail or r.note or None)
                for r in runs.runs]

    def _links(self, day: date) -> list[TodayLink]:
        if self.health is None: return []
        start = datetime.combine(day, time.min, SHANGHAI)
        end = start + timedelta(days=1)
        try:
            rows = self.health.link_samples(start)
        except Exception:
            rows = []
        grouped: dict[str, list[TodayLinkPoint]] = {}
        for r in rows:
            if r.get("source") not in TODAY_LINKS:
                continue   # 今日页只看心跳；redis_rtt 等往返时间在节点与链路页（#697）
            # 健康库存的是 UTC ISO 字符串（HealthStore.link_samples 原样返回），不是 datetime
            raw = r["sampled_at_utc"]
            at = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
            if at.tzinfo is None:
                continue  # 无时区的时刻无法判定归属交易日，不猜
            if at.astimezone(SHANGHAI).date() != day: continue
            grouped.setdefault(str(r["source"]), []).append(TodayLinkPoint(
                sampled_at=at, age_seconds=r.get("age_s"),
                threshold_seconds=r.get("threshold_s"), fresh=r.get("fresh")))
        # live-core / watchdog 没有单独心跳键，但 health-observer 已按真实进程或
        # Windows 任务状态留存历史观测。这里只把观测状态映射为时间轴颜色，年龄保持 null，
        # 不把进程状态冒充心跳延迟。
        for source in TODAY_SERVICE_LINKS:
            try:
                history = self.health.history(start, end, source)
            except Exception:
                continue
            for r in history:
                at = r.get("observed_at_utc")
                if not isinstance(at, datetime) or at.astimezone(SHANGHAI).date() != day:
                    continue
                state = str(r.get("state", "unknown"))
                fresh = True if state == "healthy" else False if state in ("degraded", "down") else None
                grouped.setdefault(source, []).append(TodayLinkPoint(
                    sampled_at=at, age_seconds=None, threshold_seconds=None, fresh=fresh))
        return [TodayLink(source=k, points=self._thin_link_points(v))
                for k, v in sorted(grouped.items())]

    @staticmethod
    def _thin_link_points(points: list[TodayLinkPoint]) -> list[TodayLinkPoint]:
        """保留首尾、状态变化和至多每两分钟一点，避免今日接口重复传输数千个像素级样本。"""
        ordered = sorted(points, key=lambda p: p.sampled_at)
        if len(ordered) <= 2:
            return ordered
        kept = [ordered[0]]
        for point in ordered[1:-1]:
            previous = kept[-1]
            if (point.fresh != previous.fresh
                    or point.sampled_at - previous.sampled_at >= LINK_POINT_MIN_INTERVAL):
                kept.append(point)
        if kept[-1].sampled_at != ordered[-1].sampled_at:
            kept.append(ordered[-1])
        return kept

    @staticmethod
    def _state(day, now, kill, market):
        if kill is not None and kill.state == "stopped": return "reduce_only", "停机闸已触发 · 仅允许减仓"
        if day != now.date(): return "closed", f"{day} 历史运行"
        schedule = getattr(market, "schedule", None)
        if schedule is not None and schedule.is_open: return "running", "运行中"
        if schedule is not None and schedule.is_trading_day and now.time() >= time(15, 30): return "closed", "已收盘"
        if schedule is not None: return "waiting", "等待交易时段"
        return "unknown", "运行状态未知"

    @staticmethod
    def _kpis(live, market, links):
        snap = market.live.snapshot if market and market.live and market.live.snapshot else None
        index = next((i for i in (snap.indices if snap else []) if i.symbol == "000001.SH" or "上证" in i.name), None)
        latest = [l.points[-1] for l in links if l.points]
        known = [p.age_seconds for p in latest if p.age_seconds is not None]
        return TodayKpis(
            account_total=live.observation.total_value if isinstance(live, LiveTradingOverview) else None,
            account_at=live.observation.at if isinstance(live, LiveTradingOverview) else None,
            index_name=index.name if index else None, index_price=index.price if index else None,
            # MarketIndexQuote.change_pct 的契约已经是比例（0.01 = 1%），不得再次除以 100。
            index_change_ratio=(index.change_pct if index else None),
            limit_up=snap.limit_up_count if snap else None, limit_down=snap.limit_down_count if snap else None,
            seal_ratio=(1 - snap.broken_board_rate if snap else None),
            link_max_age_seconds=max(known) if known else None,
            link_fresh=sum(p.fresh is True for p in latest) if latest else None,
            link_total=len(latest) if latest else None)

    @staticmethod
    def _concerns(alerts, orders, events, market, links, state):
        out = []
        if alerts is not None:
            for i in alerts.items:
                if i.status == "unhandled": out.append(TodayConcern(id=f"alert:{i.key}:{i.subject}", severity=i.severity.lower() if i.severity.lower() in ("critical", "warning", "info") else "unknown", label=i.title, detail=i.detail, page="alerts"))
        if isinstance(orders, TradingOrders):
            unknown = sum(o.unknown_no_retry for o in orders.orders)
            if unknown: out.append(TodayConcern(id="orders:unknown", severity="warning", label=f"{unknown} 笔委托状态未知", detail="按交易契约不自动重发", page="orders"))
        failed = sum(e.state == "failed" for e in events)
        if failed: out.append(TodayConcern(id="runs:failed", severity="critical", label=f"{failed} 个策略事件失败", detail=None, page="runs"))
        # 收盘或等待交易时段后，行情停止发布是正常终态；只有市场正在运行时才要求快照新鲜。
        if state == "running" and market and market.live and market.live.stale:
            out.append(TodayConcern(id="market:stale", severity="warning", label="市场快照已过期", detail=None, page="market"))
        # 行情网关在非交易时段停止发布是正常状态；其余链路（Redis、执行器、核心、watchdog）
        # 仍按真实采样判断。不能让正常收盘把整页染红。
        latest = [l.points[-1] for l in links
                  if l.points and (state == "running" or l.source != "market")]
        bad = sum(p.fresh is False for p in latest)
        if bad: out.append(TodayConcern(id="links:stale", severity="critical", label=f"{bad} 个链路采样过期", detail=None, page="nodes"))
        return out

    @staticmethod
    def _phases(day, now, events, services=None):
        defs = [("pre", "盘前", time(0), time(9, 25)), ("auction", "竞价", time(9, 25), time(9, 30)),
                ("intraday", "盘中", time(9, 30), time(15)), ("close", "收盘", time(15), time(15, 40)),
                ("evening", "晚间任务", time(15, 40), time(23, 59, 59))]
        out = []
        for ident, label, start, end in defs:
            mine = [e for e in events if e.scheduled_at and start <= e.scheduled_at.astimezone(SHANGHAI).time() < end]
            service_facts = TodayQuery._phase_service_facts(day, start, end, services)
            service_states = [state for state, _due in service_facts]
            completed = sum(e.state == "completed" for e in mine) + sum(
                state in ("ok", "warning", "fixed") for state in service_states)
            total = len(mine) + len(service_states)
            if any(e.state == "failed" for e in mine) or "failed" in service_states: state = "failed"
            elif "warning" in service_states: state = "warning"
            elif "running" in service_states: state = "running"
            elif total and completed == total: state = "ok"
            elif day < now.date() or (day == now.date() and now.time() >= end): state = "unknown"
            elif day == now.date() and start <= now.time() < end:
                overdue_unknown = any(value == "unknown" and due <= now.time()
                                      for value, due in service_facts)
                state = "unknown" if not total or overdue_unknown else "running"
            else: state = "not_started"
            out.append(TodayPhase(id=ident, label=label, time_label=f"{start:%H:%M}–{end:%H:%M}", state=state, completed=completed, recorded=total))
        return out

    @staticmethod
    def _phase_service_facts(day, start, end, services) -> list[tuple[str, time]]:
        """从受管服务登记表与所选日 ServiceRun 单元格取得阶段任务，不从时间或文件名猜结果。"""
        if not isinstance(services, ServicesView):
            return []
        states = []
        for row in services.services:
            spec = SERVICE_BY_ID.get(row.id)
            if spec is None or spec.kind != "timer" or spec.due is None:
                continue
            # 交易日任务只有规范 trade_cal 明确为开市才纳入；日历缺行时不猜。
            if spec.cadence == "daily" and services.trading_days.get(day) is not True:
                continue
            due = time.fromisoformat(spec.due)
            if not start < due <= end:
                continue
            cell = next((item for item in row.cells if item.day == day), None)
            if cell is not None and cell.state != "not_due":
                states.append((cell.state, due))
        return states

    @staticmethod
    def _sentiment(market):
        regime = market.regime if market and market.regime else []
        return [TodaySentimentPoint(day=r.dt, limit_up=r.limit_up_count, limit_down=r.limit_down_count,
                                    broken_board_ratio=r.broken_board_rate,
                                    prior_limitup_return_ratio=r.prior_limitup_nextday_return_mean)
                for r in regime[-20:]]
