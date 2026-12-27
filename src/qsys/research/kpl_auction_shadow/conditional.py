"""固定入场样本的离线执行实验。只接收日期、标的和行情，不重演全市场选股。"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from math import isfinite

import polars as pl

from qsys.backtest.corporate import CorporateAction
from qsys.backtest.engine import BacktestEngine, BacktestResult
from qsys.backtest.runner import cost_model
from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Order, OrderType, Side, to_cents
from qsys.core.types import Symbol
from qsys.data.feed import Adjustment
from qsys.markets.ashare import ashare_pipeline, board_of
from qsys.research.kpl_auction_shadow.rules import (
    SentimentDecision, compute_entry_qty, evaluate_exit_e3, is_valid_limit_price,
)
from qsys.strategy.base import Strategy
from qsys.strategy.kpl_auction_resonance import AUCTION_DECIDE_TIME, ENTRY_TIME, EXIT_MONITOR_TIMES

DECISIONS = (ENTRY_TIME, *EXIT_MONITOR_TIMES)
DELAY = timedelta(minutes=1)


@dataclass(frozen=True)
class Entry:
    symbol: Symbol
    previous_day: date
    previous_amount: float
    auction_at: datetime
    auction_amount: float


@dataclass(frozen=True)
class Minute:
    visible_at: datetime
    close: float
    lots: float


@dataclass
class History:
    calendar: list[date]  # 含样本起点的前一交易日
    daily: pl.DataFrame
    minutes: dict[tuple[datetime, Symbol], Minute]
    limits: dict[date, dict[Symbol, tuple[float, float]]]
    entries: dict[date, list[Entry]]
    regimes: dict[date, SentimentDecision]  # 按上一交易日索引
    actions: dict[date, list[CorporateAction]]
    suspended: set[tuple[date, Symbol]]

    def get(self, symbols, start, end, *, as_of, adjustment=Adjustment.NONE):
        if adjustment != Adjustment.NONE:
            raise ValueError("回放只允许原始价格")
        if as_of < datetime.combine(end, time(15)):
            raise ValueError("日线尚未收盘")
        return self.daily.filter(pl.col("symbol").is_in(symbols), pl.col("dt").is_between(start, end))

    def quote(self, at, symbol):
        bar = self.minutes.get((at, symbol))
        if (not bar or bar.visible_at != at or not isfinite(bar.close) or bar.close <= 0
                or not isfinite(bar.lots) or bar.lots < 0):
            raise ValueError(f"{at} {symbol} 缺少可见的分钟价量")
        return bar

    def prices(self, day, at, symbols):
        result = {}
        for symbol in symbols:
            bar = self.quote(datetime.combine(day, at), symbol)
            result[symbol] = (bar.close, bar.lots)
        return result


@dataclass(frozen=True)
class Decision:
    at: datetime
    symbol: Symbol
    side: Side
    qty: int
    reason: str


class _Replay(Strategy):
    def __init__(self, history):
        self.history = history
        self.ledger: list[Order] = []
        self.settled = 0
        self.decisions = []
        self.bought = {}
        self.peaks = {}

    def on_init(self, ctx):
        times = [datetime.combine(date.min, t) for t in DECISIONS]
        ctx.schedule.checkpoint(*(t.time() for moment in times for t in (moment, moment + DELAY)))

    def on_checkpoint(self, ctx, at):
        if at not in DECISIONS:
            # 订单方向与数量已在前一个事件冻结。撮合仅使用下一完整分钟的量。
            for order in self.ledger[self.settled:]:
                if ctx.now != order.created_at + DELAY:
                    raise ValueError("撮合时序错误")
                ctx.order.submit(order.symbol, order.side, order.qty, OrderType.MARKET)
            self.settled = len(self.ledger)
            return

        day = ctx.now.date()
        held = sorted((s for s in ctx.portfolio.symbols if ctx.portfolio.position(s).total_qty), key=str)
        if set(held) != set(self.bought):
            raise ValueError("策略与持仓不一致")
        if at == ENTRY_TIME:
            self.buy(ctx, day, held)
            return
        for symbol in held:
            pos = ctx.portfolio.position(symbol)
            if not pos.available_qty or (day, symbol) in self.history.suspended:
                continue
            exit_rule = evaluate_exit_e3(
                cur_price=self.history.quote(ctx.now, symbol).close, avg_cost=pos.avg_cost,
                prev_peak_ret=self.peaks[symbol], limit_up=self.history.limits[day][symbol][0],
                now_time=at, buy_date=self.bought[symbol], today=day, available_qty=pos.available_qty,
            )
            self.peaks[symbol] = round(exit_rule.new_peak_ret, 6)
            if exit_rule.should_sell:
                self.record(Decision(ctx.now, symbol, Side.SELL, pos.available_qty, exit_rule.reason))

    def record(self, order):
        self.decisions.append(order)
        if order.qty:
            # 独立模拟委托在决策点生效，不接受改量或撤单。引擎下一事件负责结算。
            self.ledger.append(Order(
                f"fixed-{len(self.ledger)}", order.symbol, order.side, order.qty,
                OrderType.MARKET, None, order.at,
            ))

    def buy(self, ctx, day, held):
        entries = self.history.entries.get(day, [])
        if not entries:
            return
        prev = self.history.calendar[self.history.calendar.index(day) - 1]
        rule = self.history.regimes[prev]
        slots = rule.max_slots - len(held)
        cash = ctx.portfolio.cash
        equity = ctx.portfolio.total_value
        remaining = max(0., equity * rule.max_exposure - (equity - cash))
        for e in sorted(entries, key=lambda x: str(x.symbol)):
            s = e.symbol
            if (e.previous_day != prev or e.auction_at.date() != day
                    or not time(9, 25) <= e.auction_at.time() <= AUCTION_DECIDE_TIME
                    or not all(isfinite(v) and v > 0 for v in (e.previous_amount, e.auction_amount))):
                raise ValueError(f"{day} {s} 成交额或竞价时点无效")
            px = self.history.quote(ctx.now, s).close
            up, down = self.history.limits[day][s]
            qty = 0
            if (day, s) in self.history.suspended:
                reason = "停牌"
            elif s in held:
                reason = "已有持仓"
            elif slots <= 0:
                reason = "仓位已满或冰点"
            else:
                qty = compute_entry_qty(
                    budget=min(remaining, equity * rule.per_slot_budget), avail_cash=cash * 0.995,
                    buy_price=px, prev_amount=e.previous_amount, bid_amt=e.auction_amount,
                    limit_up=up, limit_down=down,
                )
                reason = rule.regime if qty else "价格或资金约束"
            self.record(Decision(ctx.now, s, Side.BUY, qty, reason))
            if qty:
                cash -= qty * px
                remaining -= qty * px
                slots -= 1

    def on_fill(self, ctx, fill):
        # 部分卖出保留买入日和高水位，下次检查点按实际剩余仓位重新判断。
        s = fill.symbol
        if fill.side == Side.BUY:
            self.bought[s] = ctx.now.date()
            self.peaks[s] = 0.
        elif not ctx.portfolio.position(s).total_qty:
            del self.bought[s]
            del self.peaks[s]


def replay(history: History, cash: float) -> tuple[BacktestResult, list[Decision]]:
    days = history.calendar[1:]
    if (not days or history.calendar != sorted(set(history.calendar)) or not history.entries
            or not set(history.entries) <= set(days) or not isfinite(cash) or cash <= 0):
        raise ValueError("回放区间、样本或资金无效")
    symbols = {e.symbol for entries in history.entries.values() for e in entries}
    if not symbols or any(len({e.symbol for e in es}) != len(es) for es in history.entries.values()):
        raise ValueError("空样本或重复入场")
    closes = {}
    for day, code, price in history.daily.select("dt", "symbol", "close").iter_rows():
        key = (day, Symbol.parse(code))
        if key in closes or not isfinite(price) or price <= 0:
            raise ValueError("重复或无效收盘价")
        closes[key] = price
    for day in days:
        for s in symbols:
            up, down = history.limits[day][s]
            if not (is_valid_limit_price(up) and is_valid_limit_price(down) and up > down
                    and (day, s) in closes):
                raise ValueError(f"{day} {s} 行情不完整")
    for day, actions in history.actions.items():
        for action in actions:
            if (day != action.ex_date or action.symbol not in symbols or action.stock_per_share
                    or not isfinite(action.cash_per_share)):
                raise ValueError("此样本仅支持日期匹配的现金分红")
    fees, slippage, _ = cost_model(False)
    strategy = _Replay(history)
    engine = BacktestEngine(
        strategy, feed=history, calendar=AShareCalendar(history.calendar),
        universe=sorted(symbols, key=str), initial_cash=cash, pipeline=ashare_pipeline(),
        fees=fees, slippage=slippage, price_limits=lambda start, end: history.limits,
        intraday=history.prices, corporate_actions=history.actions,
        boards={s: board_of(s.code) for s in symbols}, volume_cap=0.05,
    )
    result = engine.run(days[0], days[-1])
    if strategy.settled != len(strategy.ledger):
        raise ValueError("存在未结算的模拟委托")
    _reconcile(history, result, strategy.ledger, closes, cash)
    return result, strategy.decisions


def _reconcile(history, result, ledger, closes, cash):
    orders = {o.order_id: o for o in result.orders}
    expected = [(o.created_at + DELAY, o.symbol, o.side, o.qty) for o in ledger]
    if len(orders) != len(result.orders) or len({(o.symbol, o.created_at) for o in ledger}) != len(ledger):
        raise ValueError("重复委托")
    if expected != [(o.created_at, o.symbol, o.side, o.qty) for o in result.orders]:
        raise ValueError("冻结意向与引擎委托不一致")
    outstanding = {k: o.qty for k, o in orders.items()}
    fills = defaultdict(list)
    for reject in result.rejects:
        o = orders[reject.order_id]
        if reject.qty <= 0 or (reject.at, reject.symbol, reject.side) != (o.created_at, o.symbol, o.side):
            raise ValueError("拒单与委托不一致")
        outstanding[reject.order_id] -= reject.qty
    used = defaultdict(int)
    for f in result.fills:
        o = orders[f.order_id]
        bar = history.quote(f.filled_at, f.symbol)
        up, down = history.limits[f.filled_at.date()][f.symbol]
        if not down <= f.price <= up or (f.filled_at.date(), f.symbol) in history.suspended:
            raise ValueError("成交违反价格限制或停牌约束")
        used[f.order_id] += f.qty
        if ((f.filled_at, f.symbol, f.side) != (o.created_at, o.symbol, o.side)
                or f.qty <= 0 or used[f.order_id] > int(bar.lots * 100 * 0.05)):
            raise ValueError("成交时点或容量异常")
        outstanding[f.order_id] -= f.qty
        fills[f.filled_at.date()].append(f)
    # 通用引擎按日扣已成交股数。若重复扣减会改变独立分钟容量，禁止输出绩效。
    consumed = defaultdict(int)
    for order in result.orders:
        key = order.created_at.date(), order.symbol
        lots = history.quote(order.created_at, order.symbol).lots
        cap = int(lots * 100 * 0.05)
        if min(order.qty, cap) > max(0, cap - consumed[key]):
            raise ValueError("同日已成交量干扰独立分钟容量")
        consumed[key] += used[order.order_id]
    if any(outstanding.values()):
        raise ValueError("订单数量未闭合")
    qty = defaultdict(int)
    positions = defaultdict(dict)
    for d, s, n in result.positions.select("dt", "symbol", "qty").iter_rows():
        if n:
            positions[d][s] = n
    if result.equity["dt"].to_list() != history.calendar[1:]:
        raise ValueError("缺少净值记录")
    for day, actual, value in result.equity.select("dt", "cash", "total_value").iter_rows():
        for action in history.actions.get(day, []):
            n = qty[action.symbol]
            cash = to_cents(cash + to_cents(n * action.cash_per_share))
            qty[action.symbol] += int(n * action.stock_per_share)
        available = qty.copy()
        for f in fills[day]:
            cash = to_cents(cash + f.cash_delta)
            if f.side == Side.SELL:
                available[f.symbol] -= f.qty
                if available[f.symbol] < 0:
                    raise ValueError("卖出超过 T+1 可用数量")
                qty[f.symbol] -= f.qty
            else:
                qty[f.symbol] += f.qty
        market = sum(n * closes[day, s] for s, n in qty.items() if n)
        if (cash < 0 or actual != cash or value != to_cents(cash + market)
                or positions[day] != {str(s): n for s, n in qty.items() if n}):
            raise ValueError(f"{day} 现金、持仓或净值不一致")
