"""今日运行组合查询；各来源独立失败，缺失不推算。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from qsys.ops.health import SHANGHAI
from qsys.ops.services import SERVICE_BY_ID
from qsys.paper.quotes import build_market_schedule
from qsys.webapp.contracts.operations import NodesView, ServicesView
from qsys.webapp.contracts.today import (
    TodayConcern, TodayDisabled, TodayEvent, TodayKpis, TodayLink, TodayLinkPoint,
    TodayPhase, TodaySentimentPoint, TodayView,
)
from qsys.webapp.contracts.trading import LiveTradingOverview, TradingDisabled, TradingOrders, TradingRuns
from qsys.webapp.queries.market import compute_limit_up_rates


TODAY_LINKS = ("agent", "market", "executor", "redis_rtt")
TODAY_SERVICE_LINKS = ("live-core", "watchdog")
LINK_POINT_MIN_INTERVAL = timedelta(minutes=2)
# 明确与委托列表及未决状态判定无关的 missing 键；其余键一律保守传播，防止新缺证键静默漏报（#865）。
_ORDER_NON_SCOPE_MISSING_KEYS = frozenset({"broker_accepted_at", "fills", "rejects"})
_ORDER_PRIMARY_MISSING_KEYS = ("live_store", "orders", "transitions")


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
        now = now.astimezone(SHANGHAI)
        day = selected or now.date()
        live = self._call(self.trading, "live", day)
        orders = self._call(self.trading, "orders", day)
        runs = self._call(self.trading, "runs", day)
        market = self._call(self.market, "overview")
        alerts = self._call(self.alerts, "center", day)
        services = self._call(self.operations, "services", day)
        nodes = self._call(self.operations, "nodes") if day == now.date() else None
        links = self._links(day)
        from qsys.webapp.queries.index_intraday import index_intraday
        missing: dict[str, str] = {}
        schedule = market.schedule if market else None
        if day != now.date() or (schedule and schedule.checked_at.date() != day):
            schedule = None
        calendar = self._calendar(day, services, missing)
        trading_day = calendar
        if schedule and calendar is not None and (
                schedule.is_trading_day != calendar or (schedule.is_open and not calendar)):
            missing["calendar"] = "交易日历与当前行情时段冲突"
            trading_day = None
        intraday, why = index_intraday(self.health, day, closed=trading_day is False)
        if why:
            missing["index_intraday"] = why
        # session 由聚合器按发布时间写入，不是单个指数的原始报价时间。
        snap = market.live.snapshot if market and market.live else None
        same_day = snap if snap and snap.session == day else None
        if market is None:
            missing["market"] = "市场状态不可读或未配置"
        elif snap is None:
            missing["market"] = "未取得市场快照"
        elif same_day is None:
            missing["market"] = f"快照属于 {snap.session}，没有 {day} 的同日快照"
        sentiment = self._sentiment(market, day)
        if market is None or market.regime is None:
            missing["sentiment"] = "市场情绪定版数据不可读"
        elif not sentiment:
            missing["sentiment"] = "已读取的定版数据中没有查看日或此前的记录"
        # 当日风险不依赖账户日期校验；回看时不能拿当前闸替代历史。
        kill = live.kill if isinstance(live, LiveTradingOverview) and (
            day == now.date() or live.day.selected == day) else None
        if not isinstance(live, LiveTradingOverview):
            missing["live"] = "实盘状态不可读或未启用"
        elif live.day.selected != day:
            missing["live"] = "账户与查看日不一致"
            live = None
        elif live.observation.at is None or live.observation.at.date() != day:
            missing["live"] = "缺少查看日的账户观测"
        if alerts is None: missing["alerts"] = "告警汇总不可读或未配置"
        if not links: missing["links"] = "所选日期没有链路采样"
        if not isinstance(runs, TradingRuns) or runs.day.selected != day:
            missing["runs"] = "查看日策略记录不可读或未启用"
            runs = None
        elif "runs" in runs.missing:
            missing["runs"] = runs.missing["runs"]
        events = self._events(runs)
        # 网关的时段消息可能停留在午休或盘中。沿用发布方的窗口，不能把应监测当成已运行。
        open_day = calendar is True or bool(schedule and (schedule.is_trading_day or schedule.is_open))
        monitoring = day == now.date() and open_day and build_market_schedule(
            now.replace(tzinfo=None), [day]).is_open
        state, title = self._state(day, now, kill, schedule, trading_day, monitoring)
        stale = monitoring and (same_day is None or market.live.stale)
        order_concerns = self._orders_scope(self.trading, orders, day, missing)
        concerns = self._concerns(alerts, orders, events, links, monitoring, stale, nodes, order_concerns=order_concerns)
        available = runs.day.available if isinstance(runs, TradingRuns) else [day]
        if day not in available: available = [day, *available]
        return TodayView(day=day, days=available, state=state, title=title, kill=kill, concerns=concerns,
                         is_trading_day=trading_day, market_session=snap.session if snap else None,
                         market_published_at=snap.published_at if snap else None,
                         index_not_due=intraday is None and why is None,
                         kpis=self._kpis(live, same_day, links, "live" not in missing),
                         phases=self._phases(day, now, events, services, trading_day),
                         events=events, links=links, sentiment=sentiment,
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
    def _calendar(day, services, missing):
        if not isinstance(services, ServicesView) or services.selected_day != day:
            missing["calendar"] = "未取得查看日的交易日历"
            return None
        if "cache_stale" in services.missing:
            missing["calendar"] = services.missing["cache_stale"]
            return None
        value = services.trading_days.get(day)
        if value is None:
            missing["calendar"] = services.missing.get("calendar", "交易日历缺少查看日")
        return value

    @staticmethod
    def _state(day, now, kill, schedule, trading_day, monitoring):
        if kill is not None and kill.state == "stopped": return "reduce_only", "停机闸已触发 · 仅允许减仓"
        if trading_day is False: return "closed", "休市"
        if day < now.date(): return "closed", f"{day} 历史运行"
        if day > now.date(): return "waiting", "尚未到查看日"
        if monitoring:
            if schedule and schedule.is_open: return "running", "运行中"
            return "unknown", "行情时段状态待核实"
        if schedule is not None and schedule.is_trading_day and now.time() >= time(15, 30): return "closed", "已收盘"
        if schedule is not None and schedule.is_trading_day: return "waiting", "等待交易时段"
        return "unknown", "运行状态未知"

    @staticmethod
    def _kpis(live, snap, links, account_matches):
        index = next((i for i in (snap.indices if snap else []) if i.symbol == "000001.SH" or "上证" in i.name), None)
        latest = [l.points[-1] for l in links if l.points]
        known = [p.age_seconds for p in latest if p.age_seconds is not None]
        seal_ratio, broken_ratio = compute_limit_up_rates(snap) if snap else (None, None)
        return TodayKpis(
            account_total=live.observation.total_value if account_matches else None,
            account_at=live.observation.at if isinstance(live, LiveTradingOverview) else None,
            index_name=index.name if index else None, index_price=index.price if index else None,
            # MarketIndexQuote.change_pct 的契约已经是比例（0.01 = 1%），不得再次除以 100。
            index_change_ratio=(index.change_pct if index else None),
            limit_up=snap.limit_up_count if snap else None, limit_down=snap.limit_down_count if snap else None,
            touched_limit_up=snap.touched_limit_up_count if snap else None,
            broken_board=snap.broken_board_count if snap else None,
            limit_up_unknown=snap.limit_up_unknown_count if snap else None,
            seal_ratio=seal_ratio, broken_board_ratio=broken_ratio,
            link_max_age_seconds=max(known) if known else None,
            link_fresh=sum(p.fresh is True for p in latest) if latest else None,
            link_total=len(latest) if latest else None)

    @staticmethod
    def _fmt_bytes(value: int) -> str:
        gib = value / 2**30
        if gib >= 1:
            return f"{gib:.1f} GiB"
        mib = round(value / 2**20)
        return "< 1 MiB" if value > 0 and mib == 0 else f"{mib} MiB"

    @classmethod
    def _disk_snapshot_align(cls, nodes: NodesView | None, key: str, subject: str) -> tuple[datetime | None, str | None]:
        """为当日 Linux 磁盘告警精确对齐同一份 ops-snapshot 采样；无法精确匹配、过期或 Windows 盘 fail-closed 返回 None。"""
        if not isinstance(nodes, NodesView) or nodes.stale:
            return None, None
        key_low = key.strip().lower()
        subj_low = subject.strip().lower()
        combined = f"{key_low} {subj_low}"
        # Windows 磁盘告警不与 Linux ops-snapshot captured_at 对齐，防止张冠李戴
        if any(tok in combined for tok in ("windows", "c:", ":\\")):
            return None, None
        if not ("disk" in key_low or "storage" in key_low):
            return None, None
        linux = next((n for n in nodes.nodes if n.platform == "linux"), None)
        if linux is None or not linux.disks:
            return None, None

        # 1) 优先按生产受管告警键精确识别（infra.disk.system / infra.disk.data 的 subject 通常为空）
        target_id: str | None = None
        if key_low == "infra.disk.system" or key_low.endswith(".disk.system"):
            target_id = "system"
        elif key_low == "infra.disk.data" or key_low.endswith(".disk.data"):
            target_id = "data"
        elif key_low == "infra.disk.extra":
            target_id = "extra"

        chosen = None
        if target_id is not None:
            chosen = next((d for d in linux.disks if d.id.lower() == target_id), None)
        elif subj_low:
            if subj_low in ("/", "root", "system"):
                chosen = next((d for d in linux.disks if d.id.lower() == "system" or d.mount == "/"), None)
            else:
                for d in linux.disks:
                    mount_low = (d.mount or "").lower()
                    if subj_low == d.id.lower() or (mount_low and mount_low != "/" and (subj_low == mount_low or subj_low.startswith(mount_low + "/") or mount_low.startswith(subj_low + "/"))):
                        chosen = d
                        break

        # 无法精确匹配到具体磁盘时 fail-closed，绝不盲目兜底到其他磁盘
        if chosen is None or chosen.free_bytes is None or chosen.state == "unknown":
            return None, None
        free_str = cls._fmt_bytes(chosen.free_bytes)
        if chosen.fail_below_bytes is not None:
            delta = chosen.free_bytes - chosen.fail_below_bytes
            if delta == 0:
                hr = "恰好在失败线上（0 MiB）"
            elif delta > 0:
                hr = f"距失败线余 +{cls._fmt_bytes(delta)}"
            else:
                hr = f"低于失败线 {cls._fmt_bytes(-delta)}"
            return nodes.captured_at, f"ops-snapshot 同源：{chosen.label}余 {free_str}（{hr}）"
        return nodes.captured_at, f"ops-snapshot 同源：{chosen.label}余 {free_str}"

    @staticmethod
    def _orders_scope(trading, orders, day: date, missing: dict[str, str]) -> list[TodayConcern]:
        """独立解析委托查询缺证与未决统计范围；未启用/不可读/截断均显式提示并保留已读未知委托（#865）。"""
        if trading is None:
            missing["orders"] = "委托查询未启用"
            return []
        if isinstance(orders, TradingDisabled):
            missing["orders"] = "委托查询未启用"
            return [TodayConcern(
                id="orders:disabled", severity="info", label="委托查询未启用",
                detail="未核查未知委托，按交易契约遇到未知状态不自动重发", page="orders",
            )]
        if not isinstance(orders, TradingOrders):
            missing["orders"] = "查看日委托记录不可读"
            return [TodayConcern(
                id="orders:unavailable", severity="warning", label="委托记录不可读",
                detail="未决与未知委托统计缺失，按交易契约遇到未知状态不自动重发", page="orders",
            )]
        if orders.day.selected != day:
            missing["orders"] = "委托记录与查看日不一致"
            return [TodayConcern(
                id="orders:unavailable", severity="warning", label="委托记录与查看日不一致",
                detail="未决与未知委托统计缺失，按交易契约遇到未知状态不自动重发", page="orders",
            )]

        reasons: list[str] = []
        seen_reasons: set[str] = set()
        raw_missing = orders.missing or {}
        ordered_keys = [
            *(k for k in _ORDER_PRIMARY_MISSING_KEYS if k in raw_missing),
            *sorted(k for k in raw_missing if k not in _ORDER_PRIMARY_MISSING_KEYS and k not in _ORDER_NON_SCOPE_MISSING_KEYS),
        ]
        for key in ordered_keys:
            text = str(raw_missing.get(key) or "").strip()
            if text and text not in seen_reasons:
                seen_reasons.add(text)
                reasons.append(text)
        order_gap = "；".join(reasons)

        out: list[TodayConcern] = []
        unknown = sum(o.unknown_no_retry for o in orders.orders)
        if unknown:
            out.append(TodayConcern(
                id="orders:unknown", severity="warning",
                label=f"{unknown} 笔委托状态未知（仅已读范围）" if order_gap else f"{unknown} 笔委托状态未知",
                detail="按交易契约不自动重发", page="orders",
            ))
        if order_gap:
            missing["orders"] = order_gap
            out.append(TodayConcern(
                id="orders:incomplete", severity="warning",
                label="委托与未决统计不完整（仅已读范围）",
                detail=f"{order_gap}；按交易契约未知状态不自动重发", page="orders",
            ))
        return out

    @classmethod
    def _concerns(cls, alerts, orders, events, links, monitoring, stale, nodes=None, order_concerns=None):
        out = []
        if alerts is not None:
            for i in alerts.items:
                if i.status == "unhandled":
                    snap_at, snap_note = cls._disk_snapshot_align(nodes, i.key, i.subject)
                    out.append(TodayConcern(
                        id=f"alert:{i.key}:{i.subject}",
                        severity=i.severity.lower() if i.severity.lower() in ("critical", "warning", "info") else "unknown",
                        label=i.title, detail=i.detail, page="alerts",
                        at=i.last_at, source=i.source,
                        snapshot_at=snap_at, snapshot_note=snap_note,
                    ))
        if order_concerns is not None:
            out.extend(order_concerns)
        elif isinstance(orders, TradingOrders):
            unknown = sum(o.unknown_no_retry for o in orders.orders)
            if unknown: out.append(TodayConcern(id="orders:unknown", severity="warning", label=f"{unknown} 笔委托状态未知", detail="按交易契约不自动重发", page="orders"))
        failed = sum(e.state == "failed" for e in events)
        if failed: out.append(TodayConcern(id="runs:failed", severity="critical", label=f"{failed} 个策略事件失败", detail=None, page="runs"))
        # 收盘或等待交易时段后，行情停止发布是正常终态；只有市场正在运行时才要求快照新鲜。
        if stale:
            out.append(TodayConcern(id="market:stale", severity="warning", label="市场快照已过期", detail=None, page="market"))
        # 行情网关在非交易时段停止发布是正常状态；其余链路（Redis、执行器、核心、watchdog）
        # 仍按真实采样判断。不能让正常收盘把整页染红。
        latest = [l.points[-1] for l in links
                  if l.points and (monitoring or l.source != "market")]
        bad_pts = [p for p in latest if p.fresh is False]
        if bad_pts:
            out.append(TodayConcern(
                id="links:stale", severity="critical", label=f"{len(bad_pts)} 个链路采样过期",
                detail=None, page="nodes",
                at=max(p.sampled_at for p in bad_pts), source="health-observer",
            ))
        return out

    @staticmethod
    def _phases(day, now, events, services=None, trading_day=None):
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
            elif not total and trading_day is False and ident != "evening": state = "not_due"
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
        if not isinstance(services, ServicesView) or services.selected_day != day:
            return []
        states = []
        for row in services.services:
            spec = SERVICE_BY_ID.get(row.id)
            if spec is None or spec.kind != "timer" or spec.due is None:
                continue
            due = time.fromisoformat(spec.due)
            if not start < due <= end:
                continue
            cell = next((item for item in row.cells if item.day == day), None)
            if cell is None or cell.state == "not_due":
                continue
            # 日历仅决定是否预期执行，不能抹掉已观测的失败或告警。
            if (spec.cadence == "daily" and services.trading_days.get(day) is not True
                    and cell.state == "unknown" and cell.run_id is None):
                continue
            states.append((cell.state, due))
        return states

    @staticmethod
    def _sentiment(market, day):
        regime = [r for r in market.regime if r.dt <= day] if market and market.regime else []
        return [TodaySentimentPoint(day=r.dt, limit_up=r.limit_up_count, limit_down=r.limit_down_count,
                                    broken_board_ratio=r.broken_board_rate,
                                    prior_limitup_return_ratio=r.prior_limitup_nextday_return_mean)
                for r in regime[-20:]]
