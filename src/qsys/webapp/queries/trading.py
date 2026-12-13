"""交易组只读查询（#662 计划 06c）。

直接读取领域存储，不依赖旧页面视图。没有事实就保留 ``None``，不从资产跳变推收益，
不从成交时刻反推券商受理时刻，也不把缺失对账补成一致。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import json
import os

import structlog
from fastapi import HTTPException

from qsys.live.config import RiskConfig
from qsys.live.kill_review import KillReview
from qsys.live.messages import AccountSnapshot, Heartbeat
from qsys.ops.daily_report import build_daily_report
from qsys.webapp.contracts.shell import KillStatus
from qsys.webapp.contracts.trading import (
    EquityPoint, KillReviewInfo, KillReviewItemInfo, LiveTradingOverview, MoneyObservation,
    OrderStage, PaperAccountDetail, PaperAccountRow, PaperAccounts, PaperBacktestPoint, PaperEquityPoint,
    ReconciliationRecord, ReconCell, RiskLimit, RunBinding, StrategyRunInfo, KillEventInfo, AccountPoint, TradingDayInfo,
    TradingDisabled, TradingFill, TradingHeartbeat, TradingOrder, TradingOrders,
    TradingPosition, TradingReconciliation, TradingReject, TradingRuns,
)
from qsys.webapp.queries.shell import build_status

log = structlog.get_logger(__name__)
REVIEW_MAX_AGE_SECONDS = 300.0
UNKNOWN_NO_RETRY = frozenset({"unknown", "dispatch:unknown"})
# 模拟账户列表迷你图取最近 40 个交易日（原型“近 40 日净值”）
PAPER_NAV_DAYS = 40
ORDER_WINDOW = 1000
ORDER_TABLES = {"orders": "委托", "transitions": "委托阶段", "fills": "成交", "rejects": "风控拦截"}


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _day(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _local_day(at: datetime) -> date:
    """快照时刻所在的上海交易日（带时区时先换算，不按 UTC 日期取）。"""
    if at.tzinfo is not None:
        from zoneinfo import ZoneInfo
        at = at.astimezone(ZoneInfo("Asia/Shanghai"))
    return at.date()


def _mask(value: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    tail = value[-6:] if len(value) >= 6 else value
    return "••••••" + tail


class TradingQuery:
    def __init__(self, *, journal=None, store=None, transport=None, heartbeat_prefix: str = "state:heartbeat",
                 account_key: str = "state:account", heartbeat_max_age: float = 90.0, kill_reader=None,
                 risk: RiskConfig | None = None, paper=None, review_path: Path | None = None,
                 live_mode: bool = True,
                 workbench=None, backtests=None,
                 names: Callable[[str, date], str] | None = None,
                 pre_close: Callable[[Sequence[str], date], dict[str, tuple[date, float]]] | None = None,
                 lineage: Callable[[], Any] | None = None,
                 live_release: Path | None = None,
                 alert_roots: Sequence[Path] = (),
                 health=None,
                 clock: Callable[[], datetime] = datetime.now) -> None:
        self.names, self.pre_close = names, pre_close
        self.lineage, self.live_release = lineage, live_release
        self.alert_roots = tuple(Path(r) for r in alert_roots)
        self.health = health  # HealthStoreReader：急停事件与账户分时（#709 B1/B2）
        self.journal, self.store, self.transport = journal, store, transport
        self.heartbeat_prefix, self.account_key = heartbeat_prefix, account_key
        self.heartbeat_max_age, self.kill_reader = heartbeat_max_age, kill_reader
        self.risk, self.paper = risk or RiskConfig(), paper
        self.live_mode = live_mode
        self.workbench, self.backtests = workbench, backtests
        self.review_path, self.clock = review_path, clock

    def _sessions(self, missing: dict[str, str] | None = None) -> list[date]:
        try:
            return self.journal.sessions() if self.journal is not None else []
        except Exception as exc:  # noqa: BLE001
            if missing is not None:
                missing["heatmap"] = "对账会话列表读取失败"
            log.info("webapp.trading.sessions_unavailable", error_type=type(exc).__name__)
            return []

    def _days(self, selected: date | None, missing: dict[str, str] | None = None) -> TradingDayInfo:
        available = self._sessions(missing)
        return TradingDayInfo(selected=selected or (available[-1] if available else self.clock().date()),
                              available=list(reversed(available[-60:])))

    def _kill(self) -> KillStatus:
        try:
            raw = self.kill_reader.read() if self.kill_reader is not None else None
        except Exception:  # noqa: BLE001
            raw = None
        return build_status(raw, self.clock()).kill

    def _account(self) -> AccountSnapshot | None:
        if self.transport is None:
            return None
        try:
            raw = self.transport.get_key(self.account_key)
            return AccountSnapshot.model_validate_json(raw) if raw else None
        except Exception:  # noqa: BLE001
            return None

    def _heartbeat(self, source: str) -> Heartbeat | None:
        if self.transport is None:
            return None
        try:
            raw = self.transport.get_key(f"{self.heartbeat_prefix}:{source}")
            beat = Heartbeat.model_validate_json(raw) if raw else None
            return beat if beat is not None and beat.source == source else None
        except Exception:  # noqa: BLE001
            return None

    def _heartbeats(self) -> list[TradingHeartbeat]:
        now = self.clock()
        rows: list[TradingHeartbeat] = []
        for source in ("core", "agent", "market"):
            beat = self._heartbeat(source)
            if beat is None:
                rows.append(TradingHeartbeat(source=source, at=None, age_seconds=None,
                                             threshold_seconds=None, fresh=None, detail="心跳不可读"))
                continue
            try:
                age = (now - beat.at).total_seconds()
            except TypeError:
                age = (now.replace(tzinfo=None) - beat.at.replace(tzinfo=None)).total_seconds()
            threshold = beat.expected_interval_s * 3 if beat.expected_interval_s else self.heartbeat_max_age
            rows.append(TradingHeartbeat(source=source, at=beat.at, age_seconds=round(age, 3),
                                         threshold_seconds=threshold, fresh=-1 <= age <= threshold,
                                         detail=beat.phase))
        return rows

    def _chain_heartbeats(self, day: date) -> list[TradingHeartbeat]:
        """委托链四段；历史日只用观察库留存，不拿当前心跳冒充历史。"""
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
        start = datetime.combine(day, datetime.min.time(), tz)
        end = start + timedelta(days=1)
        samples: list[dict[str, Any]] = []
        if self.health is not None:
            try:
                samples = [r for r in self.health.link_samples(start)
                           if _parse_time(r.get("sampled_at_utc")) is not None
                           and _local_day(_parse_time(r["sampled_at_utc"])) == day
                           and r.get("source") in {"redis_rtt", "agent", "executor"}]
            except Exception as exc:  # noqa: BLE001
                log.info("webapp.trading.link_samples_unavailable", error_type=type(exc).__name__)
        latest = {source: next((r for r in reversed(samples) if r.get("source") == source), None)
                  for source in ("redis_rtt", "agent", "executor")}

        core: TradingHeartbeat | None = None
        if self.health is not None:
            try:
                history = self.health.history(start, end, "live-core")
                if history:
                    row = history[-1]
                    observed = _parse_time(row.get("observed_at_utc"))
                    beat = _parse_time(row.get("last_beat_at_utc"))
                    age = ((observed - beat).total_seconds()
                           if observed is not None and beat is not None else None)
                    core = TradingHeartbeat(
                        source="core", at=beat or observed, age_seconds=age,
                        threshold_seconds=row.get("down_after_s"),
                        fresh=True if row.get("state") == "healthy" else
                              False if row.get("state") in {"degraded", "down"} else None,
                        detail=str(row.get("reason_code") or "") or None)
            except Exception as exc:  # noqa: BLE001
                log.info("webapp.trading.core_history_unavailable", error_type=type(exc).__name__)
        if core is None and day == _local_day(self.clock()):
            core = next((r for r in self._heartbeats() if r.source == "core"), None)
        if core is None:
            core = TradingHeartbeat(source="core", at=None, age_seconds=None,
                                    threshold_seconds=None, fresh=None, detail="该日没有核心心跳留存")

        rows = [core]
        for source in ("redis_rtt", "agent", "executor"):
            row = latest[source]
            if row is None:
                if day == _local_day(self.clock()) and source in {"agent", "executor"}:
                    agent = self._heartbeat("agent")
                    if agent is not None:
                        if source == "agent":
                            try:
                                age = (self.clock() - agent.at).total_seconds()
                            except TypeError:
                                age = (self.clock().replace(tzinfo=None) - agent.at.replace(tzinfo=None)).total_seconds()
                            threshold = (agent.expected_interval_s * 3
                                         if agent.expected_interval_s else self.heartbeat_max_age)
                            rows.append(TradingHeartbeat(
                                source=source, at=agent.at, age_seconds=round(age, 3),
                                threshold_seconds=threshold, fresh=-1 <= age <= threshold,
                                detail=agent.phase))
                            continue
                        if agent.executor_heartbeat_at is not None:
                            from qsys.agent.qmt.port import EXECUTOR_FRESH_MS
                            age = (agent.at - agent.executor_heartbeat_at).total_seconds()
                            threshold = EXECUTOR_FRESH_MS / 1000
                            rows.append(TradingHeartbeat(
                                source=source, at=agent.executor_heartbeat_at,
                                age_seconds=round(age, 3), threshold_seconds=threshold,
                                fresh=-1 <= age <= threshold, detail=None,
                                version=agent.executor_epoch))
                            continue
                rows.append(TradingHeartbeat(source=source, at=None, age_seconds=None,
                                             threshold_seconds=None, fresh=None,
                                             detail="该日没有链路采样"))
                continue
            details = row.get("details") or {}
            rows.append(TradingHeartbeat(
                source=source, at=_parse_time(row.get("beat_at_utc")),
                age_seconds=row.get("age_s"), threshold_seconds=row.get("threshold_s"),
                fresh=row.get("fresh"), detail=None,
                version=(str(details.get("epoch")) if source == "executor" and details.get("epoch") else None)))
        return rows

    def _historical_risks(self, point: AccountPoint | None,
                          orders: list[dict[str, Any]] | None) -> list[RiskLimit]:
        """历史只展示能由留存总额和当日委托确定的两项；持仓/日亏损保持未知。"""
        total = point.total_value if point else None
        gross = (point.market_value / total
                 if point and point.market_value is not None and total else None)
        order_values = [int(o["qty"]) * float(o["limit_price"])
                        for o in (orders or []) if o.get("limit_price") is not None]
        maximum_order = max(order_values) if order_values else (0.0 if orders == [] else None)

        def row(id: str, label: str, value: float | None, limit: float, unit: str) -> RiskLimit:
            ratio = value / limit if value is not None and limit else None
            state = ("unknown" if value is None else "blocked" if value > limit else
                     "warning" if ratio is not None and ratio >= .7 else "ok")
            return RiskLimit(id=id, label=label, value=value, limit=limit, ratio=ratio,
                             unit=unit, state=state)  # type: ignore[arg-type]
        return [
            row("max_position_weight", "单票占比", None, self.risk.max_position_weight, "ratio"),
            row("max_gross_exposure", "总敞口", gross, self.risk.max_gross_exposure, "ratio"),
            row("max_daily_loss", "单日亏损", None, self.risk.max_daily_loss, "ratio"),
            row("max_order_value", "单笔委托", maximum_order, self.risk.max_order_value, "yuan"),
        ]

    def _risk_rows(self, account: AccountSnapshot | None, positions: list[TradingPosition],
                   orders: list[dict[str, Any]] | None) -> list[RiskLimit]:
        total = account.total_asset if account else None
        gross = (account.market_value / total) if account and total else None
        weights = [p.market_value / total for p in positions
                   if p.market_value is not None and total]
        max_weight = max(weights) if weights else (0.0 if total and not positions else None)
        order_values = [o["qty"] * o["limit_price"] for o in (orders or []) if o.get("limit_price") is not None]
        maximum_order = max(order_values) if order_values else (0.0 if orders == [] else None)

        def row(id: str, label: str, value: float | None, limit: float, unit: str) -> RiskLimit:
            ratio = value / limit if value is not None and limit else None
            state = ("unknown" if value is None else "blocked" if value > limit else
                     "warning" if ratio is not None and ratio >= .7 else "ok")
            return RiskLimit(id=id, label=label, value=value, limit=limit, ratio=ratio,
                             unit=unit, state=state)  # type: ignore[arg-type]

        return [
            row("max_position_weight", "单票占比", max_weight, self.risk.max_position_weight, "ratio"),
            row("max_gross_exposure", "总敞口", gross, self.risk.max_gross_exposure, "ratio"),
            row("max_daily_loss", "单日亏损", None, self.risk.max_daily_loss, "ratio"),
            row("max_order_value", "单笔委托", maximum_order, self.risk.max_order_value, "yuan"),
        ]

    def _live_rows(self, table: str, missing: dict[str, str] | None = None) -> list[dict[str, Any]]:
        if self.store is None:
            if missing is not None:
                missing[table] = f"{ORDER_TABLES[table]}状态库未配置"
            return []
        try:
            if missing is None:
                return self.store.read_rows(table)
            # 先按全库时间倒序取窗，再按日筛选。多读一行区分恰好满窗和被截断。
            rows = self.store.read_rows(table, limit=ORDER_WINDOW + 1)
            if len(rows) > ORDER_WINDOW:
                missing[table] = f"{ORDER_TABLES[table]}只读取最近 {ORDER_WINDOW} 条，所选日可能不完整"
            return rows[:ORDER_WINDOW]
        except Exception as exc:  # noqa: BLE001
            if missing is not None:
                reason = "读取权限不足" if isinstance(exc, PermissionError) else "读取失败"
                missing[table] = ORDER_TABLES[table] + reason
            log.info("webapp.trading.live_store_unavailable", table=table, error_type=type(exc).__name__)
            return []

    def _position_facts(self, symbols: list[str], as_of: date
                        ) -> tuple[dict[str, str], dict[str, tuple[date, float]]]:
        """持仓名称与昨收只是展示辅助：读不到就留空，不影响持仓本身。"""
        names: dict[str, str] = {}
        closes: dict[str, tuple[date, float]] = {}
        if not symbols:
            return names, closes
        if self.names is not None:
            for symbol in symbols:
                try:
                    if name := self.names(symbol, as_of):
                        names[symbol] = name
                except Exception as exc:  # noqa: BLE001
                    log.info("webapp.trading.name_unavailable", error_type=type(exc).__name__)
                    break
        if self.pre_close is not None:
            try:
                closes = self.pre_close(symbols, as_of)
            except Exception as exc:  # noqa: BLE001
                log.info("webapp.trading.pre_close_unavailable", error_type=type(exc).__name__)
        return names, closes

    def live(self, selected: date | None) -> LiveTradingOverview | TradingDisabled:
        if not self.live_mode or (self.journal is None and self.transport is None and self.store is None):
            return TradingDisabled()
        days = self._days(selected)
        target = days.selected or _local_day(self.clock())
        historical = target != _local_day(self.clock())
        missing: dict[str, str] = {"return_ratio": "缺少完整资金变动流水，不从总资产跳变计算收益"}
        intraday = self._intraday(target, missing)
        account = self._account()
        state = self._live_rows("state")
        positions_raw = self._live_rows("positions")
        orders = self._live_rows("orders", missing)
        complete = "orders" not in missing
        selected_orders = [o for o in orders if _day(o.get("created_at")) == target]
        pending_sell: dict[str, int] = defaultdict(int)
        for o in orders:
            if o.get("side") == "sell" and int(o.get("remaining_qty") or 0) > 0:
                pending_sell[str(o.get("symbol"))] += int(o["remaining_qty"])
        positions = []
        as_of = (_local_day(account.at) if account is not None
                 else (_day(state[0].get("updated_at")) if state else None)) or self.clock().date()
        symbols = (sorted(s for s, p in account.positions.items() if p.total_qty != 0) if account is not None
                   else [str(p["symbol"]) for p in positions_raw])
        names, closes = self._position_facts(symbols, as_of)
        if account is not None:
            positions = [TradingPosition(
                symbol=symbol, name=names.get(symbol), total_qty=p.total_qty, available_qty=p.available_qty,
                avg_cost=p.avg_cost, last_price=None, market_value=p.market_value,
                reserved_qty=pending_sell.get(symbol, 0) if complete else None,
                pre_close=closes[symbol][1] if symbol in closes else None,
                pre_close_day=closes[symbol][0] if symbol in closes else None)
                for symbol, p in sorted(account.positions.items()) if p.total_qty != 0]
        elif positions_raw:
            positions = [TradingPosition(
                symbol=str(p["symbol"]), name=names.get(str(p["symbol"])), total_qty=int(p["total_qty"]),
                available_qty=int(p["available_qty"]),
                avg_cost=(float(p["cost_basis"]) / int(p["total_qty"]) if int(p["total_qty"]) else None),
                last_price=float(p["last_price"]) if p.get("last_price") is not None else None,
                market_value=None, reserved_qty=pending_sell.get(str(p["symbol"]), 0) if complete else None,
                pre_close=closes[str(p["symbol"])][1] if str(p["symbol"]) in closes else None,
                pre_close_day=closes[str(p["symbol"])][0] if str(p["symbol"]) in closes else None)
                for p in positions_raw]
        observation = MoneyObservation(
            at=account.at if account else _parse_time(state[0].get("updated_at")) if state else None,
            cash=account.cash if account else float(state[0]["cash"]) if state else None,
            market_value=account.market_value if account else None,
            total_value=account.total_asset if account else None,
        )
        kill = self._kill()
        posture = "reduce_only" if kill.state == "stopped" else "trading" if kill.state == "clear" else "unknown"
        if historical:
            last = intraday[-1] if intraday else None
            observation = MoneyObservation(
                at=last.at if last else None, cash=last.cash if last else None,
                market_value=last.market_value if last else None,
                total_value=last.total_value if last else None)
            positions = []
            missing["positions"] = "所选交易日未留存持仓明细（#736），不以当前持仓替代"
            missing["kill"] = "所选交易日未留存可还原的三道停机闸完整快照（#736）"
            kill = KillStatus(state="unknown", label="历史停机状态缺失",
                              message=missing["kill"], sources=[])
            posture = "unknown"
        equity = []
        try:
            equity = [EquityPoint(day=r["dt"], total_value=r["total_value"])
                      for r in self.journal.equity().iter_rows(named=True)] if self.journal else []
        except Exception:  # noqa: BLE001
            missing["equity"] = "实盘总资产历史不可读"
        if account is None and not historical:
            missing["account"] = "券商账户快照不可读"
        if any(p.pre_close is None for p in positions):
            missing["pre_close"] = ("当日昨收随 17:00 日线同步入库；盘前 stk_limit 不含昨收，"
                                    "盘中不以前一日收盘价代替（除权日两者不同）")
        return LiveTradingOverview(
            historical=historical, day=days, posture=posture,
            posture_label=("历史账户快照" if historical else
                           {"trading": "可下单", "reduce_only": "仅允许减仓",
                            "unknown": "交易状态未知"}[posture]),
            observation=observation, positions=positions, heartbeats=self._chain_heartbeats(target), kill=kill,
            risks=(self._historical_risks(intraday[-1] if intraday else None,
                                          selected_orders if complete else None)
                   if historical else self._risk_rows(account, positions, orders if complete else None)), equity=equity,
            order_count=((len(selected_orders) if complete else None) if historical
                         else account.active_order_count if account else None),
            intraday=intraday,
            link_faults=self._link_faults(days.selected or self.clock().date(), missing), missing=missing)

    def _link_faults(self, day: date, missing: dict[str, str]) -> int | None:
        from qsys.ops.alert_summary import AlertSummary

        readable = [r for r in self.alert_roots if r.is_dir() and os.access(r, os.R_OK | os.X_OK)]
        if not readable:
            missing["link_faults"] = "告警存储不可读或未配置"
            return None
        try:
            events = AlertSummary(readable).events(day, day)
        except Exception as exc:  # noqa: BLE001
            log.info("webapp.trading.alerts_unavailable", error_type=type(exc).__name__)
            missing["link_faults"] = "告警事件读取失败"
            return None
        if len(readable) < len(self.alert_roots):
            missing["link_faults"] = f"{len(self.alert_roots) - len(readable)} 个告警目录不可读，计数可能偏少"
        return sum(1 for e in events if e.state == "firing" and (
            e.key == "live.heartbeat.timeout"
            or (e.key == "observer.chain.down" and e.subject == "live-core")))

    def orders(self, selected: date | None) -> TradingOrders | TradingDisabled:
        if not self.live_mode or (self.journal is None and self.store is None):
            return TradingDisabled()
        days = self._days(selected)
        target = days.selected
        missing = {"broker_accepted_at": "券商受理时刻未记录时保持缺失，不用成交时刻反推"}
        raw_orders = [o for o in self._live_rows("orders", missing) if _day(o.get("created_at")) == target]
        raw_stages = sorted(self._live_rows("transitions", missing), key=lambda r: int(r.get("id") or 0))
        raw_fills = [f for f in self._live_rows("fills", missing) if _day(f.get("filled_at")) == target]
        raw_rejects = [r for r in self._live_rows("rejects", missing) if _day(r.get("at")) == target]
        by_order: dict[str, list[OrderStage]] = defaultdict(list)
        for s in raw_stages:
            if any(o["order_id"] == s.get("order_id") for o in raw_orders):
                by_order[str(s["order_id"])].append(OrderStage(
                    state=str(s["state"]), at=_parse_time(s.get("at")), detail=str(s.get("detail") or "") or None))
        fills_by_order: dict[str, list[dict]] = defaultdict(list)
        for f in raw_fills:
            fills_by_order[str(f["order_id"])].append(f)
        orders = []
        for o in raw_orders:
            stages = by_order[str(o["order_id"])]
            accepted = next((s for s in stages if s.state == "accepted"), None)
            broker_ids = [str(f["broker_order_id"]) for f in fills_by_order[str(o["order_id"])]
                          if f.get("broker_order_id")]
            orders.append(TradingOrder(
                id=str(o["order_id"]), event_key=str(o["event_key"]), symbol=str(o["symbol"]),
                side=str(o["side"]), qty=int(o["qty"]), remaining_qty=int(o["remaining_qty"]),
                order_type=str(o["order_type"]), limit_price=o.get("limit_price"), status=str(o["status"]),
                created_at=_parse_time(o["created_at"]), updated_at=_parse_time(o.get("updated_at")),
                broker_order_id=broker_ids[0] if broker_ids else None,
                broker_accepted_at=accepted.at if accepted else None,
                unknown_no_retry=any(s.state in UNKNOWN_NO_RETRY for s in stages) or o.get("status") == "unknown",
                stages=stages))
        fills = [TradingFill(order_id=str(f["order_id"]), symbol=str(f["symbol"]), side=str(f["side"]),
                             qty=int(f["qty"]), price=float(f["price"]), fee=float(f["fee"]),
                             filled_at=_parse_time(f["filled_at"]), broker_order_id=f.get("broker_order_id"),
                             broker_trade_id=f.get("broker_trade_id")) for f in raw_fills]
        rejects = [TradingReject(order_id=str(r["order_id"]), symbol=str(r["symbol"]), side=str(r["side"]),
                                 qty=int(r["qty"]), reason=str(r["reason"]), at=_parse_time(r["at"]))
                   for r in raw_rejects]
        if self.store is None and self.journal is not None and target is not None:
            try:
                fills = [TradingFill(
                    order_id=str(f["client_order_id"]), symbol=str(f["symbol"]), side=str(f["side"]),
                    qty=int(f["qty"]), price=float(f["price"]), fee=float(f["fee"]),
                    filled_at=f["filled_at"], broker_order_id=f.get("broker_order_id"),
                    broker_trade_id=f.get("broker_trade_id"))
                    for f in self.journal.fills(target).iter_rows(named=True)]
                missing.pop("fills", None)
            except Exception:  # noqa: BLE001
                missing["fills"] = "成交日志读取失败"
            try:
                rejects = [TradingReject(
                    order_id=str(r["client_order_id"]), symbol=str(r["symbol"]), side="unknown",
                    qty=int(r["qty"]), reason=str(r["reason"]), at=r["at"])
                    for r in self.journal.rejects(target).iter_rows(named=True)]
                missing.pop("rejects", None)
            except Exception:  # noqa: BLE001
                missing["rejects"] = "风控拦截日志读取失败"
        # 交易页按事实发生时间正序阅读：先看到最早的意图，再看到后续委托/拦截。
        # 底层 live_store 为读取窗口使用 DESC，这里在 API 边界恢复页面语义，避免
        # 泳道与明细表把最新委托放在最前而逆着生命周期阅读。
        orders.sort(key=lambda row: row.created_at)
        fills.sort(key=lambda row: row.filled_at)
        rejects.sort(key=lambda row: row.at)
        if self.store is None:
            missing["live_store"] = "实盘状态库未配置"
        return TradingOrders(day=days, orders=orders, fills=fills, rejects=rejects, missing=missing)

    @staticmethod
    def _recon_state(rows: list[dict[str, Any]], layer: str) -> tuple[str, datetime | None, str | None]:
        # 当前账本的每次对账同时覆盖资金与持仓；委托/成交没有独立层级记录，保持未知。
        if layer == "orders" or not rows:
            return "unknown", None, None
        latest = rows[-1]
        return ("consistent" if latest["is_consistent"] else "inconsistent",
                _parse_time(latest["at"]), str(latest.get("detail") or "") or None)

    def _review(self) -> tuple[KillReviewInfo | None, str | None]:
        if self.review_path is None:
            return None, "停机闸核对记录未配置"
        try:
            raw = KillReview.model_validate_json(self.review_path.read_text(encoding="utf-8"))
            now, at = self.clock(), raw.reviewed_at
            try:
                age = (now - at).total_seconds()
            except TypeError:
                age = (now.replace(tzinfo=None) - at.replace(tzinfo=None)).total_seconds()
            return KillReviewInfo(reviewed_at=at, overall=raw.overall, engaged=raw.engaged,
                                  stale=age > REVIEW_MAX_AGE_SECONDS,
                                  items=[KillReviewItemInfo(**i.model_dump()) for i in raw.items]), None
        except Exception as exc:  # noqa: BLE001
            return None, f"停机闸核对记录不可读（{type(exc).__name__}）"

    def reconciliation(self, selected: date | None) -> TradingReconciliation | TradingDisabled:
        if not self.live_mode or self.journal is None:
            return TradingDisabled()
        missing = {"orders_reconciliation": "现有对账记录未拆出独立委托/成交层"}
        days = self._days(selected, missing)
        sessions = list(reversed(list(reversed(days.available))[-30:]))
        heatmap: list[ReconCell] = []
        selected_rows: list[dict[str, Any]] = []
        # 选定日独立于近 30 个会话，不挤掉热图中的任一天。
        extra = [days.selected] if days.selected and days.selected not in sessions else []
        for d in sessions + extra:
            try:
                rows = list(self.journal.reconciliations(d).iter_rows(named=True))
            except Exception:  # noqa: BLE001
                rows = []
                if d == days.selected:
                    missing["reconciliation"] = "所选日对账记录读取失败"
                if d in sessions:
                    missing["heatmap"] = "近 30 个会话部分对账记录读取失败"
            if d == days.selected:
                selected_rows = rows
            if d not in sessions:
                continue
            for layer in ("cash", "positions", "orders"):
                state, at, detail = self._recon_state(rows, layer)
                heatmap.append(ReconCell(day=d, layer=layer, state=state, at=at, detail=detail))
        records = [ReconciliationRecord(at=_parse_time(r["at"]), layer=str(r["layer"]),
                                        mode=str(r.get("mode") or ""), consistent=bool(r["is_consistent"]),
                                        cash_diff=r.get("cash_diff"), mismatches=int(r["n_mismatches"]),
                                        detail=str(r.get("detail") or "")) for r in selected_rows]
        review, review_error = self._review()
        if review_error:
            missing["kill_review"] = review_error
        live = self.live(days.selected)
        risks = live.risks if isinstance(live, LiveTradingOverview) else []
        return TradingReconciliation(day=days, heatmap=heatmap, records=records, risks=risks,
                                     kill=self._kill(), review=review,
                                     kill_events=self._kill_events(missing), missing=missing)

    def _kill_events(self, missing: dict[str, str]) -> list[KillEventInfo] | None:
        if self.health is None:
            missing["kill_events"] = "健康观察库未配置"
            return None
        since = self.clock().astimezone() - timedelta(days=30)
        try:
            rows = self.health.kill_events(since)
        except Exception as exc:  # noqa: BLE001
            log.info("webapp.trading.kill_events_unavailable", error_type=type(exc).__name__)
            missing["kill_events"] = "急停事件读取失败"
            return None
        return [KillEventInfo(observed_at=r["observed_at_utc"], source=r["source"], state=r["state"],
                              reason=r["reason"], stamp=r["stamp_utc"], baseline=r["baseline"])
                for r in reversed(rows)]

    def _intraday(self, day: date | None, missing: dict[str, str]) -> list[AccountPoint] | None:
        if self.health is None or day is None:
            missing["intraday"] = "健康观察库未配置" if self.health is None else "没有所选交易日"
            return None
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
        start = datetime.combine(day, datetime.min.time(), tz)
        try:
            rows = self.health.account_samples(start, start + timedelta(days=1))
        except Exception as exc:  # noqa: BLE001
            log.info("webapp.trading.intraday_unavailable", error_type=type(exc).__name__)
            missing["intraday"] = "账户分时读取失败"
            return None
        return [AccountPoint(at=r["snapshot_at_utc"], total_value=r["total_asset"], cash=r["cash"],
                             market_value=r["market_value"]) for r in rows]

    @staticmethod
    def _run(row: dict[str, Any], event: dict[str, Any] | None = None) -> StrategyRunInfo:
        return StrategyRunInfo(
            event_key=str(row["event_key"]), phase=str(row["phase"]),
            scheduled_at=_parse_time(event.get("scheduled_at")) if event else None,
            started_at=_parse_time(row.get("started_at")), finished_at=_parse_time(row.get("finished_at")),
            duration_ms=int(row.get("duration_ms") or 0),
            status="failed" if row.get("error") else "completed",
            candidates=row.get("candidates"), routed=row.get("routed"), passed=row.get("passed"),
            orders=int(row.get("orders") or 0), rejects=int(row.get("rejects") or 0),
            summary=str(row.get("summary") or ""), reasons=dict(row.get("reasons") or {}),
            note=str(row.get("note") or ""), error=str(row.get("error") or ""),
            event_status=str(event.get("status")) if event else None,
            event_detail=str(event.get("detail") or "") or None if event else None,
            details=list(row.get("details") or []))

    def _run_details(self, row: dict[str, Any], day: date | None,
                     orders: list[dict[str, Any]],
                     rejects: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:
        """把逐标的证据与已有委托/风控拦截事实精确连接，不从汇总反推。"""
        details = [dict(item) for item in (row.get("details") or [])]
        if not details:
            return []
        order_by_symbol = {
            str(order.get("symbol")): order for order in orders
            if str(order.get("event_key")) == str(row.get("event_key"))
        }
        started_at = _parse_time(row.get("started_at"))
        finished_at = _parse_time(row.get("finished_at"))
        reject_by_symbol: dict[str, dict[str, Any]] = {}
        if started_at is not None and finished_at is not None:
            for rej in rejects:
                at = _parse_time(rej.get("at"))
                if at is not None and started_at <= at <= finished_at:
                    reject_by_symbol[str(rej.get("symbol"))] = rej
        for item in details:
            symbol = str(item.get("symbol") or "")
            if self.names is not None and day is not None and symbol:
                try:
                    item["name"] = self.names(symbol, day) or None
                except Exception:
                    item["name"] = None
            order = order_by_symbol.get(symbol)
            if order is not None:
                item["order_id"] = str(order.get("order_id") or "") or None
                item["order_side"] = str(order.get("side") or "") or None
                item["qty"] = order.get("qty")
                item["limit_price"] = order.get("limit_price")
                item["order_status"] = str(order.get("status") or "") or None
            elif symbol in reject_by_symbol:
                rej = reject_by_symbol[symbol]
                item["reject_order_id"] = str(rej.get("order_id") or "") or None
                item["reject_reason"] = str(rej.get("reason") or "") or None
                item["order_side"] = str(rej.get("side") or "") or None
                item["qty"] = rej.get("qty")
                item["order_status"] = "rejected"
        return details

    def runs(self, selected: date | None) -> TradingRuns | TradingDisabled:
        if not self.live_mode or self.journal is None:
            return TradingDisabled()
        days = self._days(selected)
        target = days.selected
        rows, missing = [], {}
        if self.store is not None and target is not None:
            try:
                rows = self.store.strategy_runs(target)
            except Exception:  # noqa: BLE001
                missing["runs"] = "策略运行记录不可读"
        else:
            missing["runs"] = "实盘状态库未配置"
        report = None
        order_rows = self._live_rows("orders")
        reject_rows = self._live_rows("rejects")
        if target in self._sessions():
            try:
                report = build_daily_report(self.journal, target).as_text()
            except Exception:  # noqa: BLE001
                missing["report"] = "日报不可读"
        else:
            missing["report"] = "该日没有实盘会话"
        events = {str(e["event_key"]): e for e in self._live_rows("events")
                  if _day(e.get("scheduled_at")) == target}
        binding = self._binding(missing)
        enriched = [dict(r, details=self._run_details(r, target, order_rows, reject_rows)) for r in rows]
        return TradingRuns(day=days, runs=[self._run(r, events.get(str(r["event_key"]))) for r in enriched],
                           binding=binding, report_text=report, missing=missing)

    def _binding(self, missing: dict[str, str]) -> RunBinding:
        lin = None
        if self.lineage is not None:
            try:
                lin = self.lineage()
            except Exception as exc:  # noqa: BLE001
                log.info("webapp.trading.lineage_unavailable", error_type=type(exc).__name__)
        version = (getattr(lin, "version_id", "") or None) if lin is not None else None
        account = (getattr(lin, "paper_account_name", "") or None) if lin is not None else None
        if version is None:
            missing["binding_version"] = "未读到实盘核心承袭的模拟账户版本"
        sha = released = None
        path = self.live_release
        try:
            if path is not None and path.is_file():
                sha = str(json.loads(path.read_text(encoding="utf-8")).get("source_sha") or "") or None
                # path 形如 <组件>/current/release.json；current 是指向 releases/<sha> 的软链接，
                # 其自身 mtime 即切换时刻。不是软链接时不给时间，不拿目录 mtime 代替。
                link = path.parent
                released = (datetime.fromtimestamp(link.lstat().st_mtime).astimezone()
                            if link.is_symlink() else None)
        except (OSError, ValueError) as exc:
            log.info("webapp.trading.release_unavailable", error_type=type(exc).__name__)
            sha = released = None
        if sha is None:
            missing["binding_release"] = "live-core 发布记录不可读"
        return RunBinding(version_id=version, paper_account_name=account, release_sha=sha,
                          released_at=released)

    def paper_accounts(self) -> PaperAccounts | TradingDisabled:
        if self.paper is None:
            return TradingDisabled()
        return PaperAccounts(accounts=[self._paper_row(a) for a in self.paper.accounts()])

    def _paper_row(self, account, daily: list[dict] | None = None) -> PaperAccountRow:
        try:
            summary = self.paper.summary(account.id)
        except Exception:  # noqa: BLE001
            summary = {}
        if daily is None:
            try:
                daily = self.paper.equity_daily(account.id)
            except Exception:  # noqa: BLE001
                daily = []
        return PaperAccountRow(
            id=account.id, name=account.name, strategy_name=account.strategy_name,
            version_id=account.version_id, status=account.status,
            activation_date=_day(account.activation_date), error=account.error or None,
            total_value=summary.get("total_value"),
            return_ratio=(summary["return_pct"] / 100 if summary.get("return_pct") is not None else None),
            max_drawdown_ratio=(summary["max_drawdown_pct"] / 100
                                if summary.get("max_drawdown_pct") is not None else None),
            position_count=summary.get("position_count"),
            recent_nav=[float(r["total_value"]) for r in daily[-PAPER_NAV_DAYS:]])

    def paper_detail(self, ident: str, selected: date | None) -> PaperAccountDetail | TradingDisabled:
        if self.paper is None:
            return TradingDisabled()
        account = self.paper.account(ident)
        if account is None:
            raise HTTPException(status_code=404, detail="模拟账户不存在")
        daily = self.paper.equity_daily(ident)
        base = self._paper_row(account, daily).model_dump()
        points = [PaperEquityPoint(
            at=_parse_time(r.get("at")), day=_day(r.get("session")), total_value=float(r["total_value"]),
            strategy_ratio=(float(r["total_value"]) / account.initial_cash - 1 if account.initial_cash else None),
            benchmark_ratio=(float(r["benchmark_close"]) / account.initial_cash - 1
                             if r.get("benchmark_close") is not None and account.initial_cash else None))
            for r in daily]
        run_days = self.paper.run_sessions(ident)
        run_day = selected or (run_days[0] if run_days else None)
        source_backtest: list[PaperBacktestPoint] = []
        if self.backtests is not None:
            job = self.workbench.job(account.backtest_id) if self.workbench is not None else None
            run_name = (job.run_name or job.id) if job is not None else account.backtest_id
            run = self.backtests.run(run_name)
            initial = run.initial_value if run is not None else None
            source_backtest = [PaperBacktestPoint(
                day=date.fromisoformat(d), total_value=v,
                return_ratio=(v / initial - 1 if v is not None and initial else None))
                for d, v in self.backtests.nav(run_name)]
        paper_events = self.paper.rows(ident, "events", limit=200)
        events_by_key = {str(e.get("event_key")): e for e in paper_events}
        return PaperAccountDetail(
            **base, backtest_id=account.backtest_id, strategy_id=account.strategy_id,
            initial_cash=account.initial_cash, cash=account.cash,
            notify_mask=_mask(str(account.config.get("notify_webhook", ""))),
            positions=self.paper.rows(ident, "positions"), orders=self.paper.rows(ident, "orders"),
            fills=self.paper.rows(ident, "fills"), rejects=self.paper.rows(ident, "rejects"),
            events=paper_events, logs=self.paper.rows(ident, "logs", limit=200),
            runs=[self._run(r, events_by_key.get(str(r["event_key"])))
                  for r in self.paper.strategy_runs(ident, run_day)] if run_day else [],
            equity=points, source_backtest=source_backtest,
            day=TradingDayInfo(selected=run_day, available=run_days),
            missing=({"recovery": "出错账户恢复须走备份回读与精确状态转换，页面不直接改库"}
                     if account.status == "error" else {}) |
                    ({"source_backtest": "来源回测曲线不可读"} if not source_backtest else {}) |
                    {"fill_reference": "模拟成交尚未记录独立参考价与成交量占比，保持缺失"})


class TradingWrites:
    def __init__(self, query: TradingQuery, *, activation: Callable[[], date] | None = None) -> None:
        self.q, self.activation = query, activation

    def action(self, ident: str, action: str):
        when = self.activation() if action == "resume" and self.activation else None
        try:
            return self.q.paper.transition(ident, action, activation=when)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    def notify(self, ident: str, webhook: str):
        url = webhook.strip()
        if url and not url.startswith("https://"):
            raise HTTPException(status_code=422, detail="通知链接必须是 https")
        try:
            return self.q.paper.set_notify_webhook(ident, url)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
