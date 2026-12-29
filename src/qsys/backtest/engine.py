"""回测驱动器。

每个交易日的执行顺序是正确性的核心，顺序错了整个回测就错了：

  1. unfreeze()                     昨日及更早买入的份额解冻
  2. 应用当日除权除息                 持仓与现金调整
  3. on_session_start(ctx)          盘前，as_of = 09:15
  4. broker.on_market_data()        撮合昨日订单 @ 今日开盘
  5. 应用 fills + on_fill           今日成交**不**解冻（T+1 的物理基础）
  6. on_bar(ctx, bars)              as_of = 15:00，下单待明日成交
  7. on_session_end(ctx)            as_of = 15:30
  8. 记录当日净值

引擎持有全区间行情属基础设施；策略只能通过 ctx.data 取数，
其 as_of 恒等于 ctx.now——引擎绝不把未来 bar 交给策略。
"""

from __future__ import annotations

import hashlib
import json
from math import isfinite
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Callable

import polars as pl
import structlog

from qsys.backtest.continuous import ContinuousEvidence
from qsys.backtest.corporate import CorporateAction, apply_corporate_actions
from qsys.backtest.entry_fill import EntryFill, EntryFillMode, MinuteBar, decide
from qsys.backtest.fees import FeeModel
from qsys.backtest.sim_broker import SimBroker
from qsys.backtest.slippage import DecimalRateSlippage, SlippageModel
from qsys.core.calendar import TradingCalendar
from qsys.core.clock import BacktestClock, Phase
from qsys.core.constraints import ConstraintPipeline
from qsys.core.events import MarketSnapshot, Reject
from qsys.core.portfolio import Portfolio
from qsys.strategy.schedule import Schedule
from qsys.core.trading import Fill, Order, OrderType, Side, to_cents
from qsys.core.types import Bar, Symbol

log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class BacktestResult:
    equity: pl.DataFrame
    fills: tuple[Fill, ...]
    rejects: tuple[Reject, ...]
    run_id: str
    params: Mapping[str, object] = field(default_factory=dict)
    # 策略的结束状态，不能代表历史买入时的分支。
    state: Mapping[str, object] = field(default_factory=dict)
    orders: tuple[Order, ...] = ()
    positions: pl.DataFrame = field(default_factory=lambda: pl.DataFrame(schema={
        "dt": pl.Date, "symbol": pl.Utf8, "qty": pl.Int64,
        "available_qty": pl.Int64, "avg_cost": pl.Float64,
        "close": pl.Float64, "market_value": pl.Float64,
        "weight": pl.Float64, "unrealized_pnl": pl.Float64,
    }))
    # 竞价入场口径的统计：{"orders", "open"/"slippage"/"continuous"/"missed"/
    # "fallback_no_minute" 计数}。未配入场口径时为空。
    diagnostics: Mapping[str, object] = field(default_factory=dict)

    # 按买入委托号记录提交时的分支。None 仅供没有逐单快照的旧结果兼容。
    buy_tags: Mapping[str, str] | None = None

    independent_minutes: bool = False

    @property
    def final_value(self) -> float:
        if self.equity.height == 0:
            return 0.0
        return float(self.equity["total_value"].to_list()[-1])


class BacktestEngine:
    def __init__(
        self,
        strategy,
        *,
        feed,
        calendar: TradingCalendar,
        universe: Sequence[Symbol],
        initial_cash: float,
        pipeline: ConstraintPipeline,
        fees: FeeModel,
        slippage: SlippageModel,
        price_limits: Callable[[date, date], Mapping[date, Mapping[Symbol, tuple[float, float]]]],
        volume_cap: float = 0.05,
        opening_volume: Callable[[date, Sequence[Symbol]], Mapping[Symbol, float]] | None = None,
        corporate_actions: Mapping[date, Sequence[CorporateAction]] | None = None,
        params: Mapping[str, object] | None = None,
        boards: Mapping[Symbol, str] | None = None,
        checkpoints: Sequence[time] = (),
        auction_at: time | None = None,
        intraday: object | None = None,
        checkpoint_minute_lots: Callable[
            [date, time, Sequence[Symbol]], Mapping[Symbol, tuple[float, float]]
        ] | None = None,
        market: object | None = None,
        progress: Callable[[int, int, date], None] | None = None,
        schedule_validator: Callable[[tuple[time, ...], time | None], None] | None = None,
        entry_fill: EntryFill | None = None,
        entry_evidence: ContinuousEvidence | None = None,
        entry_minutes: Callable[
            [date, time, Sequence[Symbol]], Mapping[Symbol, MinuteBar]
        ] | None = None,
    ) -> None:
        self._strategy = strategy
        self._feed = feed
        self._calendar = calendar
        self._universe = tuple(universe)
        self._initial_cash = initial_cash
        self._pipeline = pipeline
        self._fees = fees
        self._slippage = slippage
        # 当日直取涨跌停价（stk_limit）。必传：漏接会让买单全被「缺价」拒绝（D-19）
        self._price_limits = price_limits
        self._volume_cap = volume_cap
        self._opening_volume = opening_volume
        self._actions = dict(corporate_actions or {})
        self._params = dict(params or {})
        self._boards = dict(boards or {})
        # 盘中检查点。不配则引擎行为与原来逐字节相同。
        self._checkpoints = tuple(sorted(checkpoints))
        # 配了竞价时刻，则开盘撮合推迟到那一刻之后——策略要先看到已结算的
        # 竞价价才能定量。不配则与原来完全一致。
        self._auction_at = auction_at
        # intraday(session, at, symbols) -> {symbol: (price, 截至该时刻的成交量)}
        # 离线检查点专用输入为该时刻刚结束的一分钟 (收盘价, 单根手数)。
        self._independent_minutes = checkpoint_minute_lots is not None
        if self._independent_minutes and volume_cap != 0.05:
            raise ValueError("独立分钟容量固定为 5%")
        if self._independent_minutes and (
            not callable(checkpoint_minute_lots) or any(x is not None for x in (
                intraday, market, opening_volume, auction_at, entry_fill, entry_minutes, entry_evidence,
            ))
        ):
            raise ValueError("独立分钟仅接受检查点分钟报价")
        self._intraday = checkpoint_minute_lots if self._independent_minutes else intraday
        self._market = market
        self._progress = progress
        self._schedule_validator = schedule_validator
        # 竞价入场口径。不配则竞价买单按开盘价 + 通用滑点，与原来完全一致。
        if (entry_fill is not None and entry_fill.mode is EntryFillMode.CONTINUOUS
                and entry_minutes is None):
            raise ValueError("continuous entry fill needs entry_minutes")
        self._entry_fill = entry_fill
        self._entry_minutes = entry_minutes
        self._entry_evidence = entry_evidence

    def _run_id(self, start: date, end: date) -> str:
        payload = json.dumps(
            {
                **({"checkpoint_volume": "minute-lots-v1"} if self._independent_minutes else {}),
                "strategy": type(self._strategy).__name__,
                "universe": sorted(str(s) for s in self._universe),
                "start": str(start),
                "end": str(end),
                "initial_cash": self._initial_cash,
                "volume_cap": self._volume_cap,
                **(self._slippage.identity() if isinstance(self._slippage, DecimalRateSlippage) else {}),
                **({"continuous": self._entry_evidence.identity()} if self._entry_evidence else {}),
                **({"matching": "visible-volume-v1"} if self._market is not None else {}),
                "params": {k: str(v) for k, v in sorted(self._params.items())},
                # 只在配了检查点时才进入 run_id：不配时哈希必须与扩展前一致，
                # 否则既有回测的 run_id 全变，可复现性就断了。
                **(
                    {"checkpoints": [t.isoformat() for t in self._checkpoints]}
                    if self._checkpoints
                    else {}
                ),
                **(
                    {"auction_at": self._auction_at.isoformat()}
                    if self._auction_at is not None
                    else {}
                ),
                **(
                    {"entry_fill": {"mode": self._entry_fill.mode.value,
                                    "slippage": self._entry_fill.slippage,
                                    "minute_at": self._entry_fill.minute_at.isoformat(),
                                    "price_stress": self._entry_fill.price_stress,
                                    "fallback_on_missing":
                                        self._entry_fill.fallback_on_missing}}
                    if self._entry_fill is not None
                    else {}
                ),
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

    def _load_bars_for(
        self, symbols: Sequence[Symbol], start: date, end: date,
    ) -> dict[date, dict[Symbol, Bar]]:
        """预取指定标的集合的全区间日线行情。"""
        if not symbols:
            return {}
        as_of = self._calendar.close_time(self._calendar.sessions_in_range(start, end)[-1])
        df = self._feed.get([str(s) for s in symbols], start, end, as_of=as_of)

        by_session: dict[date, dict[Symbol, Bar]] = {}
        for row in df.iter_rows(named=True):
            symbol = Symbol.parse(row["symbol"])
            by_session.setdefault(row["dt"], {})[symbol] = Bar(
                symbol=symbol, dt=row["dt"], open=row["open"], high=row["high"],
                low=row["low"], close=row["close"], volume=row["volume"],
                amount=row["amount"],
            )
        return by_session

    def _load_bars(self, start: date, end: date) -> dict[date, dict[Symbol, Bar]]:
        """预取全区间行情。这是引擎的基础设施，绝不交给策略。"""
        return self._load_bars_for(self._universe, start, end)

    def _quotes_at(self, session: date, at: time, portfolio) -> dict[Symbol, tuple]:
        """检查点报价。只问持仓里的标的——检查点只做退出。"""
        if self._intraday is None:
            return {}
        held = [s for s, p in portfolio.positions.items() if p.total_qty > 0]
        if not held:
            return {}
        return dict(self._intraday(session, at, held) or {})

    def _checkpoint_snapshot(self, session, quotes, prev_closes, limits) -> MarketSnapshot:
        """把检查点报价包成快照。

        SimBroker 按 `bar.open` 撮合，故此处把该时刻的价格放进 open——
        约束、滑点、费用、成交量上限全部复用既有那一条路径，不另写撮合。
        """
        bars = {
            symbol: Bar(
                symbol=symbol, dt=session, open=price, high=price, low=price,
                close=price, volume=volume, amount=price * volume,
            )
            for symbol, (price, volume) in quotes.items()
        }
        return MarketSnapshot(
            session=session, bars=bars, prev_closes=dict(prev_closes),
            boards=self._boards, limits=limits,
        )

    def run(self, start: date, end: date) -> BacktestResult:
        from qsys.strategy.context import Context, PortfolioView
        from qsys.strategy.orders import OrderApi

        sessions = self._calendar.sessions_in_range(start, end)
        if not sessions:
            if self._independent_minutes:
                raise ValueError("独立分钟需要非空交易区间")
            return BacktestResult(
                pl.DataFrame(schema={"dt": pl.Date, "cash": pl.Float64,
                                     "market_value": pl.Float64,
                                     "total_value": pl.Float64}),
                (), (), self._run_id(start, end), self._params,
            )

        bars_by_session = self._load_bars(start, end)
        loaded_symbols: set[Symbol] = set(self._universe)
        limits_by_session = self._price_limits(start, end)
        portfolio = Portfolio(self._initial_cash)
        broker = SimBroker(portfolio, self._pipeline, self._fees, self._slippage,
                           volume_cap=self._volume_cap)
        clock = BacktestClock(
            self._calendar, start, end, self._checkpoints, self._auction_at
        )
        state: dict[str, object] = {}

        def ensure_bars(symbols: Sequence[Symbol]) -> None:
            new_syms = [s for s in dict.fromkeys(symbols) if s not in loaded_symbols]
            if not new_syms:
                return
            extra = self._load_bars_for(new_syms, start, end)
            for dt_key, sym_bars in extra.items():
                bars_by_session.setdefault(dt_key, {}).update(sym_bars)
            loaded_symbols.update(new_syms)

        all_fills: list[Fill] = []
        all_rejects: list[Reject] = []
        all_orders: list[Order] = []
        equity_rows: list[dict[str, object]] = []
        position_rows: list[dict[str, object]] = []
        last_close: dict[Symbol, float] = {}
        prev_closes: dict[Symbol, float] = {}
        order_seq = 0
        entry_stats: dict[str, int] = {}

        buy_tags: dict[str, str] = {}

        class BacktestOrders(OrderApi):
            """与意图一同冻结标签，避免同一钩子中再次下单或隔夜换分支。"""

            def __init__(self, view, prices):
                super().__init__(view, prices)
                self._tags: list[str] = []

            def submit(self, symbol, side, qty, order_type=OrderType.MARKET, limit_price=None):
                tags = state.get("tags")
                tag = tags.get(str(symbol)) if side is Side.BUY and isinstance(tags, Mapping) else None
                super().submit(symbol, side, qty, order_type, limit_price)
                self._tags.append(tag if isinstance(tag, str) and tag.strip() else "UNKNOWN")

            def drain(self):
                self._tags.clear()
                return super().drain()

            def drain_tagged(self):
                tags = tuple(self._tags)
                return list(zip(self.drain(), tags, strict=True))

        def make_ctx(prices: Mapping[Symbol, float], schedule=None):
            view = PortfolioView.of(portfolio, prices)
            api = BacktestOrders(view, prices)
            return Context(clock, self._feed, view, api,
                           params=self._params, state=state,
                           market=self._market, schedule=schedule,
                           calendar=self._calendar), api

        # 隔夜、竞价与成交回调的委托分别排队，只有到期的委托才交给 broker。
        opening: list[Order] = []
        entries: list[Order] = []
        callbacks: list[Order] = []
        consumed: dict[Symbol, int] = {}

        def collect(api, at: datetime, *, auction=False, checkpoint=False) -> list[Order]:
            nonlocal order_seq
            orders = []
            intents = api.drain_tagged()
            if self._independent_minutes and intents and not checkpoint:
                raise ValueError("独立分钟禁止非检查点委托")
            if auction:
                intents.sort(key=lambda pair: pair[0].side is Side.BUY)
            for intent, tag in intents:
                order_seq += 1
                order = Order(f"o{order_seq}", intent.symbol, intent.side,
                              intent.qty, intent.order_type, intent.limit_price, at)
                if intent.side is Side.BUY:
                    buy_tags[order.order_id] = tag
                all_orders.append(order)
                orders.append(order)
            ensure_bars([o.symbol for o in orders])
            return orders

        def settle(at, prices, *, cumulative=False):
            all_rejects.extend(broker.poll_rejects())
            for fill in broker.poll_fills():
                if not cumulative:
                    consumed[fill.symbol] = consumed.get(fill.symbol, 0) + fill.qty
                portfolio.apply_fill(fill)
                all_fills.append(fill)
                fill_ctx, fill_api = make_ctx(prices)
                self._strategy.on_fill(fill_ctx, fill)
                callbacks.extend(collect(fill_api, at))

        def opening_lots(day: date, symbols: list[Symbol]) -> Mapping[Symbol, float]:
            if not symbols:
                return {}
            if self._opening_volume is not None:
                return self._opening_volume(day, symbols)
            if self._market is None:
                raise ValueError("opening volume source required")
            bound = self._market.bind(datetime.combine(day, open_at))
            raw = bound.opening_volume([str(s) for s in symbols], day)
            result = {}
            for symbol in symbols:
                lots = raw.get(str(symbol))
                if lots is None or not isfinite(lots) or lots < 0:
                    raise ValueError(f"{day} {symbol} 开盘成交量缺失或非法")
                result[symbol] = lots
            return result

        def minute_lots(at: datetime, minutes: Mapping[Symbol, MinuteBar]):
            # paid 首根可能包含竞价。扣除独立可见竞价手数只作保守上限，
            # 不重建价格。聚宽首根混合量与未经确认的来源不能用于放行。
            first = at.time() == time(9, 31)
            paid = [s for s, m in minutes.items() if first and m.source == "paid" and s in bars]
            auction = opening_lots(at.date(), paid)
            result = {}
            for symbol, minute in minutes.items():
                injected = self._market is None and minute.source is None
                if not injected and minute.source not in {"paid", "qmt", "joinquant"}:
                    raise ValueError(f"{at} {symbol} 未验证的分钟来源")
                lots = minute.volume
                if lots is None or not isfinite(lots) or lots < 0:
                    if self._market is not None:
                        raise ValueError(f"{at} {symbol} 分钟成交量缺失或非法")
                    continue
                if first and minute.source == "joinquant":
                    continue
                if symbol in paid:
                    if symbol not in auction:
                        raise ValueError(f"{at} {symbol} 开盘成交量缺失")
                    lots = max(0., lots - auction[symbol])
                result[symbol] = lots
            return result

        def match(at: datetime, orders: list[Order], buys: list[Order]) -> None:
            if not orders:
                return
            day = at.date()
            symbols = list(dict.fromkeys(o.symbol for o in orders))
            minutes: Mapping[Symbol, MinuteBar] = {}
            volumes: Mapping[Symbol, float] = {}
            if at.time() != open_at:
                assert self._entry_minutes is not None
                if self._entry_evidence:
                    symbols = [s for s in symbols if s in bars]
                minutes = self._entry_minutes(day, at.time(), symbols) or {}
                volumes = minute_lots(at, minutes)
            else:
                volumes = opening_lots(day, [s for s in symbols if s in bars])

            ids = {o.order_id for o in buys}
            decisions = {}

            def price(order: Order, bar: Bar):
                if rule is None or order.order_id not in ids:
                    return None
                entry_stats["orders"] = entry_stats.get("orders", 0) + 1
                # 统计定价结果。整手、资金与量帽约束后的实际成交以 fills 为准。
                decision = decide(rule, order, bar.open, minutes.get(order.symbol),
                                  self._slippage)
                if self._entry_evidence:
                    decisions[order.order_id] = decision
                if decision.price is not None and order.symbol in minutes and order.symbol not in volumes:
                    entry_stats["unusable_volume"] = entry_stats.get("unusable_volume", 0) + 1
                    return None, "volume cap: unusable minute volume"
                entry_stats[decision.outcome] = entry_stats.get(decision.outcome, 0) + 1
                return decision.price, decision.reason

            # 只取日线的 open。日内最高、最低、收盘与全天量不进入撮合快照。
            quotes = {s: (bars[s].open, volumes.get(s, float("nan"))) for s in symbols if s in bars}
            snapshot = self._checkpoint_snapshot(day, quotes, prev_closes, limits_by_session.get(day, {}))
            for order in orders:
                broker.submit(order)
            nf, nr = len(all_fills), len(all_rejects)
            broker.on_market_data(snapshot, at, pricer=price)
            settle(at, last_close)
            if self._entry_evidence and buys:
                self._entry_evidence.record(at, buys, minutes, volumes, self._volume_cap,
                                            all_fills[nf:], all_rejects[nr:], decisions)

        # 策略可以在 on_init 里自己声明调度（对应聚宽的 run_daily）。
        # 声明了就按它重建时钟；没声明则沿用构造时给的值，老策略不受影响。
        schedule = Schedule()
        init_ctx, init_api = make_ctx(last_close, schedule)
        self._strategy.on_init(init_ctx)
        if self._independent_minutes and init_api.drain():
            raise ValueError("独立分钟禁止初始化委托")
        if schedule.declared:
            clock = BacktestClock(
                self._calendar, start, end,
                schedule.checkpoints or self._checkpoints,
                schedule.auction_at or self._auction_at,
            )
            # 就地改引擎上的调度：run_id 是在最后算的，把它一并算进去，
            # 换了调度就是另一次运行——这是对的。
            self._checkpoints = clock.checkpoints
            self._auction_at = clock.auction_at

        if self._independent_minutes:
            times = clock.checkpoints
            if (clock.auction_at is not None or not times or len(set(times)) != len(times)
                    or any(t.tzinfo is not None or t.second or t.microsecond or not (
                        time(9, 32) <= t <= time(11, 30) or time(13, 1) <= t <= time(15)
                    ) for t in times)):
                raise ValueError("独立分钟需要唯一、有效的完整交易分钟且不能配置竞价")
        if self._schedule_validator is not None:
            self._schedule_validator(clock.checkpoints, clock.auction_at)

        open_at = time(9, 30)
        rule = self._entry_fill
        continuous = rule is not None and rule.mode is EntryFillMode.CONTINUOUS
        buy_at = rule.minute_at if continuous else open_at
        if continuous and (buy_at <= open_at or (clock.auction_at and buy_at <= clock.auction_at)):
            raise ValueError("continuous minute must follow open and decision")
        if not continuous and clock.auction_at and clock.auction_at > open_at:
            raise ValueError("cannot match a late decision at the open")

        for moment, phase in clock.ticks(matches=sorted({open_at, buy_at})):
            session = moment.date()
            bars = bars_by_session.get(session, {})

            if phase is Phase.SESSION_START:
                portfolio.unfreeze()
                if session in self._actions:
                    apply_corporate_actions(portfolio, self._actions[session])

                ctx, api = make_ctx(last_close)
                self._strategy.on_session_start(ctx)
                consumed.clear()
                opening.extend(collect(api, moment))

            elif phase is Phase.AUCTION:
                ctx, api = make_ctx(last_close)
                self._strategy.on_auction(ctx)
                for order in collect(api, moment, auction=True):
                    if order.side is Side.BUY:
                        entries.append(order)
                    elif moment.time() <= open_at:
                        opening.append(order)
                    else:
                        raise ValueError("cannot sell at the open after a late decision")

            elif phase is Phase.MATCH:
                due = opening if moment.time() == open_at else []
                buys = entries if moment.time() == buy_at else []
                match(moment, due + buys, buys)
                due.clear()
                buys.clear()

            elif phase is Phase.CHECKPOINT:
                # 钩子总是触发：「没持仓」与「没分钟线」是两回事，不能混为一谈。
                # 撮合只按实际拿到的报价来——没有报价的标的会被 SimBroker 以
                # 「no bar for this session」拒单并留痕，绝不拿收盘价冒充。
                quotes = self._quotes_at(session, moment.time(), portfolio)
                prices = {s: q[0] for s, q in quotes.items()}
                ctx, api = make_ctx({**last_close, **prices})
                self._strategy.on_checkpoint(ctx, moment.time())
                new_orders = [o for o in callbacks if o.created_at < moment]
                callbacks = [o for o in callbacks if o.created_at >= moment]
                new_orders.extend(collect(api, moment, checkpoint=True))
                if new_orders:
                    for order in new_orders:
                        broker.submit(order)
                    missing_quote_syms = [
                        o.symbol for o in new_orders if o.symbol not in quotes
                    ]
                    if missing_quote_syms and self._intraday is not None:
                        extra_quotes = dict(
                            self._intraday(session, moment.time(), list(dict.fromkeys(missing_quote_syms))) or {}
                        )
                        quotes.update(extra_quotes)
                        prices.update({s: q[0] for s, q in extra_quotes.items()})

                broker.on_market_data(
                    self._checkpoint_snapshot(
                        session, quotes, prev_closes, limits_by_session.get(session, {})
                    ), moment,
                    # None 让 broker 在该批次内按标的共享额度，不跨分钟累计。
                    consumed=None if self._independent_minutes else consumed,
                )
                settle(moment, {**last_close, **prices}, cumulative=True)

            elif phase is Phase.BAR:
                # 无更晚检查点的回调单沿用隔夜委托语义，次日开盘处理。
                opening.extend(callbacks)
                callbacks.clear()
                for symbol, bar in bars.items():
                    last_close[symbol] = bar.close
                ctx, api = make_ctx(last_close)
                self._strategy.on_bar(ctx, bars)
                opening.extend(collect(api, moment))

            else:  # SESSION_END
                ctx, api = make_ctx(last_close)
                self._strategy.on_session_end(ctx)
                opening.extend(collect(api, moment))

                market = sum(
                    held.total_qty * last_close.get(symbol, 0.0)
                    for symbol, held in portfolio.positions.items()
                )
                equity_rows.append({
                    "dt": session,
                    "cash": portfolio.cash,
                    "market_value": to_cents(market),
                    "total_value": to_cents(portfolio.cash + market),
                })
                total = portfolio.cash + market
                for symbol, held in portfolio.positions.items():
                    close = last_close.get(symbol, 0.0)
                    value = to_cents(held.total_qty * close)
                    position_rows.append({
                        "dt": session, "symbol": str(symbol), "qty": held.total_qty,
                        "available_qty": held.available_qty, "avg_cost": held.avg_cost,
                        "close": close, "market_value": value,
                        "weight": value / total if total else 0.0,
                        "unrealized_pnl": to_cents((close - held.avg_cost) * held.total_qty),
                    })
                prev_closes = dict(last_close)
                if self._progress is not None:
                    self._progress(len(equity_rows), len(sessions), session)

        equity = pl.DataFrame(
            equity_rows,
            schema={"dt": pl.Date, "cash": pl.Float64, "market_value": pl.Float64,
                    "total_value": pl.Float64},
        )
        log.info("backtest.finished", sessions=len(sessions), fills=len(all_fills),
                 rejects=len(all_rejects), entry=entry_stats)
        positions = pl.DataFrame(position_rows, schema={
            "dt": pl.Date, "symbol": pl.Utf8, "qty": pl.Int64,
            "available_qty": pl.Int64, "avg_cost": pl.Float64,
            "close": pl.Float64, "market_value": pl.Float64,
            "weight": pl.Float64, "unrealized_pnl": pl.Float64,
        })
        return BacktestResult(equity, tuple(all_fills), tuple(all_rejects),
                              self._run_id(start, end), self._params, state,
                              tuple(all_orders), positions, dict(entry_stats), buy_tags=buy_tags,
                              independent_minutes=self._independent_minutes)
