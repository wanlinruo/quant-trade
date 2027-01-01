"""#971 扩大池 10 万 A–X0 连续隔离仿真。全程一个组合，不接交易或五组封日。

从首日空仓按受管交易日连续重放。调用方提供同一规则的冻结情景（无公司行为、
出入金或加仓），并留存原始输入。同步情景快照不代表生产实收。价格、现金均为分，
MarketQuote 仍为元和股。每个隔夜标的提供全天连续分钟的累计快照，按分钟、
证券代码排序。卖单另给实际模拟提交秒的同步基线；每笔仅用下一分钟增量。
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from math import isfinite

from qsys.backtest.runner import cost_model
from qsys.core.calendar import TradingCalendar
from qsys.core.portfolio import Portfolio
from qsys.core.trading import Order, OrderType, Side
from qsys.core.types import Symbol
from qsys.live.messages import MarketQuote
from qsys.markets.ashare import ashare_pipeline, board_of
from qsys.paper.broker import PaperBroker

from . import entry_ledger as ledger
from . import entry_simulation as sim
from .entry_simulation import _cents, _require
from .io_guard import BJ_TZ
from .rules import is_valid_limit_price

_CLOCKS = tuple(time(m // 60, m % 60) for m in (*range(571, 691), *range(781, 897)))


@dataclass(frozen=True)
class Session:
    decision: sim.Decision
    tickets: tuple[sim.Ticket, ...]
    buys: tuple[MarketQuote, ...]
    closes: tuple[tuple[Symbol, int], ...]
    minutes: tuple[MarketQuote, ...]
    submissions: tuple[MarketQuote, ...]


@dataclass(frozen=True)
class Trigger:
    lot: str
    at: datetime
    reason: str
    age: int
    peak: int
    price: int


@dataclass(frozen=True)
class Slip:
    """单笔交割。买入关联自身批次，卖出按该批逐笔分摊含费成本。"""
    plan: str
    order: str
    trade: str
    lot: str
    symbol: Symbol
    side: Side
    occurred: datetime
    available: datetime
    qty: int
    price: int
    fee: int
    net_cash: int
    realized: int | None


def _residual(cost, before, after):
    # 独立按剩余股数分摊成本，四舍五入到分。最终一笔带走全部尾差。
    return (2 * cost * after + before) // (2 * before)


def _slips(statement):
    plans, orders, costs, result = {}, {}, {}, []
    for r in statement.receipts:
        e = r.payload
        if isinstance(e, ledger.Plan):
            plans[r.id] = e
        elif isinstance(e, ledger.Submitted):
            orders[r.id] = e.plan
        elif isinstance(e, ledger.Execution):
            plan_id = orders[e.order]
            plan = plans[plan_id]
            realized = None
            if plan.side == Side.BUY:
                lot = r.id
                net = -e.price * e.qty - e.fee
                costs[lot] = (e.qty, -net)
            else:
                lot = plan.reference
                qty, basis = costs[lot]
                rest = _residual(basis, qty, qty - e.qty)
                costs[lot] = (qty - e.qty, rest)
                net = e.price * e.qty - e.fee
                realized = net - (basis - rest)
            result.append(Slip(plan_id, e.order, r.id, lot, plan.symbol, plan.side, r.occurred,
                               r.available, e.qty, e.price, e.fee, net, realized))
    _require(statement.book.capital + sum(x.net_cash for x in result) == statement.cash, "交割净额不符")
    return tuple(result), {k: cost for k, (qty, cost) in costs.items() if qty}


@dataclass(frozen=True)
class Review:
    statement: ledger.Statement
    triggers: tuple[Trigger, ...]
    slips: tuple[Slip, ...]
    costs: dict[str, int]


@dataclass(frozen=True)
class Path:
    book: ledger.Book
    receipts: tuple[ledger.Receipt, ...]
    triggers: tuple[Trigger, ...]

    def review(self, calendar: TradingCalendar, cutoff: datetime) -> Review | None:
        statement = ledger.replay(self.book, calendar, self.receipts, cutoff)
        if not statement:
            return None
        slips, costs = _slips(statement)
        return Review(statement, tuple(t for t in self.triggers if t.at < cutoff), slips, costs)


@dataclass
class _Lot:
    ref: str
    entered: int
    bought: date
    initial_qty: int
    initial_cost: int
    remaining_cost: int
    qty: int
    peak: int = 0
    trigger: Trigger | None = None

    def observe(self, q, age):
        if self.trigger:
            return
        price = _cents(q.price)
        if not q.suspended and q.volume:
            self.peak = max(price, self.peak)
        # 峰值从 T+1 首个有效样点开始，始终以原买入批次的实际含费成本为分母。
        reason = ""
        if age >= 5 and q.at.time() >= time(14, 55):
            reason = "第五日到期"
        elif not q.suspended and q.volume and price < _cents(q.upper_limit):
            if (self.peak * self.initial_qty * 100 >= self.initial_cost * 105
                    and (self.peak - price) * self.initial_qty * 100 >= self.initial_cost * 3):
                reason = "X0移动止盈"
            elif q.at.time() == time(14, 55):
                reason = "14:55未封板"
        if reason:
            self.trigger = Trigger(self.ref, q.at, reason, age, self.peak, price)
            return self.trigger


def _check_quote(q, symbol, moment, previous_close, prior):
    _require(isinstance(q, MarketQuote) and q.symbol == str(symbol) and q.at == moment
             and q.received_at == moment and moment.utcoffset() is not None
             and q.at.isoformat() == moment.isoformat() and q.tick_size == .01, "隔夜行情缺失或乱序")
    _require(_cents(q.prev_close) == previous_close and is_valid_limit_price(q.upper_limit)
             and 0 < _cents(q.lower_limit) <= previous_close <= _cents(q.upper_limit)
             and q.lower_limit < q.upper_limit, "前收或限价异常")
    _require(type(q.volume) is int and 0 <= q.volume <= 10**12 and (q.volume == 0) == (q.amount == 0),
             "隔夜累计量额异常")
    _require(isfinite(q.amount) and q.amount >= 0, "隔夜成交额异常")
    if not q.volume:
        _require(q.suspended and q.price == q.prev_close == q.open == q.high == q.low, "零量估值缺证")
    if prior:
        _require((q.upper_limit, q.lower_limit) == (prior.upper_limit, prior.lower_limit), "隔夜限价变化")
    sim._turnover(q, prior)


def _positions(account):
    _require(all(s == p.symbol for s, p in account.positions.items()), "组合持仓标识不符")
    return tuple((s, p.total_qty) for s, p in account.positions.items())


class _Run:
    def __init__(self, calendar, first, group="A", experiment="path"):
        self.calendar = calendar
        self.book = ledger.Book(f"{experiment}:{first.rule}", first.day, "expanded", group,
                                sim.CAPITAL, ledger.VERSION, "X0")
        self.account = Portfolio(sim.CAPITAL / 100)
        self.fees, slip, _ = cost_model(False, decimal_slippage=True)
        self.buy = PaperBroker(self.account, ashare_pipeline(), self.fees, slip, volume_cap=.05)
        self.sell = PaperBroker(self.account, ashare_pipeline(), self.fees, slip, volume_cap=.05)
        self.events = []
        self.triggers = []
        self.lots: dict[Symbol, dict[str, _Lot]] = {}
        self.basis = {}  # Portfolio 对同股按均价分摊，交割单则按成交批次分摊。
        self.closes = {}

    def emit(self, key, moment, payload, available=None):
        self.events.append(ledger.Receipt(self.book, len(self.events) + 1, key, moment,
                                          available or moment, payload))

    def check(self, cutoff, settled):
        state = ledger.replay(self.book, self.calendar, self.events, cutoff)
        _require(state and bool(state.settled_at) == settled and not state.frozen_cash
                 and state.cash == _cents(self.account.cash), "现金或结算不符")
        _, costs = _slips(state)
        _require(self.account.positions.keys() == self.lots.keys() == self.basis.keys()
                 and set(state.lots) == costs.keys() == {k for lots in self.lots.values() for k in lots}, "批次不符")
        for s, lots in self.lots.items():
            p = self.account.position(s)
            total = available = 0
            for ref, lot in lots.items():
                sellable = lot.qty if lot.bought < cutoff.date() else 0
                _require(state.lots[ref] == ledger.Lot(s, lot.bought, lot.qty, sellable)
                         and costs[ref] == lot.remaining_cost, "批次成本或可卖量不符")
                total += lot.qty
                available += sellable
            _require((p.total_qty, p.available_qty, _cents(p.cost_basis)) == (total, available, self.basis[s]),
                     "批次成本或可卖量不符")

    def record_buys(self, index, day, bought):
        for s, (trade, qty, cost) in bought.items():
            lots = self.lots.setdefault(s, {})
            _require(trade not in lots and all(lot.bought == day for lot in lots.values()), "重复成交或隔夜加仓")
            lots[trade] = _Lot(trade, index, day, qty, cost, cost, qty)
            self.basis[s] = self.basis.get(s, 0) + cost

    def observe(self, index, quotes):
        for s, q in quotes.items():
            for lot in self.lots.get(s, {}).values():
                signal = lot.observe(q, index - lot.entered + 1)
                if signal:
                    self.triggers.append(signal)

    def due(self, s):
        # 同股只排一单。触发同秒由成交插入顺序决定，未成交部分保留原优先级。
        return min((lot for lot in self.lots.get(s, {}).values() if lot.trigger),
                   key=lambda lot: lot.trigger.at, default=None)

    def match_sales(self, stamp, quotes):
        for order in self.sell.pending():
            s, key = order.symbol, order.order_id
            q = quotes[s]
            self.sell.on_quote(q, limits=(q.upper_limit, q.lower_limit), board=board_of(s.code))
            _require(not self.sell.poll_rejects(), "卖单提交后拒绝")
            for fill in self.sell.poll_fills():
                left = self.sell.remaining(key)
                _require(fill.order_id == key and fill.side == Side.SELL and fill.symbol == s
                         and fill.filled_at == stamp and left + fill.qty == order.qty, "卖出成交错配")
                self.emit(key + "/fill", stamp, ledger.Execution(
                    key, fill.qty, _cents(fill.price), _cents(fill.fee), 0, left))
                lot = self.due(s)
                _require(lot and lot.qty == order.qty, "卖出批次错配")
                total = sum(item.qty for item in self.lots[s].values())
                self.basis[s] = _residual(self.basis[s], total, total - fill.qty)
                lot.remaining_cost = _residual(lot.remaining_cost, order.qty, left)
                lot.qty = left
                pos = self.account.position(s)
                _require(pos.total_qty == pos.available_qty == total - fill.qty
                         and _cents(pos.cost_basis) == self.basis[s], "卖出余量或成本舍入不符")
                if not left:
                    del self.lots[s][lot.ref]
                    if not self.lots[s]:
                        del self.lots[s], self.basis[s]
        remaining = {o.order_id: self.sell.remaining(o.order_id) for o in self.sell.pending()}
        for key in remaining:
            self.emit(key + "/request", stamp, ledger.CancelRequested(key))
        self.sell.cancel_all(stamp, "卖单下一分钟未全部成交")
        for ack in self.sell.poll_rejects():
            _require(remaining.pop(ack.order_id, None) == ack.qty and ack.at == stamp, "卖单撤余不符")
            self.emit(ack.order_id + "/cancel", stamp, ledger.Cancelled(ack.order_id, ack.qty, ack.reason))
        _require(not remaining and not self.sell.pending(), "卖单仍有未决冻结")

    def sale_bases(self, stamp, ready, submissions):
        # 单本接口仍按原输入顺序严格消费，证券与秒位分别核对。
        return ((s, next(submissions, None)) for s in ready)

    def submit_sales(self, stamp, quotes, previous, submissions, ready_at, prefix=""):
        due = {s: lot for s in quotes if (lot := self.due(s))}
        if not due:
            return
        plan_at = max(ready_at, self.events[-1].available).replace(microsecond=0) + timedelta(seconds=1)
        _require(plan_at < stamp + timedelta(minutes=1), "无可用决策秒")
        plans = {}
        for s, lot in due.items():
            key = f"{prefix}{stamp.isoformat()}/sell/{s}"
            qty = lot.qty
            _require(qty <= self.account.position(s).available_qty, "卖出批次未解冻")
            plans[s] = (key, qty)
            self.emit(key, plan_at, ledger.Plan(s, Side.SELL, qty, lot.ref,
                                                f"{lot.trigger.reason}/{lot.trigger.at.isoformat()}"))
        ready = []
        for s, (key, qty) in plans.items():
            q = quotes[s]
            if q.suspended or not q.volume or q.price <= q.lower_limit:
                self.emit(key + "/blocked", plan_at, ledger.Blocked(key, "停牌、无量或跌停"))
                continue
            ready.append(s)
        for s, base in self.sale_bases(stamp, ready, submissions):
            key, qty = plans[s]
            _require(isinstance(base, MarketQuote) and base.at.utcoffset() is not None
                     and stamp < base.at < stamp + timedelta(minutes=1)
                     and self.events[-1].available < base.at.replace(microsecond=0), "卖单提交基线缺失或同秒")
            _check_quote(base, s, base.at.astimezone(BJ_TZ), self.closes[s], previous[s])
            previous[s] = base
            if base.suspended or base.price <= base.lower_limit:
                self.emit(key + "/blocked", base.at, ledger.Blocked(key, "提交时停牌或跌停"))
                continue
            order_id = key + "/order"
            self.sell.on_quote(base, limits=(base.upper_limit, base.lower_limit), board=board_of(s.code))
            # 滑点后已到跌停则保持挂单，下一分钟真实撤余，不能把事后拒单写成事前受阻。
            limit = (_cents(base.lower_limit) + 1) / 100
            self.sell.submit(Order(order_id, s, Side.SELL, qty, OrderType.LIMIT, limit, base.at))
            _require(not self.sell.poll_rejects() and self.sell.remaining(order_id) == qty, "卖单提交拒绝")
            self.emit(order_id, base.at, ledger.Submitted(key, qty))

    def open_day(self, at, prefix):
        self.buy.begin_session()
        self.sell.begin_session()
        self.account.unfreeze()
        self.emit(prefix + "open", at(time(9)), ledger.Open(_cents(self.account.cash), _positions(self.account)))
        self.check(at(time(9, 1)), False)

    def settle(self, at, prefix, closes):
        prices = ledger._map(closes)
        self.emit(prefix + "mark", at(time(15, 1)), ledger.Mark(closes, at(time(15))))
        equity = self.account.total_value({s: p / 100 for s, p in prices.items()})
        self.emit(prefix + "settled", at(time(20, 10)), ledger.Settlement(
            _cents(self.account.cash), _positions(self.account), _cents(equity), prefix + "portfolio"))
        self.check(at(time(20, 11)), True)
        self.closes = prices

    def session(self, index, data):
        d, tickets = data.decision, data.tickets
        sim._validate(d, tickets)
        day = d.day
        _require(self.calendar.is_trading_day(day) and self.calendar.close_time(day).time() == time(15),
                 "非标准交易日")
        _require(all(type(x) is tuple for x in (data.minutes, data.submissions, data.closes))
                 and all(isinstance(q, MarketQuote) for q in data.submissions), "情景输入异常")

        def at(clock):
            return datetime.combine(day, clock, BJ_TZ)

        prefix = f"{day}/"
        self.open_day(at, prefix)
        self.emit(prefix + "selection", d.frozen, ledger.Selection("am", d.source, d.symbols), d.available)

        held = sorted(self.lots, key=str)
        _require(len(data.minutes) == len(held) * len(_CLOCKS), "隔夜分钟不完整")
        minutes, submissions = iter(data.minutes), iter(data.submissions)
        previous = {}
        for clock in _CLOCKS:
            stamp = ready_at = at(clock)
            quotes = {}
            for s in held:
                q = next(minutes)
                _check_quote(q, s, stamp, self.closes[s], previous.get(s))
                previous[s] = quotes[s] = q
            self.match_sales(stamp, quotes)
            self.observe(index, quotes)
            if clock == time(9, 32):
                _require(stamp < d.planned.replace(microsecond=0), "持仓估值尚不可用")
                cash = _cents(self.account.cash)
                market = sum(_cents(quotes[s].price) * p.total_qty for s, p in self.account.positions.items())
                ceiling = (cash + market) * sim._CEILINGS[d.regime] // 100
                budget = min(d.budget, cash, max(0, ceiling - market))
                pending, frozen = sim._submit_buys(d, tickets, self.buy, self.fees, self.events,
                                                    self.emit, budget, held, prefix)
                # 隔夜标的即使禁止重买，买侧提交基线也必须落在同一条累计行情序列中。
                for t in tickets:
                    if t.symbol in previous:
                        base = t.baseline
                        _check_quote(base, t.symbol, base.at.astimezone(BJ_TZ),
                                     self.closes[t.symbol], previous[t.symbol])
                        previous[t.symbol] = base
            elif clock == time(9, 33):
                bought = sim._match_buys(d, data.buys, self.buy, self.fees, pending, frozen, self.emit, prefix)
                # 无成交也必须等到撮合报价实收，避免事后成交与否改变早先可见的卖单。
                ready_at = max((q.received_at.astimezone(BJ_TZ) for q in data.buys), default=stamp)
                self.record_buys(index, day, bought)
            elif clock == time(9, 34):
                sim._cancel_buys(self.buy, stamp, frozen, self.emit, prefix)
            # 午休和尾盘边界只锁定退出意图，下一可提交点重取基线。
            if clock not in (time(11, 30), time(14, 56)):
                self.submit_sales(stamp, quotes, previous, submissions, ready_at)
        _require(next(submissions, None) is None and not self.sell.pending() and not self.buy.pending(),
                 "多余提交基线或未决委托")
        prices = ledger._map(data.closes)
        _require(prices.keys() == self.account.positions.keys(), "收盘持仓不符")
        limits = {t.symbol: t.baseline for t in tickets} | previous
        for s, price in prices.items():
            _require(_cents(limits[s].lower_limit) <= price <= _cents(limits[s].upper_limit), "收盘越界")
        self.settle(at, prefix, data.closes)


def simulate_path(calendar: TradingCalendar, sessions: tuple[Session, ...]) -> Path:
    """仅返回完整核验的路径。窗口截止按 review 读取，不能拿最终持仓回填。"""
    _require(type(sessions) is tuple and sessions and all(isinstance(x, Session) for x in sessions),
             "缺少连续情景")
    first = sessions[0].decision
    run = _Run(calendar, first)
    sources = set()
    previous = None
    for index, data in enumerate(sessions):
        d = data.decision
        _require(d.rule == first.rule and d.source not in sources, "规则漂移或重复冻结来源")
        _require(previous is None or calendar.next_session(previous) == d.day, "交易日不连续")
        run.session(index, data)
        sources.add(d.source)
        previous = d.day
    return Path(run.book, tuple(run.events), tuple(run.triggers))
