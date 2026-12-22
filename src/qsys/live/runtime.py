"""Linux 实盘策略运行器：与 PaperRuntime 共用策略 API，Broker 边界不同。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import structlog

from qsys.backtest.runner import corporate_actions
from qsys.core.clock import Phase
from qsys.core.constraints import ConstraintContext
from qsys.core.order_ids import live_order_id
from qsys.core.trading import Order, OrderIntent, OrderType, Side
from qsys.core.types import Symbol
from qsys.data.cutover import CutoverConfig, CutoverMarketData
from qsys.data.feed import HistoricalFeed
from qsys.data.market_feed import MarketFeed
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.live.config import RiskConfig, StreamConfig
from qsys.live.heartbeat import CoreHeartbeatPublisher, HeartbeatMonitor
from qsys.live.kill_switch import KillSwitch
from qsys.live.live_broker import LiveBroker
from qsys.live.messages import AccountSnapshot, MarketQuote
from qsys.live.pricing import QuoteError, protected_limit_price
from qsys.live.reconcile import LIVE_CASH_TOLERANCE, reconcile_positions
from qsys.live.risk import RiskContext, default_ashare_gate
from qsys.live.shadow_broker import ShadowBroker
from qsys.live.store import LiveStore
from qsys.live.transport import Transport
from qsys.markets.ashare import ashare_pre_trade_pipeline, board_of
from qsys.paper.quotes import QuoteClient
from qsys.paper.runtime import DirectLimitCache, RealtimeClock, RealtimeMarketFeed, _bar
from qsys.strategy.context import Context, PortfolioView
from qsys.strategy.deps import StrategyDeps, build_universe
from qsys.strategy.loader import load_strategy_with_sha256
from qsys.strategy.orders import OrderApi
from qsys.strategy.schedule import Schedule
from qsys.ops.alerts import AlertBus, LogAlertSink
from qsys.ops.daily_report import build_daily_report
from qsys.ops.notify import (
    StrategyNotifier, TradeContext, active_position_count, positions_of, trade_of,
)
from qsys.ops.journal import SessionJournal
from qsys.ops.strategy_log import RunReport, build_record


log = structlog.get_logger(__name__)


class LivePreflightError(RuntimeError):
    pass


class AccountSnapshotError(LivePreflightError):
    """券商账户快照缺失或过期。分级熔断按类型识别（#746），不匹配消息文本。"""


class LiveRuntime:
    # 事件超过宽限期就不再补跑。09:30 前后行情拥塞可能让一次请求超时，30 秒来不及
    # 重试就把当天的竞价事件判过期（2026-09-21 实测）；120 秒仍在 09:30 连续竞价
    # 之前，足够重试而不至于用过时的价格下单。
    GRACE_SECONDS = 120
    ACCOUNT_MAX_AGE = 5.0
    HEARTBEAT_MAX_AGE = 10.0
    EVENT_TIMEOUT_SECONDS = 30.0
    # 收盘对账事件完成后不再向 QMT 请求即时行情。收盘后的轮询仍需维持
    # 心跳、回报和状态收敛，但继续请求持仓报价会在 QMT 行情源停发后把
    # 正常收盘误判成连续故障并触发实盘熔断（#741）。
    MARKET_REFRESH_END = time(15, 30)

    def __init__(
        self,
        strategy_file: Path,
        warehouse: Path,
        calendar,
        quotes: QuoteClient,
        transport: Transport,
        streams: StreamConfig,
        store: LiveStore,
        *,
        params: dict | None = None,
        local_kill_path: Path = Path("var/KILL"),
        journal_warehouse: Path | None = None,
        alerts: AlertBus | None = None,
        risk: RiskConfig | None = None,
        shadow: bool = False,
        dispatch_tracking: bool = False,
        graded_fuse: bool = False,
    ) -> None:
        self.transport, self.streams, self.store = transport, streams, store
        self.calendar, self.params = calendar, dict(params or {})
        # 分级熔断（#746）：缺省关闭，行为与此前一致。
        self.graded_fuse = graded_fuse
        self._quote_timing: dict[str, dict[str, object]] = {}
        risk = risk or RiskConfig()
        self.risk_config = risk
        self._fixed_position_budget = "max_position_value" in self.params
        remote = self._remote_account()
        remote_asset = float(
            remote.total_asset
            or (remote.cash + remote.frozen_cash + remote.market_value)
        )
        if risk.max_account_asset and remote_asset > risk.max_account_asset:
            raise LivePreflightError(
                f"账户总资产 {remote_asset:,.2f} 超过首期上限 "
                f"{risk.max_account_asset:,.2f}"
            )
        store.initialize(remote)
        self.portfolio, self.state, self.last_prices, self.day_start_value = store.load()
        self.enabled_capital = min(risk.enabled_capital, self.day_start_value)
        self.params.setdefault(
            "max_position_value",
            min(self.enabled_capital, self.day_start_value * risk.max_position_weight),
        )
        self.shadow = shadow
        self._recon_seen: tuple[bool, str, str] | None = None
        self.kill_switch = KillSwitch(
            transport,
            key="shadow:control:kill" if shadow else "control:kill",
            local_path=local_kill_path,
        )
        self.heartbeats = CoreHeartbeatPublisher(
            transport, prefix=streams.heartbeat,
            event_timeout_s=self.EVENT_TIMEOUT_SECONDS,
            on_event_timeout=self._on_event_timeout,
        )
        self.alerts = alerts or AlertBus([LogAlertSink()], source="shadow-core" if shadow else "live-core")
        # 策略推送与运维告警共用同一条 AlertBus：影子/实盘各自一个机器人由部署配置决定
        self._event_orders: list = []      # 本事件的委托 / 成交 / 拒单，发完就清
        self._event_fills: list = []
        self._event_rejects: list = []
        self._today_fills: list = []       # 当日累计，收盘那条用
        self.notifier = StrategyNotifier(
            self.alerts, "影子盘" if shadow else "实盘",
        )
        self.clock = RealtimeClock()
        self.clock.set(datetime.now())
        self._latest_quotes: dict[str, MarketQuote] = {}
        self.turnover_today = 0.0
        self.order_times: list[datetime] = []
        self.consecutive_rejects = 0
        self._previous_amounts: dict[tuple[date, str], float] = {}

        wh = Warehouse(warehouse)
        self.journal = SessionJournal(Warehouse(journal_warehouse or warehouse))
        query = WarehouseQuery(wh)
        market_data = CutoverMarketData(query, CutoverConfig.from_env())
        feed = HistoricalFeed(query, calendar, market_data)
        historical = MarketFeed(query, calendar, market_data)
        self.market = RealtimeMarketFeed(historical, quotes)
        instruments = market_data.instruments()
        self.universe, raw_boards = build_universe(instruments)
        self.boards = {Symbol.parse(key): value for key, value in raw_boards.items()}
        deps = StrategyDeps(
            feed=feed, market=self.market, query=query, calendar=calendar,
            params=self.params,
        )
        self.strategy, self.strategy_sha256 = load_strategy_with_sha256(strategy_file, deps)
        self.run_instance_id: str | None = None
        self.feed, self.query = feed, query
        self._limits = DirectLimitCache(market_data)
        self.schedule = Schedule()
        self.strategy.on_init(self._context(self.schedule)[0])

        broker_kwargs = dict(
            risk_gate=default_ashare_gate(
                self.kill_switch, calendar,
                max_position_weight=risk.max_position_weight,
                max_daily_turnover=risk.max_daily_turnover,
                max_daily_loss=risk.max_daily_loss,
                max_price_deviation=risk.max_price_deviation,
                production_limits=True, max_order_value=risk.max_order_value,
                max_gross_exposure=risk.max_gross_exposure,
            ),
            risk_context_factory=self._risk_context,
            constraints=ashare_pre_trade_pipeline(),
            constraint_context_factory=self._constraint_context,
        )
        self.broker = (
            ShadowBroker(transport, streams, **broker_kwargs)
            if shadow else LiveBroker(
                transport, streams,
                **broker_kwargs,
            strategy_id=str(self.params.get("strategy_id", "structural")),
            command_ttl_seconds=120.0,
            receive_dispatch_status=dispatch_tracking,
            )
        )
        for order, remaining in self.store.pending_orders():
            self.broker.restore(order, remaining)
        self.order_seq: dict[str, int] = {}
        self._assert_reconciled(remote)

    def _remote_account(self) -> AccountSnapshot:
        raw = self.transport.get_key(self.streams.account)
        if raw is None:
            raise AccountSnapshotError("券商账户快照不存在")
        snapshot = AccountSnapshot.model_validate_json(raw)
        age = (datetime.now() - snapshot.at).total_seconds()
        if age < -1 or age > self.ACCOUNT_MAX_AGE:
            raise AccountSnapshotError(f"券商账户快照已过期: {age:.1f}s")
        return snapshot

    def _on_event_timeout(self, event_key: str) -> None:
        """Fail closed even while the synchronous event thread is still stuck."""
        self.kill_switch.engage(
            f"strategy event timeout: {event_key} "
            f"({self.EVENT_TIMEOUT_SECONDS:.0f}s)"
        )

    def _assert_event_within_sla(self, key: str) -> None:
        if not self.heartbeats.event_timed_out():
            return
        # The timeout callback has already engaged the remote kill.  Once the
        # event thread returns, also request cancellation from the normal core
        # path and leave the event retryable/failed rather than committing it.
        self.broker.cancel_all()
        raise LivePreflightError(
            f"策略事件超过 {self.EVENT_TIMEOUT_SECONDS:.0f}s SLA: {key}"
        )

    @property
    def _mode(self) -> str:
        """写进对账台账的运行模式。`shadow` 可在运行中被改，所以每次现算。"""
        return "shadow" if self.shadow else "live"

    def _recon_day_state(self, day: date) -> str:
        """该日在交易日历中的状态：trading / closed / uncovered。

        只认交易日历，不按星期几或有无行情推断；只有 trading 才写对账台账。
        """
        if self.calendar.is_trading_day(day):
            return "trading"
        try:
            self.calendar.next_session(day)
        except ValueError:
            return "uncovered"
        return "closed"

    def _assert_reconciled(self, remote: AccountSnapshot) -> None:
        """对账不一致：实盘停机，影子只告警。

        对账的前提是**核心是这个账户的唯一写入方**——多出它不知道的持仓，就说明
        出事了。实盘确实如此，所以必须停。影子核心不成立：它一张单都发不出去
        （`ShadowBroker`，`orders_enabled=false`），而那个账户维护者自己还要用来
        转账、买国债逆回购、满足创业板的资产门槛。这些都是正当操作，却会让影子盘
        的推演与账户对不上。

        2026-09-28 就这样：维护者转入 5 万并买了 7 天逆回购，影子核心当场停机，
        白丢了一整天观察期，而它本来连错单都发不出来。所以影子模式下记录并告警，
        照常运行。
        """
        result = reconcile_positions(self.portfolio, remote, cash_tolerance=LIVE_CASH_TOLERANCE,
                                     cash_decides=not self.shadow)
        # 只在结论变化时留痕与告警。对账台账要的是「什么时候坏的、什么时候好的」，
        # 不是每次尝试都记一行：2026-09-29 一个持续存在的差异写进 10,383 条记录
        # （每 2 秒一条），既撑爆仓库，又让 B4.arrival 永远红着。告警同理——
        # 同一句话推一整天，几条之后人就不看了。
        # 台账只在权威交易日历判定为交易日时写入（#142，维护者 2026-10-20）；
        # 休市日照常对账、告警与停机，只是不留台账行。既有休市日行不动。
        # “是否写台账”进指纹：从休市日切到交易日要留下当日第一条，不被去重吞掉。
        day_state = self._recon_day_state(remote.at.date())
        ledger = day_state == "trading"
        fingerprint = (result.is_consistent, result.summary(), day_state)
        if fingerprint == self._recon_seen:
            if not result.is_consistent and not self.shadow:
                raise LivePreflightError(result.summary())
            return
        self._recon_seen = fingerprint
        if day_state == "uncovered":
            # 日历未覆盖这一天：无法判定为交易日，不写台账，但要让人看见（只在变化时记）。
            log.warning("reconcile.calendar_uncovered", day=str(remote.at.date()))
        if not result.is_consistent:
            if ledger:
                self.journal.record_reconciliation(
                    remote.at.date(), "intraday", mode=self._mode, is_consistent=False,
                    cash_diff=result.cash_diff, n_mismatches=len(result.mismatches),
                    detail=result.summary(), at=remote.at,
                )
            if self.shadow:
                self.alerts.emit("live.reconcile.drift", detail=result.summary(), evidence={
                    "cash_diff": result.cash_diff, "mismatches": len(result.mismatches)})
                log.warning("reconcile.shadow_drift", detail=result.summary())
                return
            self.alerts.emit("live.reconcile.failed", detail=result.summary(), evidence={
                "cash_diff": result.cash_diff, "mismatches": len(result.mismatches)})
            self.kill_switch.engage(result.summary())
            raise LivePreflightError(result.summary())
        if not ledger:
            return
        self.journal.record_reconciliation(
            remote.at.date(), "intraday", mode=self._mode, is_consistent=True,
            # 一致也要留口径：影子模式下现金差不参与判定，台账得说出这件事，
            # 否则「一致」会被读成「现金也对得上」。
            cash_diff=result.cash_diff, detail=result.summary(), at=remote.at,
        )

    def _preflight(self, *, require_market: bool = True) -> None:
        # kill 状态仍运行策略检查点：RiskGate 会拒绝所有买单但允许减仓。
        # 因而“停开仓”不会意外变成“把退出也锁死”。
        heartbeat = HeartbeatMonitor(self.transport, prefix=self.streams.heartbeat)
        required = ["agent"] + (["market"] if require_market else [])
        dead = heartbeat.dead_sources(
            required, max_age_seconds=self.HEARTBEAT_MAX_AGE
        )
        if dead:
            self.kill_switch.engage(f"heartbeat timeout: {','.join(dead)}")
            self.broker.cancel_all()
            self.alerts.emit("live.heartbeat.timeout", subject=",".join(dead), detail=",".join(dead),
                             evidence={"dead": list(dead), "max_age_s": self.HEARTBEAT_MAX_AGE})
            raise LivePreflightError(f"heartbeat timeout: {','.join(dead)}")
        self._assert_reconciled(self._remote_account())

    QUOTE_FEED = "qmt-gateway:on-demand"

    def _market_get(self, symbols: list[str]) -> dict[str, MarketQuote]:
        """按需请求实时行情，并记下这次请求的时间链（#745）。

        ``gateway_lag_s`` = 网关发布响应 − 请求发出；``transport_lag_s`` = 核心读到 − 网关发布，
        即 Redis/隧道与轮询耗时。网关时间来自 Windows 时钟，两段之和才与本机往返一致。
        """
        started = datetime.now()
        quotes = self.market.get(symbols)
        done = datetime.now()
        for key, quote in quotes.items():
            received = quote.received_at
            self._quote_timing[key] = {
                "feed": self.QUOTE_FEED,
                "request_started_at": started.isoformat(),
                "request_completed_at": done.isoformat(),
                "round_trip_s": round((done - started).total_seconds(), 3),
                "request_symbols": len(symbols),
                "gateway_lag_s": (round((received - started).total_seconds(), 3)
                                  if received else None),
                "transport_lag_s": (round((done - received).total_seconds(), 3)
                                    if received else None),
            }
        return quotes

    def _quote(self, symbol: Symbol) -> MarketQuote:
        key = str(symbol)
        quote = self._latest_quotes.get(key)
        if quote is None:
            got = self._market_get([key])
            self._latest_quotes.update(got)
            quote = got.get(key)
        if quote is None:
            raise LivePreflightError(f"无实时行情: {key}")
        return quote

    def _risk_context(self, intent: OrderIntent) -> RiskContext:
        quote = self._quote(intent.symbol)
        reference = quote.ask1 if intent.side is Side.BUY else quote.bid1
        reference = reference or quote.price
        return RiskContext(
            portfolio=self.portfolio, now=self.clock.now,
            reference_price=float(intent.limit_price or reference),
            market_reference_price=reference,
            day_start_value=self.day_start_value,
            turnover_today=self.turnover_today,
            marks=dict(self.last_prices),
            frozen_cash=float(self._remote_account().frozen_cash),
            pending_buy_value=sum(
                order.qty * float(order.limit_price or reference)
                for order in self.broker.pending() if order.side is Side.BUY
            ) if hasattr(self, "broker") else 0.0,
            orders_last_minute=sum(
                stamp >= datetime.now() - timedelta(minutes=1)
                for stamp in self.order_times
            ),
            orders_today=len(self.order_times),
            cumulative_volume=quote.volume,
            previous_day_amount=self._previous_day_amount(intent.symbol),
        )

    def _previous_day_amount(self, symbol: Symbol) -> float:
        key = (self.clock.now.date(), str(symbol))
        if key in self._previous_amounts:
            return self._previous_amounts[key]
        frame = self.feed.get(
            [str(symbol)], self.clock.now.date() - timedelta(days=30),
            self.clock.now.date(), as_of=self.clock.now,
        )
        amount = 0.0
        if frame.height and "amount" in frame.columns:
            values = frame.sort("dt")["amount"].drop_nulls().to_list()
            if values:
                amount = float(values[-1])
        self._previous_amounts[key] = amount
        return amount

    def _constraint_context(self, intent: OrderIntent) -> ConstraintContext:
        quote = self._quote(intent.symbol)
        # 当日直取涨跌停价（D-19）；拿不到时为 None，价格约束拒买放卖。
        limit_up, limit_down = self._limits.on(self.clock.now.date()).get(
            str(intent.symbol), (None, None),
        )
        return ConstraintContext(
            portfolio=self.portfolio,
            reference_price=float(intent.limit_price or quote.price),
            limit_up=limit_up,
            limit_down=limit_down,
            board=self.boards.get(intent.symbol, board_of(intent.symbol.code)),
            is_suspended=quote.suspended,
        )

    def _context(self, schedule=None, report=None):
        view = PortfolioView.of(self.portfolio, self.last_prices)
        deployed = sum(
            position.total_qty * self.last_prices.get(symbol, position.avg_cost)
            for symbol, position in self.portfolio.positions.items()
        )
        view = replace(
            view,
            cash=min(view.cash, max(0.0, self.enabled_capital - deployed)),
        )
        api = OrderApi(view, self.last_prices)
        return Context(
            self.clock, self.feed, view, api, params=self.params,
            state=self.state, market=self.market, schedule=schedule, report=report,
            calendar=self.calendar,
        ), api

    def _events(self):
        events = [(time(9, 15), Phase.SESSION_START)]
        if self.schedule.auction_at is not None:
            events.append((self.schedule.auction_at, Phase.AUCTION))
        events.extend((at, Phase.CHECKPOINT) for at in self.schedule.checkpoints)
        events.extend([(time(15, 0), Phase.BAR), (time(15, 30), Phase.SESSION_END)])
        return sorted(events, key=lambda item: item[0])

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        self.clock.set(now)
        # Runners keep this publisher on its own thread.  The explicit pulse
        # preserves deterministic one-shot use in tests and maintenance code.
        self.heartbeats.pulse_once()
        self._record_results()
        if not self.calendar.is_trading_day(now.date()):
            return
        for at, phase in self._events():
            moment = datetime.combine(now.date(), at)
            if moment > now:
                continue
            key = f"{now.date()}:{phase.value}:{at.isoformat()}"
            if not self.store.begin_event(key, moment, phase.value):
                continue
            late = (now - moment).total_seconds() > self.GRACE_SECONDS
            if late and phase is not Phase.SESSION_START:
                failure = self.store.event_detail(key)
                detail = "事件已过期，未补跑"
                if failure:
                    detail += f"；最后错误：{failure}"
                self.store.fail_event(key, detail, at=now)
                expired = RunReport()
                expired.report(note=detail)
                self._record_run(
                    key, moment, phase, expired, datetime.now(),
                    orders=0, rejects=0,
                    error=failure or "策略事件超过执行宽限",
                    notify=not failure,
                )
                self._record_event_lineage_safe(key, moment.date(), phase.value, ())
                continue
            self._run_event(key, moment, phase, skip_strategy=late)
        # 收盘后不再发起新的 QMT 行情请求。收盘前的最后一次 tick（含
        # 15:30 session_end）仍刷新行情，保证收盘对账使用最后可得价格；
        # 收盘后的循环只保留心跳、回报和状态处理，不把行情源停发当故障。
        if now.time() <= self.MARKET_REFRESH_END:
            self._refresh_quotes(now)

    def _run_event(
        self, key: str, moment: datetime, phase: Phase, *, skip_strategy: bool
    ) -> None:
        started = datetime.now()
        report = RunReport()
        self.heartbeats.begin_event(key, phase.value)
        self.clock.set(moment)
        self._event_orders.clear()
        self._event_fills.clear()
        self._event_rejects.clear()
        # 每个事件（包括宽限期内的重试）都重新向网关取行情。保护价缓存若跨
        # 事件保留，上一轮的 received_at 会让新请求语义失真，也可能把早先
        # 的盘口用于后续委托。
        self._latest_quotes.clear()
        self._quote_timing.clear()
        try:
            if phase is Phase.SESSION_START:
                self.turnover_today = 0.0
                self.order_times.clear()
                self.consecutive_rejects = 0
                self._today_fills.clear()
                remote = self._remote_account()
                self.day_start_value = float(remote.total_asset or self.day_start_value)
                self.enabled_capital = min(
                    self.risk_config.enabled_capital, self.day_start_value
                )
                if not self._fixed_position_budget:
                    self.params["max_position_value"] = min(
                        self.enabled_capital,
                        self.day_start_value * self.risk_config.max_position_weight,
                    )
                self.store.set_day_start_value(self.day_start_value, at=moment)
                settled = self.state.setdefault("live_settled_sessions", [])
                session_key = moment.date().isoformat()
                if session_key not in settled:
                    self.portfolio.unfreeze()
                    actions = corporate_actions(self.query, moment.date(), moment.date())
                    if moment.date() in actions:
                        from qsys.backtest.corporate import apply_corporate_actions

                        apply_corporate_actions(self.portfolio, actions[moment.date()])
                    settled.append(session_key)
                    # 事件若因对账失败重试，也不会重复应用公司行动。
                    self.store.save(
                        self.portfolio, self.state, self.last_prices, at=moment,
                    )
            self._preflight(require_market=not skip_strategy)
            if skip_strategy:
                report.report(note="仅完成日初结算；策略事件未补跑")
                self.store.commit_event(
                    key, self.portfolio, self.state, self.last_prices, at=moment,
                    detail=report.note,
                )
                self._record_run(
                    key, moment, phase, report, started,
                    orders=0, rejects=0, error="",
                )
                return
            ctx, api = self._context(report=report)
            if phase is Phase.SESSION_START:
                self.strategy.on_session_start(ctx)
            elif phase is Phase.AUCTION:
                self.strategy.on_auction(ctx)
            elif phase is Phase.CHECKPOINT:
                self.strategy.on_checkpoint(ctx, moment.time())
            elif phase is Phase.BAR:
                quotes = self.market.get([str(s) for s in self.universe])
                bars = {
                    Symbol.parse(symbol): _bar(quote, moment.date())
                    for symbol, quote in quotes.items()
                    if quote.price > 0 and not quote.suspended
                }
                for symbol, bar in bars.items():
                    self.last_prices[symbol] = bar.close
                self.strategy.on_bar(ctx, bars)
            else:
                self.strategy.on_session_end(ctx)
            # Never publish orders produced after the event SLA.  The
            # independent heartbeat has already engaged the remote kill, but
            # this local guard makes the event result fail closed as well.
            self._assert_event_within_sla(key)
            orders = self._flush(api, key, moment, phase=phase)
            self._assert_event_within_sla(key)
            rejects = self._record_results()
            if phase is Phase.SESSION_END:
                self.broker.cancel_all()
                if self.shadow:
                    self.store.record_statuses(self.broker.poll_statuses())
                remote = self._remote_account()
                result = reconcile_positions(self.portfolio, remote, cash_tolerance=LIVE_CASH_TOLERANCE,
                                     cash_decides=not self.shadow)
                # 影子意图从未到达券商，cancel_all 后自然没有真实在途委托。
                open_orders = () if self.shadow else self.store.pending_orders()
                eod_consistent = result.is_consistent and not open_orders
                detail = result.summary()
                if open_orders:
                    detail += (
                        f"; {len(open_orders)} orders still non-terminal after cancel request"
                    )
                self.journal.record_reconciliation(
                    moment.date(), "eod", mode=self._mode, is_consistent=eod_consistent,
                    cash_diff=result.cash_diff, n_mismatches=len(result.mismatches),
                    detail=detail, at=remote.at,
                )
                market_value = sum(
                    position.total_qty
                    * self.last_prices.get(symbol, position.avg_cost)
                    for symbol, position in self.portfolio.positions.items()
                )
                self.journal.record_equity(
                    moment.date(), cash=self.portfolio.cash, market_value=market_value,
                )
                # 日报通知不是收盘对账的提交条件。通知失败不能让 session_end
                # 重试整笔收盘事件，否则会重复 cancel_all/对账并最终触发核心熔断。
                try:
                    daily_report = build_daily_report(self.journal, moment.date())
                    self.alerts.emit(
                        "strategy.run.report" if daily_report.is_healthy else "strategy.run.error",
                        subject=self._mode,
                        params={"title": daily_report.headline},
                        detail=daily_report.as_text(),
                    )
                except Exception as exc:  # noqa: BLE001 — 通知失败不回滚交易事实
                    log.error("strategy.session_end_report_failed", error=str(exc))
            self.store.commit_event(
                key, self.portfolio, self.state, self.last_prices, at=moment
            )
            self._record_run(
                key, moment, phase, report, started,
                orders=orders, rejects=rejects, error="",
            )
        except Exception as exc:
            previous_failure = self.store.event_detail(key)
            repeated_failure = previous_failure == str(exc) or (
                isinstance(exc, QuoteError)
                and previous_failure.startswith(f"{exc.code}:")
            )
            try:
                self.store.record_event_failure(key, str(exc))
            except Exception as store_exc:
                log.warning(
                    "strategy_event.failure_record_failed",
                    event_key=key, error=str(store_exc),
                )
            self._record_run(
                key, moment, phase, report, started,
                orders=0, rejects=0, error=str(exc),
                notify=not repeated_failure,
            )
            raise
        finally:
            self._record_event_lineage_safe(
                key,
                moment.date(),
                phase.value,
                [o.order_id for o in self._event_orders],
            )
            self.heartbeats.end_event()

    def attach_run_instance(self, run_instance_id: str) -> None:
        """绑定本次启动的谱系运行身份（仅由 core_cli 启动采证成功后调用）。"""
        self.run_instance_id = run_instance_id

    def _record_event_lineage_safe(
        self,
        event_key: str,
        session: date,
        phase: str,
        order_ids: Sequence[str],
    ) -> None:
        """异常隔离落盘单次事件谱系；绝不中断正常下单、对账或主循环。"""
        if not self.run_instance_id:
            return
        try:
            from qsys.live.lineage import sanitize_lineage_params

            max_pos_val = float(self.params.get("max_position_value", self.enabled_capital))
            self.store.record_event_lineage(
                event_key=event_key,
                run_instance_id=self.run_instance_id,
                recorded_at=datetime.now(),
                session=session,
                phase=phase,
                day_start_value=float(self.day_start_value),
                enabled_capital=float(self.enabled_capital),
                max_position_value=max_pos_val,
                effective_params=sanitize_lineage_params(self.params),
                order_ids=order_ids,
            )
        except Exception as exc:  # noqa: BLE001 — 谱系采证失败绝不中断交易
            log.warning(
                "live_lineage.event_record_failed",
                event_key=event_key,
                run_instance_id=self.run_instance_id,
                error=str(exc),
            )

    def _trade_context(self, phase, record) -> TradeContext:
        """消息里要的交易细节。取不到就给空的——通知绝不能影响交易。"""
        try:
            # 盘前、盘中三次、收盘都要带持仓明细：那几个时刻在对持仓做判定
            closing = phase in (Phase.SESSION_START, Phase.CHECKPOINT,
                                Phase.SESSION_END)
            return TradeContext(
                orders=tuple(trade_of(o.side, o.symbol, o.qty, o.limit_price)
                             for o in self._event_orders),
                # 收盘那条报「今天总共成交了什么」，不是最后一个事件里的那几笔
                fills=tuple(trade_of(f.side, f.symbol, f.qty, f.price)
                            for f in (self._today_fills
                                      if phase is Phase.SESSION_END
                                      else self._event_fills)),
                rejects=tuple((str(r.symbol), r.reason) for r in self._event_rejects),
                positions=positions_of(self.portfolio.positions, self.last_prices)
                if closing else (),
                prev_total_value=self.journal.previous_total_value(record.session)
                if phase is Phase.SESSION_END else None,
            )
        except Exception as exc:
            log.warning("strategy_run.context_failed", error=str(exc))
            return TradeContext()

    def _record_run(
        self,
        key: str,
        moment: datetime,
        phase: Phase,
        report: RunReport,
        started: datetime,
        *,
        orders: int,
        rejects: int,
        error: str,
        notify: bool = True,
    ) -> None:
        """写运行记录；记录失败只能告警，不能影响交易。"""
        try:
            market_value = sum(
                position.total_qty * self.last_prices.get(symbol, position.avg_cost)
                for symbol, position in self.portfolio.positions.items()
            )
            record = build_record(
                report,
                event_key=key,
                session=moment.date(),
                phase=phase.value,
                started_at=started,
                finished_at=datetime.now(),
                cash=self.portfolio.cash,
                market_value=market_value,
                position_count=active_position_count(self.portfolio.positions),
                orders=orders,
                rejects=rejects,
                error=error,
            )
            self.store.record_run(record)
            if notify:
                self.notifier.on_run(record, self._trade_context(phase, record))
        except Exception as exc:
            log.warning("strategy_run.record_failed", event_key=key, error=str(exc))

    def _flush(
        self, api: OrderApi, event_key: str, moment: datetime,
        *, phase: Phase | None = None,
    ) -> int:
        """先为整批意图定价，再逐笔提交并立即落库（#746）。

        11-27 11:25：逐笔“定价→提交”时第二笔行情过期，第一笔已发出却未落库，
        事件重试又把第一笔发了一遍。现在：
        - 定价全部通过后才提交，行情问题不会让一批委托只发出一半；
        - 每笔提交后立即写 ``live_orders``，提交中途失败也不丢已发事实；
        - 重试时按 (标的, 方向) 扣除本事件已有委托，不重复下单。
        ``graded_fuse`` 开启后：行情过期的买入只隔离该笔；过期的卖出先发出其余
        新鲜委托，再抛出让事件重试，由去重保证不重复。
        """
        already = self.store.event_order_counts(event_key)
        priced: list[tuple[OrderIntent, float]] = []
        deferred: QuoteError | None = None
        for intent in api.drain():
            side_key = (str(intent.symbol), intent.side.value)
            if already.get(side_key, 0) > 0:
                already[side_key] -= 1
                log.info("live.intent_already_submitted", event_key=event_key,
                         symbol=side_key[0], side=side_key[1])
                continue
            try:
                protected = self._protected_price(intent, moment, phase)
            except QuoteError as exc:
                if exc.code != "STALE_QUOTE":
                    raise
                evidence = {**self._quote_timing.get(side_key[0], {}), **exc.evidence}
                log.warning("live.stale_quote", code=exc.code, detail=exc.detail, **evidence)
                if not self.graded_fuse:
                    raise
                if intent.side is Side.BUY:
                    log.warning("live.stale_quote.buy_isolated", event_key=event_key,
                                symbol=side_key[0], detail=exc.detail)
                    try:
                        self.alerts.emit("live.quote.buy_isolated", subject=side_key[0],
                                         detail=f"{event_key}：{exc.detail}", evidence=evidence)
                    except Exception as alert_exc:  # 告警失败不影响隔离
                        log.error("live.stale_quote.alert_failed", error=str(alert_exc))
                    continue
                deferred = deferred or exc
                continue
            priced.append((intent, protected))
        orders = []
        for intent, protected in priced:
            index = self.order_seq.get(event_key, 0) + 1
            self.order_seq[event_key] = index
            order = Order(
                live_order_id(
                    str(self.params.get("strategy_id", "structural")),
                    moment.date(), event_key, index,
                ), intent.symbol, intent.side, intent.qty,
                OrderType.LIMIT, protected, moment,
            )
            self.broker.submit(order)
            if self.broker.remaining(order.order_id) > 0:
                self.order_times.append(datetime.now())
            sent = next(
                (item for item in self.broker.pending()
                 if item.order_id == order.order_id),
                None,
            )
            self.store.record_orders(
                event_key, [sent or order],
                sent_ids=frozenset({order.order_id}) if sent is not None else frozenset(),
            )
            orders.append(sent or order)
            self._event_orders.append(sent or order)
        if deferred is not None:
            raise deferred
        return len(orders)

    def _protected_price(
        self, intent: OrderIntent, moment: datetime, phase: Phase | None
    ) -> float:
        quote = self._quote(intent.symbol)
        protected = protected_limit_price(
            quote, intent.side, limits=self._limits.on(moment.date()).get(str(intent.symbol)),
            now=datetime.now(),
            source_not_before=(
                datetime.combine(moment.date(), time(9, 25))
                if (
                    phase is Phase.AUCTION
                    and time(9, 25) <= moment.time() < time(9, 30)
                ) else None
            ),
        )
        if intent.limit_price is not None:
            protected = (
                min(protected, intent.limit_price) if intent.side is Side.BUY
                else max(protected, intent.limit_price)
            )
        return protected

    def _record_results(self) -> int:
        dispatches = (
            self.broker.poll_dispatch_statuses()
            if isinstance(self.broker, LiveBroker) else ()
        )
        statuses = self.broker.poll_statuses()
        received_fills = self.broker.poll_fills()
        fills = tuple(fill for fill in received_fills if not self.store.fill_recorded(fill))
        received_rejects = self.broker.poll_rejects()
        rejects = tuple(
            reject for reject in received_rejects
            if not self.store.reject_recorded(reject)
        )
        self._event_fills.extend(fills)
        self._today_fills.extend(fills)
        self._event_rejects.extend(rejects)
        for fill in fills:
            self.portfolio.apply_fill(fill)
            self.turnover_today += fill.gross
            ctx, api = self._context()
            self.strategy.on_fill(ctx, fill)
            before_idx = len(self._event_orders)
            fill_event_key = f"fill:{fill.order_id}:{fill.filled_at.isoformat()}"
            try:
                self._flush(api, fill_event_key, fill.filled_at)
            finally:
                derived_ids = [o.order_id for o in self._event_orders[before_idx:]]
                if derived_ids:
                    del self._event_orders[before_idx:]
                    self._record_event_lineage_safe(
                        fill_event_key, fill.filled_at.date(), "fill", derived_ids
                    )
        remaining = {order.order_id: self.broker.remaining(order.order_id)
                     for order in self.broker.pending()}
        # 组合状态和成交幂等记录必须同一事务；成功后才 ACK Stream。
        self.store.commit_reports(
            self.portfolio, self.state, self.last_prices, fills, rejects, statuses,
            remaining, at=datetime.now(),
            **({'dispatches': dispatches} if dispatches else {}),
        )
        self.broker.commit_reports()
        self.journal.record_fills(datetime.now().date(), fills)
        self.journal.record_rejects(datetime.now().date(), rejects)
        if rejects:
            self.consecutive_rejects += len(rejects)
            self.alerts.emit(
                "live.order.rejected", detail="\n".join(f"{r.order_id}: {r.reason}" for r in rejects),
                evidence={"rejects": len(rejects), "consecutive": self.consecutive_rejects})
            if self.consecutive_rejects >= 3:
                reason = f"连续拒单达到熔断阈值: {self.consecutive_rejects}"
                self.kill_switch.engage(reason)
                self.broker.cancel_all()
                self.alerts.emit("live.reject.fuse", detail=reason,
                                 evidence={"consecutive": self.consecutive_rejects})
        if fills:
            self.consecutive_rejects = 0
        return len(rejects)

    def _refresh_quotes(self, now: datetime) -> None:
        symbols = {str(symbol) for symbol in self.portfolio.positions}
        symbols.update(str(order.symbol) for order in self.broker.pending())
        if not symbols:
            # 空仓也是一个有效账户状态。持续记录现金净值，既让监控台能
            # 产生首个会话，也避免“没有持仓”被误显示成“核心未启动”。
            self.journal.record_equity(
                now.date(), cash=self.portfolio.cash, market_value=0.0
            )
            self.store.save(self.portfolio, self.state, self.last_prices, at=now)
            return
        quotes = self._market_get(sorted(symbols))
        self._latest_quotes.update(quotes)
        for raw, quote in quotes.items():
            if quote.price > 0:
                self.last_prices[Symbol.parse(raw)] = quote.price
        market_value = sum(
            position.total_qty * self.last_prices.get(symbol, position.avg_cost)
            for symbol, position in self.portfolio.positions.items()
        )
        self.journal.record_equity(
            now.date(), cash=self.portfolio.cash, market_value=market_value
        )
        self.store.save(self.portfolio, self.state, self.last_prices, at=now)
