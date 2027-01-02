"""#971 扩大池 A–E 固定 X0 的连续隔离对照。只接受外部冻结的研究情景。

五组从各自 10 万元空仓起步。情景提供独立早尾终筛、各时点额度及 E 的确认，
不推定生产实收，不生成正式清单或封日。金额均为分，MarketQuote 沿用元和股。
分钟戳为同步快照时刻，不把尚未结束的分钟行情提前。输入必须由调用方原样保留。
"""
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta

from qsys.core.calendar import TradingCalendar
from qsys.core.types import Symbol
from qsys.live.messages import MarketQuote

from . import entry_ledger as ledger
from . import entry_path as path
from . import entry_simulation as sim
from .entry_simulation import _cents, _require
from .io_guard import BJ_TZ

_POINTS = ledger.MORNING + ledger.CLOSING
_WINDOWS = {"A": (0,), "B": (0, 1, 2), "C": (0, 3), "D": (0, 1, 2, 3, 4), "E": (0, 1, 2, 3, 4)}


@dataclass(frozen=True)
class Selection:
    source: str
    symbols: tuple[Symbol, ...]
    first_seen: datetime
    received: datetime
    frozen: datetime
    available: datetime


@dataclass(frozen=True)
class Bid:
    symbol: Symbol
    limit: int  # 随检查条件事先确定，不能取用基线价格决定计划
    baseline: MarketQuote


@dataclass(frozen=True)
class Checkpoint:
    source: str
    available: datetime
    planned: datetime
    regime: str
    stop_day: bool  # 外部提供，覆盖两次检查之间发生的日内停买
    budget: int  # 此时允许的当日累计新增上限，含费用
    bids: tuple[Bid, ...]
    e_bps: int  # E 本次增量占日预算的基点数
    confirmed: tuple[Symbol, ...]


@dataclass(frozen=True)
class Day:
    day: date
    rule: str
    budget: int  # 早盘前已冻结的全日新增上限
    budget_at: datetime
    am: Selection
    pm: Selection
    points: tuple[Checkpoint, ...]
    previous: tuple[tuple[Symbol, int], ...]
    closes: tuple[tuple[Symbol, int], ...]
    minutes: tuple[MarketQuote, ...]  # 分钟、代码升序。隔夜并集与当日两窗证券
    sales: tuple[MarketQuote, ...]  # 分钟内可供各组共用的模拟卖单基线


@dataclass(frozen=True)
class Allocation:
    at: datetime
    source: str
    regime: str
    locked: bool
    spent: int
    market: int
    remaining: int
    tranche: int
    skipped: tuple[tuple[Symbol, str], ...]


@dataclass(frozen=True)
class Snapshot:
    account: path.Review
    allocations: tuple[Allocation, ...]


@dataclass(frozen=True)
class Group:
    result: path.Path
    allocations: tuple[Allocation, ...]

    def review(self, calendar: TradingCalendar, cutoff: datetime) -> Snapshot | None:
        account = self.result.review(calendar, cutoff)
        if account is None:
            return None
        return Snapshot(account, tuple(a for a in self.allocations if a.at < cutoff))


def _at(day, clock):
    return datetime.combine(day, clock, BJ_TZ)


def _minute(t):
    return t.replace(second=0, microsecond=0)


def _check_inputs(day, sources):
    d = day.day
    _require(type(d) is date and ledger._text(day.rule) and ledger._natural(day.budget)
             and day.budget <= sim.CAPITAL and sim._clock(day.budget_at, d) < ledger.MORNING[0], "日额度缺证")
    _require(type(day.points) is tuple and len(day.points) == len(_POINTS), "检查点不完整")
    for window, start, end in ((day.am, time(9, 25, 15), time(9, 32)),
                               (day.pm, time(14, 45), time(14, 46))):
        _require(isinstance(window, Selection) and type(window.symbols) is tuple
                 and len(set(window.symbols)) == len(window.symbols), "终筛缺证或重复")
        for s in window.symbols:
            sim._check_symbol(s)
        seen, received, frozen, available = (
            sim._clock(t, d) for t in (window.first_seen, window.received, window.frozen, window.available)
        )
        _require(start <= seen <= received <= frozen <= available < end, "终筛时标不符")
    total = 0
    trial = set()
    for i, (clock, p) in enumerate(zip(_POINTS, day.points, strict=True)):
        window = day.am if i < 3 else day.pm
        _require(isinstance(p, Checkpoint) and _minute(ledger._local(p.planned)) == _at(d, clock)
                 and max(_at(d, clock), window.available) < ledger._local(p.available).replace(microsecond=0)
                 and p.available < p.planned.replace(microsecond=0), "检查条件缺证或同秒")
        _require(type(p.stop_day) is bool, "停买证据缺失")
        _require(p.regime in sim._CEILINGS and ledger._natural(p.budget)
                 and p.budget <= sim.CAPITAL * sim._CEILINGS[p.regime] // 100, "七态额度越界")
        if p.regime == "冰点局部修复":
            trial.update(window.symbols)
            _require(len(trial) <= 1, "局部修复仅允许单只")
        _require(type(p.bids) is tuple and all(isinstance(b, Bid) for b in p.bids)
                 and tuple(b.symbol for b in p.bids) == window.symbols, "检查名单偏离终筛")
        _require(type(p.confirmed) is tuple and set(p.confirmed) <= set(window.symbols)
                 and len(set(p.confirmed)) == len(p.confirmed) and ledger._natural(p.e_bps), "E 确认或比例缺证")
        total += p.e_bps
        _require(total <= 10000, "E 超出全日份额")
        ready = p.planned
        for b in p.bids:
            q = b.baseline
            _require(isinstance(q, MarketQuote) and _minute(ledger._local(q.at)) == _at(d, clock)
                     and ready < q.at.replace(microsecond=0), "买入基线乱序或同秒")
            ready = q.at
    for item in (day.am, day.pm, *day.points):
        _require(ledger._text(item.source) and item.source not in sources, "重复或缺少冻结来源")
        sources.add(item.source)


def _tape(day, held, last):
    # 全日并集只校验情景一致性。每组做决定时仅传入各自隔夜持仓和当前窗口。
    universe = held.union(day.am.symbols, day.pm.symbols)
    previous, closes = ledger._map(day.previous), ledger._map(day.closes)
    _require(previous.keys() == closes.keys() == universe
             and all(previous[s] == last[s] for s in universe & last.keys()), "跨日前收或收盘范围不符")
    _require(type(day.minutes) is tuple and len(day.minutes) == len(path._CLOCKS) * len(universe)
             and type(day.sales) is tuple, "分钟或卖出基线不完整")
    sales = {}
    by_name = {str(s): s for s in held}
    for q in day.sales:
        _require(isinstance(q, MarketQuote) and q.symbol in by_name, "卖出基线证券异常")
        clock = _minute(ledger._local(q.at)).time()
        key = (clock, by_name[q.symbol])
        _require(clock in path._CLOCKS and clock not in (time(11, 30), time(14, 56)) and key not in sales
                 and sim._clock(q.at, day.day) > clock, "卖出基线重复或时点无效")
        sales[key] = q

    minutes = iter(day.minutes)
    ordered = sorted(universe, key=str)
    points = dict(zip(_POINTS, day.points, strict=True))
    history, frames = {}, {}
    for clock in path._CLOCKS:
        quotes = {}
        for s in ordered:
            q = next(minutes)
            path._check_quote(q, s, _at(day.day, clock), previous[s], history.get(s))
            quotes[s] = history[s] = q
        frames[clock] = quotes
        if clock in points:
            for bid in points[clock].bids:
                s, base = bid.symbol, bid.baseline
                path._check_quote(base, s, ledger._local(base.at), previous[s], history[s])
                _require(ledger._natural(bid.limit, 1) and _cents(quotes[s].lower_limit) <= bid.limit
                         < _cents(quotes[s].upper_limit), "买入限价异常")
                history[s] = base
        for s in held:
            base = sales.get((clock, s))
            if base:
                _require(history[s].at < base.at.replace(microsecond=0), "两侧基线倒序或同秒")
                path._check_quote(base, s, ledger._local(base.at), previous[s], history[s])
                history[s] = base
    for s, price in closes.items():
        _require(_cents(history[s].lower_limit) <= price <= _cents(history[s].upper_limit), "收盘越界")
    return frames, sales, closes


def _tranche(group, i, daily, spent, remaining, e_bps):
    # 研究情景不把未用早盘额重置为一份新本金。尾窗只切当时仍有的余额。
    if group == "E":
        return min(remaining, daily * e_bps // 10000)
    if i < 3:
        capacity = spent + remaining
        morning = capacity if group in "AB" else capacity * 2 // 3
        return min(max(0, morning - spent), morning if group in "AC" else morning // 3)
    return remaining // 2 if group == "D" and i == 3 else remaining


def _tickets(group, point, quotes, held, amount, fees, locked):
    tickets, skipped = [], []
    share = amount // max(1, len(point.bids))
    for bid in point.bids:
        s = bid.symbol
        q = quotes[s]
        price = _cents(q.price)
        reason = ""
        if locked:
            reason = "退潮锁定"
        elif s in held:
            reason = "隔夜批次当日不重买"
        elif group == "E" and s not in point.confirmed:
            reason = "E 本批未确认"
        elif q.suspended or not q.volume or price == _cents(q.upper_limit):
            reason = "检查时停牌、无量或涨停"
        elif not amount:
            reason = "无可用预算"
        if not reason:
            qty = share // max(price, bid.limit) // sim.LOT_SIZE * sim.LOT_SIZE
            ticket = sim.Ticket(s, price * qty, price, bid.limit, bid.baseline, q.at)
            while qty and sim._reserve(fees, ticket, qty) > share:
                qty -= sim.LOT_SIZE
            if qty:
                tickets.append(replace(ticket, target=price * qty))
                continue
            reason = ("按检查价不足一手" if sim._reserve(fees, ticket, sim.LOT_SIZE) <= share
                      else "含费不足一手")
        skipped.append((s, reason))
    return tuple(tickets), tuple(skipped)


class _GroupRun(path._Run):
    def __init__(self, calendar, first, group):
        super().__init__(calendar, first, group, "five")
        self.allocations = []

    def sale_bases(self, stamp, ready, submissions):
        # 逐组独立取已就绪订单，提交先后不能反向改变本分钟的计划顺序。
        bases = [(s, submissions.get((stamp.time(), s))) for s in ready]
        _require(all(q is not None for _, q in bases), "卖单提交基线缺失")
        return sorted(bases, key=lambda pair: pair[1].at)

    def allocate(self, day, i, point, quotes, held, spent, locked, prefix):
        _require(not self.buy.pending(), "前批买单未撤")
        group = self.book.group
        cash = _cents(self.account.cash)
        market = sum(_cents(quotes[s].price) * p.total_qty for s, p in self.account.positions.items())
        risk = (cash + market) * sim._CEILINGS[point.regime] // 100 - market
        remaining = 0 if locked else max(0, min(cash, risk, min(point.budget, day.budget) - spent))
        amount = _tranche(group, i, day.budget, spent, remaining, point.e_bps)
        tickets, skipped = _tickets(group, point, quotes, held, amount, self.fees, locked)
        self.allocations.append(Allocation(point.planned, point.source, point.regime, locked, spent, market,
                                           remaining, amount, skipped))
        name, window = ("am", day.am) if i < 3 else ("pm", day.pm)
        decision = sim.Decision(day.day, window.source, window.symbols, window.first_seen, window.received,
                                window.frozen, window.available, day.rule, point.regime, point.budget, point.planned)
        batch = f"{prefix}{_POINTS[i]:%H%M}/"
        pending, frozen = sim._submit_buys(decision, tickets, self.buy, self.fees, self.events, self.emit,
                                            amount, prefix=batch, selection=prefix + name)
        return decision, batch, pending, frozen

    def run_day(self, index, day, frames, sales, closes):
        group = self.book.group
        prefix = f"{group}/{day.day}/"

        def at(clock):
            return _at(day.day, clock)

        def select(name, window):
            self.emit(prefix + name, window.frozen,
                      ledger.Selection(name, window.source, window.symbols), window.available)

        self.open_day(at, prefix)
        select("am", day.am)
        held = sorted(self.lots, key=str)
        spent, locked = 0, False
        active = None
        for clock, quotes in frames.items():
            stamp = ready = at(clock)
            overnight = {s: quotes[s] for s in held}
            self.match_sales(stamp, overnight)
            self.observe(index, overnight)
            if clock == time(14, 45) and group in "CDE":
                select("pm", day.pm)
            if active:
                decision, batch, pending, frozen = active
                if stamp == _minute(decision.planned) + timedelta(minutes=1):
                    matching = tuple(quotes[t.symbol] for t in pending.values())
                    bought = sim._match_buys(decision, matching, self.buy, self.fees, pending, frozen, self.emit, batch)
                    self.record_buys(index, day.day, bought)
                    cost = sum(value for _, _, value in bought.values())
                    # 降额只约束新增，不能追溯拒绝此前已经确认的成交。
                    _require(cost <= self.allocations[-1].tranche
                             and cost <= max(0, min(day.budget, decision.budget) - spent), "成交超过累计额度")
                    spent += cost
                else:
                    sim._cancel_buys(self.buy, stamp, frozen, self.emit, batch)
                    active = None

            previous = overnight.copy()
            if clock in _POINTS:
                i = _POINTS.index(clock)
                p = day.points[i]
                locked = locked or p.stop_day or p.regime == "明确退潮"
                if i in _WINDOWS[group]:
                    _require(active is None, "买入批次重叠")
                    active = self.allocate(day, i, p, quotes, held, spent, locked, prefix)
                    ready = p.planned
                    for bid in p.bids:
                        previous[bid.symbol] = bid.baseline
                        ready = bid.baseline.at
            if clock not in (time(11, 30), time(14, 56)):
                self.submit_sales(stamp, overnight, previous, sales, ready,
                                  prefix=group + "/")
        if active:
            decision, batch, pending, frozen = active
            _require(not pending and _minute(decision.planned) == at(time(14, 55)), "末批未撮合")
            sim._cancel_buys(self.buy, at(time(14, 57)), frozen, self.emit, batch)
        _require(not self.sell.pending() and not self.buy.pending(), "未决委托")
        self.settle(at, prefix, tuple((s, closes[s]) for s in self.account.positions))


def simulate_five(calendar: TradingCalendar, days: tuple[Day, ...]) -> tuple[Group, ...]:
    """按 A–E 返回五个独立账户的完整路径。缺证或核账不符时整组拒绝。"""
    _require(type(days) is tuple and days and all(isinstance(d, Day) for d in days), "缺少连续五组情景")
    runs = [_GroupRun(calendar, days[0], group) for group in "ABCDE"]
    sources, last = set(), {}
    for index, day in enumerate(days):
        _check_inputs(day, sources)
        _require(day.rule == days[0].rule and calendar.is_trading_day(day.day)
                 and calendar.close_time(day.day).time() == time(15)
                 and (not index or calendar.next_session(days[index - 1].day) == day.day), "规则变化或交易日不连续")
        held = {s for run in runs for s in run.lots}
        frames, sales, last = _tape(day, held, last)
        for run in runs:
            run.run_day(index, day, frames, sales, last)
    return tuple(Group(path.Path(r.book, tuple(r.events), tuple(r.triggers)), tuple(r.allocations)) for r in runs)
