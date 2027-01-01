"""#971 新五组 X0 离线回执核账。只消费有序回执，不推演选股、下单或成交。

金额和价格均为整数分，数量为股。实验从无持仓开始，不支持出入金和公司行为。
回执 id 即源事件的稳定标识，委托引用提交回执，卖出批次引用买入成交回执。
调用方提供完整的单账本有序流和受管日历。核账通过不代表来源已获正式认证。
"""

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Iterable

from qsys.core.calendar import TradingCalendar
from qsys.core.trading import Side
from qsys.core.types import Market, Symbol
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ

VERSION = "kpl-entry-x0-v1"
MORNING = (time(9, 32), time(9, 35), time(9, 45))
CLOSING = (time(14, 45), time(14, 55))


@dataclass(frozen=True)
class Book:
    experiment: str
    start: date
    pool: str
    group: str
    capital: int
    version: str
    exit_rule: str


@dataclass(frozen=True)
class Open:
    cash: int
    positions: tuple[tuple[Symbol, int], ...]


@dataclass(frozen=True)
class Selection:
    window: str
    source: str
    symbols: tuple[Symbol, ...]


@dataclass(frozen=True)
class Plan:
    symbol: Symbol
    side: Side
    qty: int
    reference: str  # 买入引用当日终筛，卖出引用隔夜批次
    decision: str  # 独立策略决策依据


@dataclass(frozen=True)
class Submitted:
    plan: str
    frozen: int  # 买单冻结金额，卖单冻结股数


@dataclass(frozen=True)
class Blocked:
    plan: str
    reason: str


@dataclass(frozen=True)
class Execution:
    order: str
    qty: int  # 本笔增量
    price: int
    fee: int  # 已计入成交价的滑点不重复扣
    released: int
    remaining: int  # 本笔后该订单剩余冻结


@dataclass(frozen=True)
class CancelRequested:
    order: str


@dataclass(frozen=True)
class Cancelled:
    order: str
    released: int
    reason: str


@dataclass(frozen=True)
class Mark:
    prices: tuple[tuple[Symbol, int], ...]
    close_at: datetime | None = None  # 盘后补算只允许显式绑定当日收盘价


@dataclass(frozen=True)
class Settlement:
    cash: int
    positions: tuple[tuple[Symbol, int], ...]
    equity: int
    source: str


@dataclass(frozen=True)
class Receipt:
    book: Book
    seq: int
    id: str
    occurred: datetime
    available: datetime
    payload: Open | Selection | Plan | Submitted | Blocked | Execution | CancelRequested | Cancelled | Mark | Settlement


@dataclass(frozen=True)
class Lot:
    symbol: Symbol
    bought: date
    qty: int
    sellable: int


@dataclass(frozen=True)
class Valuation:
    at: datetime
    price_at: datetime
    equity: int
    net_value: float
    drawdown: float

    @property
    def cumulative_return(self) -> float:
        return self.net_value - 1


@dataclass(frozen=True)
class Statement:
    book: Book
    receipts: tuple[Receipt, ...]
    cash: int
    frozen_cash: int
    lots: dict[str, Lot]
    status: dict[str, str]
    marks: tuple[Valuation, ...]
    current: Valuation | None
    settled_at: datetime | None

    @property
    def available_cash(self) -> int:
        return self.cash - self.frozen_cash


def _require(valid, reason):
    if not valid:
        raise ValueError(reason)


def _natural(n, minimum=0):
    return type(n) is int and n >= minimum


def _text(s):
    return isinstance(s, str) and bool(s.strip()) and s.strip() == s


def _local(t):
    _require(isinstance(t, datetime) and t.tzinfo is not None and t.utcoffset() is not None, "时标缺少时区")
    return t.astimezone(BJ_TZ)


def _symbol(s):
    return isinstance(s, Symbol) and s.code.isascii() and type(s.market) is Market


def _map(rows):
    _require(type(rows) is tuple and all(type(row) is tuple and len(row) == 2
             and _symbol(row[0]) and _natural(row[1], 1) for row in rows), "无效的持仓或价格")
    result = dict(rows)
    _require(len(rows) == len(result), "证券重复")
    return result


@dataclass
class _Order:
    plan: Plan
    unfilled: int
    frozen: int
    cancelling: bool = False


class _Ledger:
    def __init__(self, book: Book, calendar: TradingCalendar):
        self.book = book
        self.calendar = calendar
        self.day = None
        self.cash = self.peak = book.capital
        self.lots: dict[str, Lot] = {}
        self.plans: dict[str, Plan] = {}
        self.orders: dict[str, _Order] = {}
        self.status: dict[str, str] = {}
        self.selections: dict[str, Receipt] = {}
        self.batches = set()
        self.marks: list[Valuation] = []
        self.current = None
        self.settled_at = None

    def positions(self):
        result = {}
        for lot in self.lots.values():
            result[lot.symbol] = result.get(lot.symbol, 0) + lot.qty
        return result

    def frozen_cash(self):
        return sum(o.frozen for o in self.orders.values() if o.plan.side == Side.BUY)

    def open(self, day, event):
        if self.day is None:
            _require(day == self.book.start, "起始交易日缺证")
        else:
            _require(self.settled_at and self.calendar.next_session(self.day) == day, "缺结算或交易日不连续")
        _require(self.calendar.is_trading_day(day), "非交易日")
        _require(_natural(event.cash) and event.cash == self.cash and _map(event.positions) == self.positions(),
                 "期初与上日结算不符")
        self.day = day
        self.selections.clear()
        self.batches.clear()
        self.current = self.settled_at = None
        self.lots = {k: Lot(v.symbol, v.bought, v.qty, v.qty) for k, v in self.lots.items()}

    def plan(self, receipt, p, at):
        _require(_symbol(p.symbol) and _natural(p.qty, 1) and type(p.side) is Side
                 and _text(p.decision) and _text(p.reference), "无效计划")
        if p.side == Side.BUY:
            clock = at.time().replace(second=0, microsecond=0)
            window = "am" if clock in MORNING else "pm"
            _require(clock in MORNING or (clock in CLOSING and self.book.group in ("C", "D", "E")),
                     "该组不允许此入场时点")
            r = self.selections.get(window)
            _require(r and r.id == p.reference and r.available < at and p.symbol in r.payload.symbols,
                     "缺少决策前可用的当窗入选依据")
            # 一次入场的组可同批多股，不能在另一个检查点再次发起计划。
            if self.book.group in ("A", "C"):
                _require(all(w != window or t == clock for w, t, _ in self.batches), "重复单次窗口")
            key = window, clock, p.symbol
            _require(key not in self.batches, "重复批次")
            self.batches.add(key)
        else:
            lot = self.lots.get(p.reference)
            _require(lot and lot.symbol == p.symbol and lot.bought < self.day and p.qty <= lot.sellable,
                     "卖出批次不符或超过 T+1 可卖量")
        self.plans[receipt.id] = p
        self.status[receipt.id] = "planned"

    def submit(self, order_id, p, frozen):
        _require(_natural(frozen, 1), "冻结缺证")
        if p.side == Side.BUY:
            _require(frozen <= self.cash - self.frozen_cash(), "可用现金不足")
        else:
            lot = self.lots.get(p.reference)
            _require(lot and frozen == p.qty <= lot.sellable, "卖单重复冻结或超卖")
            self.lots[p.reference] = Lot(p.symbol, lot.bought, lot.qty, lot.sellable - frozen)
        self.orders[order_id] = _Order(p, p.qty, frozen)
        self.status[order_id] = "submitted"

    def execute(self, trade_id, e, order):
        p = order.plan
        _require(_natural(e.qty, 1) and e.qty <= order.unfilled and _natural(e.price, 1)
                 and all(_natural(n) for n in (e.fee, e.released, e.remaining)), "成交量、价费或冻结缺证")
        gross = e.qty * e.price
        buy = p.side == Side.BUY
        cost = gross + e.fee if buy else e.qty
        _require(order.frozen == cost + e.released + e.remaining and (buy or e.released == 0)
                 and (e.qty == order.unfilled) == (e.remaining == 0), "逐笔冻结不守恒")
        if buy:
            self.cash -= cost
            self.lots[trade_id] = Lot(p.symbol, self.day, e.qty, 0)
        else:
            self.cash += gross - e.fee
            lot = self.lots[p.reference]
            if lot.qty == e.qty:
                del self.lots[p.reference]
            else:
                self.lots[p.reference] = Lot(p.symbol, lot.bought, lot.qty - e.qty, lot.sellable)
        order.unfilled -= e.qty
        order.frozen = e.remaining
        _require(self.cash >= self.frozen_cash(), "费用侵占已冻结资金")
        if not order.unfilled:
            del self.orders[e.order]
            self.status[e.order] = "filled"
        elif not order.cancelling:
            self.status[e.order] = "partial"
        self.current = None  # 成交后不能沿用之前的估值

    def apply(self, r, at):
        e = r.payload
        if isinstance(e, Open):
            self.open(at.date(), e)
            return
        _require(self.day == at.date() and not self.settled_at, "当日尚未开账或已结算")
        clock = at.time()
        close = self.calendar.close_time(self.day).replace(tzinfo=BJ_TZ)
        if isinstance(e, (Plan, Submitted, Execution)):
            _require(time(9, 30) <= clock <= time(11, 30) or time(13) <= clock <= close.time(),
                     "交易时段外的计划、委托或成交")
        if isinstance(e, Selection):
            _require(e.window in ("am", "pm") and e.window not in self.selections and _text(e.source)
                     and all(old.payload.source != e.source for old in self.selections.values())
                     and type(e.symbols) is tuple and all(_symbol(s) for s in e.symbols)
                     and len(e.symbols) == len(set(e.symbols)), "终筛来源、成员或窗口无效")
            _require(time(9, 25, 15) <= clock < time(10) if e.window == "am" else
                     time(14, 45) <= clock < time(14, 46), "终筛时标不符")
            self.selections[e.window] = r
        elif isinstance(e, Plan):
            self.plan(r, e, at)
        elif isinstance(e, (Submitted, Blocked)):
            _require(_text(e.plan) and e.plan in self.plans, "计划缺失或已处理")
            p = self.plans.pop(e.plan)
            if isinstance(e, Blocked):
                _require(_text(e.reason), "缺受阻依据")
                self.status[e.plan] = "blocked"
            else:
                if p.side == Side.BUY:
                    am = self.selections.get("am")
                    if am and am.id == p.reference:
                        _require(clock < time(10), "早盘买单超窗")
                    else:
                        _require(clock < time(14, 57), "已停止新增买单")
                self.submit(r.id, p, e.frozen)
                self.status[e.plan] = "submitted"
        elif isinstance(e, (Execution, CancelRequested, Cancelled)):
            _require(_text(e.order) and e.order in self.orders, "委托不存在或已终结")
            order = self.orders[e.order]
            if isinstance(e, Execution):
                self.execute(r.id, e, order)
            elif isinstance(e, CancelRequested):
                _require(not order.cancelling, "重复撤单申请")
                order.cancelling = True
                self.status[e.order] = "cancelling"
            else:
                _require(order.cancelling and _text(e.reason) and _natural(e.released, 1)
                         and e.released == order.frozen, "撤单状态或释放量不符")
                p = order.plan
                if p.side == Side.SELL:
                    lot = self.lots[p.reference]
                    self.lots[p.reference] = Lot(p.symbol, lot.bought, lot.qty, lot.sellable + e.released)
                del self.orders[e.order]
                self.status[e.order] = "cancelled"
        elif isinstance(e, Mark):
            # 交易所收盘价时间和账户计算时间分开。收盘成交晚到时，保留旧视图，
            # 等成交已可见再以明确的收盘价重新估值，不得使用盘后其他时点的价格。
            price_at = at if e.close_at is None else _local(e.close_at)
            if e.close_at is not None:
                _require(price_at == close <= at, "收盘估值时标无效")
            _require(price_at <= close and (not self.marks or self.marks[-1].at < at)
                     and (self.current is None or self.current.price_at < price_at), "估值时标无效")
            prices = _map(e.prices)
            positions = self.positions()
            _require(prices.keys() == positions.keys(), "估值未覆盖全部持仓")
            equity = self.cash + sum(q * prices[s] for s, q in positions.items())
            self.peak = max(equity, self.peak)
            self.current = Valuation(at, price_at, equity, equity / self.book.capital, equity / self.peak - 1)
            self.marks.append(self.current)
        elif isinstance(e, Settlement):
            _require(self.current and self.current.price_at == close and not self.orders and not self.plans,
                     "缺收盘估值或仍有未决记录")
            _require(_text(e.source) and _natural(e.cash) and _natural(e.equity) and self.cash == e.cash
                     and self.positions() == _map(e.positions) and e.equity == self.current.equity,
                     "独立结算不符")
            self.settled_at = _local(r.available)
        else:
            raise ValueError("未知回执")


def replay(book: Book, calendar: TradingCalendar, receipts: Iterable[Receipt], cutoff: datetime) -> Statement | None:
    """返回当日可见前缀。无当日开账回执返回 None，账务冲突则拒绝整个结果。"""
    end = _local(cutoff)
    _require(not end.microsecond, "截止必须精确到秒")
    _require(type(book.start) is date and book.version == VERSION and book.exit_rule == "X0" and _text(book.experiment)
             and book.pool in ("expanded", "zt_only") and book.group in tuple("ABCDE")
             and type(book.capital) is int and book.capital in (10_000_000, 100_000_000), "账本标识不符")
    state = _Ledger(book, calendar)
    seen = set()
    history = []
    for r in receipts:
        available = _local(r.available)
        if available >= end:
            break
        at = _local(r.occurred)
        _require(r.book == book and type(r.book.capital) is int and _natural(r.seq, 1) and r.seq == len(history) + 1
                 and _text(r.id) and r.id not in seen, "账本错配、回执重复或序号不连续")
        _require(at <= available and (not history or (
            history[-1].available <= available and history[-1].occurred <= at)), "回执时标倒序")
        # 决策和估值只能依赖严格在本秒前可用的状态。外部逐笔成交可同秒到达，
        # 由源序号排序。同一批次的各股计划相互独立，不重复消费本批的账户状态。
        if history and isinstance(r.payload, (Open, Plan, Submitted, Mark, Settlement)):
            previous = history[-1]
            same_batch = (isinstance(r.payload, Plan) and isinstance(previous.payload, Plan)
                          and previous.occurred == at)
            if not same_batch:
                _require(previous.available < at.replace(microsecond=0), "入选依据或前序回执尚不可用")
        state.apply(r, at)
        history.append(r)
        seen.add(r.id)
    if state.day != end.date():
        return None
    return Statement(book, tuple(history), state.cash, state.frozen_cash(), state.lots,
                     state.status, tuple(state.marks), state.current, state.settled_at)
