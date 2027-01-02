"""#971 扩大池单本 A–X0 隔离仿真。输入和时钟均为研究情景，无账户、网络或存储入口。

调用方提供已冻结的竞价入选、七态预算与下单参数，不在这里推断信号或认证来源。
09:32 一次计划，每股一次限价委托，以提交时的同步快照建立累计量基线，下一分钟
每股只撮合一次，09:34 撤余。15:01 按当日收盘价估值，20:10 取 Portfolio 结算。
次日只核对开账和可卖，不推演退出，不进入五组封日。除 MarketQuote 使用元外均为分。
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite

from qsys.backtest.runner import cost_model
from qsys.core.calendar import TradingCalendar
from qsys.core.portfolio import Portfolio
from qsys.core.trading import Order, OrderType, Side
from qsys.core.types import Market, Symbol
from qsys.live.messages import MarketQuote
from qsys.markets.ashare import LOT_SIZE, ashare_pipeline, board_of
from qsys.paper.broker import PaperBroker
from qsys.research.kpl_auction_shadow import entry_ledger as ledger
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ

CAPITAL = 10_000_000
# 只校验研究上限。过热分歧必须由外部规则给出明确预算，不能在这里择档。
_CEILINGS = {"冰点延续": 0, "冰点局部修复": 10, "冰点全面修复": 30, "中性市场": 50,
             "强势延续": 90, "过热分歧": 50, "明确退潮": 0}


@dataclass(frozen=True)
class Decision:
    day: date
    source: str
    symbols: tuple[Symbol, ...]
    first_seen: datetime
    received: datetime
    frozen: datetime
    available: datetime
    rule: str
    regime: str
    budget: int
    planned: datetime


@dataclass(frozen=True)
class Ticket:
    symbol: Symbol
    target: int  # 未经组合预算裁剪的目标金额
    reference: int  # 09:32 分钟收价
    limit: int  # 事先确定的买入限价
    baseline: MarketQuote  # 同步提交快照，时标即模拟提交时刻
    reference_available: datetime


@dataclass(frozen=True)
class Simulation:
    book: ledger.Book
    decision: Decision
    receipts: tuple[ledger.Receipt, ...]
    settled: ledger.Statement
    overnight: ledger.Statement


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _cents(value):
    _require(type(value) in (float, int) and isfinite(value) and 0 <= value < 10**9, "金额异常")
    cents = Decimal(str(value)) * 100
    _require(cents == int(cents), "价费不能无损转分")
    return int(cents)


def _clock(moment, day):
    _require(type(moment) is datetime and moment.utcoffset() is not None, "时标缺证")
    local = moment.astimezone(BJ_TZ)
    _require(local.date() == day, "输入跨日")
    return local.time()


def _check_symbol(s):
    _require(isinstance(s, Symbol), "非证券标识")
    _require(s.code.isascii() and type(s.market) is Market and (
        (s.market == Market.SH and s.code.startswith(("600", "601", "603", "605", "688", "689")))
        or (s.market == Market.SZ and s.code.startswith(("000", "001", "002", "003", "300", "301")))
    ), "非支持的沪深股票")


def _validate(d, tickets):
    _require(type(d.day) is date and all(type(s) is str and s.strip() == s and s
                                        for s in (d.source, d.rule, d.regime)), "冻结来源或规则缺证")
    _require(d.regime in _CEILINGS and type(d.budget) is int
             and 0 <= d.budget <= CAPITAL * _CEILINGS[d.regime] // 100, "七态预算缺证或越界")
    seen, received, frozen, available, planned = (
        _clock(t, d.day) for t in (d.first_seen, d.received, d.frozen, d.available, d.planned)
    )
    _require(time(9, 25, 15) <= seen <= received <= frozen <= available < time(9, 32)
             and time(9, 32) <= planned < time(9, 33), "竞价或计划时标不符")
    _require(type(d.symbols) is tuple and type(tickets) is tuple
             and all(isinstance(t, Ticket) and isinstance(t.symbol, Symbol) for t in tickets)
             and tuple(t.symbol for t in tickets) == d.symbols
             and len(set(d.symbols)) == len(tickets), "入选与计划名单不符")
    _require(d.regime != "冰点局部修复" or len(tickets) <= 1, "局部修复仅允许单只")
    for t in tickets:
        s = t.symbol
        _check_symbol(s)
        _require(all(type(x) is int and 0 < x <= CAPITAL for x in (t.reference, t.limit, t.target))
                 and t.target >= t.reference * LOT_SIZE, "计划金额或整手价格异常")
        _require(time(9, 32) <= _clock(t.reference_available, d.day)
                 < planned.replace(microsecond=0), "检查价尚不可用")


def _turnover(q, base=None, reference=None):
    # 先为最新价和本段实际出现的极值留出成交，再核对剩余量额。
    qty = q.volume - (base.volume if base else 0)
    amount = (Decimal(str(q.amount)) - (Decimal(str(base.amount)) if base else 0)) * 100
    low, high, last = _cents(q.low), _cents(q.high), _cents(q.price)
    _require(_cents(q.lower_limit) <= low <= last <= high <= _cents(q.upper_limit)
             and low <= _cents(q.open) <= high, "行情价区间异常")
    if base:
        _require(q.open == base.open and q.low <= base.low and q.high >= base.high,
                 "日内价格区间倒退")
    _require(qty >= 0 and amount == int(amount), "累计量额异常")
    extremes = set()
    if not base or q.low < base.low:
        extremes.add(low)
    if not base or q.high > base.high:
        extremes.add(high)
    if reference is not None:
        _require(qty > 0 and low <= reference <= high, "检查价没有在先成交支持")
        extremes.add(reference)
    if not qty:
        _require(not amount and (not base or (base.price == q.price and not extremes)),
                 "无增量时量额或价格变更")
        return
    # 当日首笔与末笔可分别兼作极值。只有一股成交时二者必须相同。
    required = [last]
    if not base or not base.volume:
        opening = _cents(q.open)
        if qty > 1 or opening != last:
            required.append(opening)
    required.extend(extremes.difference(required))
    rest = qty - len(required)
    _require(rest >= 0 and low * rest <= amount - sum(required) <= high * rest,
             "最新价与成交量额不符，无法支持检查价或日内极值")


def _quote(q, symbol, day, point, reference=None):
    _require(isinstance(q, MarketQuote) and q.symbol == str(symbol) and q.tick_size == .01,
             "行情证券或价格档位错误")
    clock = _clock(q.at, day)
    received = _clock(q.received_at, day)
    _require(clock.replace(second=0, microsecond=0) == point and clock <= received
             and received.replace(second=0, microsecond=0) == point,
             "行情时序异常")
    _require(type(q.volume) is int and 0 <= q.volume <= 10**12 and isfinite(q.amount)
             and q.amount >= 0 and (q.volume == 0) == (q.amount == 0), "累计量额异常")
    low, high = _cents(q.lower_limit), _cents(q.upper_limit)
    _require(0 < low < high and low <= _cents(q.price) <= high, "直取限价或成交价异常")
    _turnover(q, reference=reference)
    return low, high


def _reserve(fees, t, qty):
    gross = t.limit * qty
    return gross + _cents(fees.fee_for(Side.BUY, gross / 100, symbol=str(t.symbol)))


def _submit_buys(d, tickets, broker, fees, events, emit, budget, held=(), prefix="", selection=None):
    point = _clock(d.planned, d.day).replace(second=0, microsecond=0)
    plans = {}
    for t in tickets:
        qty = t.target // t.reference // LOT_SIZE * LOT_SIZE
        plans[t.symbol] = qty
        basis = f"{d.rule}/{d.regime}/{d.budget}/{t.target}/{t.reference}/{t.limit}"
        if prefix:
            basis += f"/可用上限={budget}"
        plan = ledger.Plan(t.symbol, Side.BUY, qty, selection or prefix + "selection", basis)
        emit(f"{prefix}plan:{t.symbol}", d.planned, plan)

    pending = {}
    frozen = {}
    for t in tickets:
        s, q = t.symbol, t.baseline
        low, high = _quote(q, s, d.day, point, t.reference)
        # 成功与受阻都会消费前一笔后的剩余预算，统一在分支前校验。
        _require(events[-1].available < q.at.replace(microsecond=0), "前序计划或冻结尚不可用")
        _require(q.at == q.received_at and low <= t.reference <= high and low <= t.limit < high,
                 "提交基线不同步或价格越界")
        qty = plans[s]
        required = _reserve(fees, t, qty)
        reason = ""
        if s in held:
            reason = "当日已有隔夜批次，不重复买入"
        elif q.suspended or _cents(q.price) == high:
            reason = "停牌或涨停"
        elif required > budget - sum(frozen.values()):
            reason = "含费冻结超过剩余预算"
        if reason:
            emit(f"{prefix}blocked:{s}", q.at, ledger.Blocked(f"{prefix}plan:{s}", reason))
            continue
        broker.on_quote(q, limits=(q.upper_limit, q.lower_limit), board=board_of(s.code))
        key = f"{prefix}order:{s}"
        broker.submit(Order(key, s, Side.BUY, qty, OrderType.LIMIT, t.limit / 100, q.at))
        _require(not broker.poll_rejects() and broker.remaining(key) == qty, "提交拒绝，无法核账")
        emit(key, q.at, ledger.Submitted(f"{prefix}plan:{s}", required))
        pending[str(s)] = t
        frozen[key] = required
    return pending, frozen


def _match_buys(d, quotes, broker, fees, pending, frozen, emit, prefix=""):
    point = _clock(d.planned + timedelta(minutes=1), d.day).replace(second=0, microsecond=0)
    bought = {}
    _require(type(quotes) is tuple and len(quotes) == len(pending), "下一分钟行情缺证")
    for q in quotes:
        _require(isinstance(q, MarketQuote) and q.symbol in pending, "撮合行情重复或错配")
        t = pending.pop(q.symbol)
        s, base = t.symbol, t.baseline
        _quote(q, s, d.day, point)
        _require((q.upper_limit, q.lower_limit) == (base.upper_limit, base.lower_limit), "直取限价变更")
        _turnover(q, base)
        broker.on_quote(q, limits=(q.upper_limit, q.lower_limit), board=board_of(s.code))
        _require(not broker.poll_rejects(), "提交后拒单，无法核账")
        for fill in broker.poll_fills():
            key = fill.order_id
            _require(fill.symbol == s and fill.side == Side.BUY and key == f"{prefix}order:{s}"
                     and fill.filled_at == q.at and s not in bought, "买入成交错配")
            price, fee = _cents(fill.price), _cents(fill.fee)
            left = broker.remaining(key)
            # 仅剩撤单，不会再次成交。部分成交后留足剩余本金，费用不足时保留全部余款。
            balance = frozen[key] - price * fill.qty - fee
            remaining = min(balance, _reserve(fees, t, left)) if left else 0
            frozen[key] = remaining
            trade = f"{prefix}fill:{s}"
            bought[s] = (trade, fill.qty, price * fill.qty + fee)
            emit(trade, fill.filled_at, ledger.Execution(
                key, fill.qty, price, fee, balance - remaining, remaining,
            ), q.received_at)
    return bought


def _cancel_buys(broker, cancel, frozen, emit, prefix=""):
    for order in broker.pending():
        emit(f"{prefix}request:{order.symbol}", cancel, ledger.CancelRequested(order.order_id))
    broker.cancel_all(cancel, "下一分钟撮合结束")
    for ack in broker.poll_rejects():
        key = ack.order_id
        emit(f"{prefix}cancel:{ack.symbol}", ack.at, ledger.Cancelled(key, frozen[key], ack.reason))
        frozen[key] = 0
    _require(not broker.pending() and not any(frozen.values()), "未决委托或冻结未释放")


def simulate(calendar: TradingCalendar, decision: Decision, tickets: tuple[Ticket, ...],
             quotes: tuple[MarketQuote, ...], closes: tuple[tuple[Symbol, int], ...]) -> Simulation:
    """quotes 只含已提交各股的下一分钟快照。模拟撮合器同步消费网关返回值。

    received_at 只用作模拟撮合可见时间，不代表生产策略实收。缺证、乱序和未支持的
    委托终态均拒绝整次仿真。调用方须保留输入，按原始顺序还原当时决策。
    """
    d = decision
    _validate(d, tickets)
    _require(calendar.is_trading_day(d.day), "非交易日")
    tomorrow = calendar.next_session(d.day)
    book = ledger.Book(f"simulation:{d.rule}", d.day, "expanded", "A", CAPITAL, ledger.VERSION, "X0")
    account = Portfolio(CAPITAL / 100)
    fees, slippage, _ = cost_model(False, decimal_slippage=True)
    broker = PaperBroker(account, ashare_pipeline(), fees, slippage, volume_cap=.05)
    broker.begin_session()
    events = []

    def stamp(hour, minute=0, day=d.day):
        return datetime.combine(day, time(hour, minute), BJ_TZ)

    def emit(key, moment, payload, available=None):
        events.append(ledger.Receipt(book, len(events) + 1, key, moment, available or moment, payload))

    emit("open", stamp(9), ledger.Open(CAPITAL, ()))
    emit("selection", d.frozen, ledger.Selection("am", d.source, d.symbols), d.available)
    pending, frozen = _submit_buys(d, tickets, broker, fees, events, emit, d.budget)
    _match_buys(d, quotes, broker, fees, pending, frozen, emit)
    _cancel_buys(broker, stamp(9, 34), frozen, emit)

    def positions():
        _require(all(s == p.symbol for s, p in account.positions.items()), "账户持仓标识不符")
        return tuple((s, p.total_qty) for s, p in account.positions.items())

    _require(type(closes) is tuple and all(type(row) is tuple and len(row) == 2
             and isinstance(row[0], Symbol) and type(row[1]) is int for row in closes), "收盘缺证")
    prices = dict(closes)
    _require(len(prices) == len(closes) and prices.keys() == account.positions.keys(), "收盘持仓不符")
    for t in tickets:
        if t.symbol in prices:
            _require(_cents(t.baseline.lower_limit) <= prices[t.symbol] <= _cents(t.baseline.upper_limit),
                     "收盘价越界")
    emit("mark", stamp(15, 1), ledger.Mark(closes, stamp(15)))
    equity = account.total_value({s: p / 100 for s, p in closes})
    emit("settled", stamp(20, 10), ledger.Settlement(
        _cents(account.cash), positions(), _cents(equity), "simulation:portfolio",
    ))
    settled = ledger.replay(book, calendar, events, stamp(20, 11))
    _require(settled and settled.settled_at and all(p.available_qty == 0 for p in account.positions.values()),
             "当日结算或锁仓异常")
    account.unfreeze()
    emit("next", stamp(9, day=tomorrow), ledger.Open(_cents(account.cash), positions()))
    overnight = ledger.replay(book, calendar, events, stamp(9, 1, tomorrow))
    _require(overnight and all(account.position(lot.symbol).available_qty == lot.sellable == lot.qty
                               for lot in overnight.lots.values()), "次日可卖量不符")
    return Simulation(book, d, tuple(events), settled, overnight)
