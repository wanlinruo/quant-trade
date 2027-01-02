"""#971 同一买入批次的 X0–X4 退出配对。只读隔离研究，不参与五组封日。

一笔入场只算一个样本。五个副本不再投资，也不与其它批次竞争流动性。
外部提供冻结情景及风险判断，本模块不推断强弱、事件或生产实收。金额用分，
MarketQuote 沿用元和股。每分 :00 为同步样点，:05 决策，:06 计划，再逐笔提交。
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from qsys.backtest.runner import cost_model
from qsys.core.calendar import TradingCalendar
from qsys.core.portfolio import Portfolio
from qsys.core.trading import Fill, Order, OrderType, Side
from qsys.live.messages import MarketQuote
from qsys.markets.ashare import LOT_SIZE, ashare_pipeline, board_of
from qsys.paper.broker import PaperBroker

from . import entry_five as five
from . import entry_ledger as ledger
from . import entry_path as path
from .entry_batch import _normalize
from .entry_simulation import _CEILINGS, _cents, _require
from .io_guard import BJ_TZ

_RED = time(9, 46)
_REQUIRED = {_RED, time(10, 15), time(14, 55)}
_MEDIUM = ("冰点局部修复", "过热分歧")
_RULES = ("X0", "X1", "X2", "X3", "X4")


@dataclass(frozen=True)
class Risk:
    book: ledger.Book
    buy: path.Slip  # 不同实验可能复用成交编号，须同时核对原始入场事实
    source: str
    at: datetime
    received: datetime
    available: datetime
    regime: str | None
    sector: bool | None
    core: bool | None
    red: bool | None
    major: bool | None
    hard: bool | None
    protection: int | None  # 保护价，0 表示未启动，None 表示本次缺证


@dataclass(frozen=True)
class Session:
    day: date
    minutes: tuple[MarketQuote, ...]
    bases: tuple[MarketQuote, ...]  # 每分钟至多一份，五条路径共用同步提交报价
    risks: tuple[Risk, ...]
    close: int


@dataclass(frozen=True)
class Event:
    at: datetime
    kind: str
    reason: str
    qty: int
    held: int
    target: int  # 仍需退出的总量，含已挂部分
    frozen: int
    cash: int
    cost: int
    order: str | None
    risk: Risk | None
    protection: int


@dataclass(frozen=True)
class Sale:
    order: str
    at: datetime
    qty: int
    price: int
    fee: int
    realized: int
    peak: int
    capture: float | None


@dataclass(frozen=True)
class Sample:
    at: datetime
    price: int
    close: bool
    traded: bool


@dataclass(frozen=True)
class Follow:
    sale: Sale
    closes: tuple[float | None, ...]  # 实际卖出日及卖后 1、3、5 日，相对卖价
    sample_high: float | None
    sample_low: float | None


@dataclass(frozen=True)
class View:
    rule: str
    events: tuple[Event, ...]
    sellable: int
    equity: int | None  # 本批已回笼净额与剩余市值
    sales: tuple[Follow, ...]


def _signed(value):
    # 极小的零股成交可能暂时不足以覆盖最低手续费。
    return -_cents(-value) if value < 0 else _cents(value)


def _follow(sale, samples):
    # 只使用截止时已收的样点。日历在仿真入口已验证连续，成交当日收盘计为 0。
    after = [s for s in samples if s.at > sale.at]
    closes = [s for s in after if s.close][:6]
    changes = [s.price / sale.price - 1 for s in after if (s.traded or s.close)
               and (len(closes) < 6 or s.at <= closes[-1].at)]
    nodes = tuple(closes[i].price / sale.price - 1 if i < len(closes) else None for i in (0, 1, 3, 5))
    return Follow(sale, nodes, max(changes, default=None), min(changes, default=None))


@dataclass(frozen=True)
class Route:
    rule: str
    events: tuple[Event, ...]
    sales: tuple[Sale, ...]


@dataclass(frozen=True)
class Comparison:
    book: ledger.Book
    buy: path.Slip
    samples: tuple[Sample, ...]
    routes: tuple[Route, ...]

    def review(self, cutoff: datetime) -> tuple[View, ...] | None:
        end = ledger._local(cutoff)
        _require(not end.microsecond, "截止须精确到秒")
        if end <= self.buy.available or not any(s.close and s.at.date() == end.date() for s in self.samples):
            return None
        samples = tuple(s for s in self.samples if s.at < end)
        result = []
        for route in self.routes:
            events = tuple(e for e in route.events if e.at < end)
            last = events[-1]
            unlocked = any(e.kind == "开盘" for e in events)
            equity = last.cash + last.held * samples[-1].price if samples else None
            sales = tuple(_follow(s, samples) for s in route.sales if s.at < end)
            result.append(View(route.rule, events, last.held - last.frozen if unlocked else 0, equity, sales))
        return tuple(result)


def _risk_points(session, book, buy, sources, protection):
    points = {}
    for r in session.risks:
        _require(isinstance(r, Risk) and _normalize(r.book, ledger.Book) == book
                 and _normalize(r.buy, path.Slip) == buy, "风险批次错配")
        _require(ledger._text(r.source) and r.source not in sources, "风险来源缺失、重复")
        at = ledger._local(r.at)
        _require(at.date() == session.day and at.time() in path._CLOCKS and at.time() not in points
                 and at <= ledger._local(r.received) <= ledger._local(r.available) < at + timedelta(seconds=5),
                 "风险时标缺证或迟到")
        _require((r.regime is None or r.regime in _CEILINGS)
                 and all(v is None or type(v) is bool for v in (r.sector, r.core, r.red, r.major, r.hard))
                 and (r.red is not True or at.time() == _RED), "风险证据异常")
        points[at.time()] = r
        sources.add(r.source)
    _require(_REQUIRED <= points.keys(), "缺少必要复核")
    for clock in sorted(points):
        level = points[clock].protection
        if level is not None:
            _require(ledger._natural(level, protection), "已启动保护不得放宽或撤销")
            protection = level
    return points, protection


def _frames(session, symbol, previous):
    _require(len(session.minutes) == len(path._CLOCKS), "分钟缺证")
    bases = {}
    for base in session.bases:
        _require(isinstance(base, MarketQuote), "缺少同步基线")
        at = ledger._local(base.at)
        clock = at.time().replace(second=0, microsecond=0)
        _require(at.date() == session.day and clock in path._CLOCKS and clock not in bases
                 and clock not in (time(11, 30), time(14, 56)) and at.second > 6, "卖单基线同秒、重复或越界")
        bases[clock] = base
    prior = None
    for clock, q in zip(path._CLOCKS, session.minutes, strict=True):
        path._check_quote(q, symbol, datetime.combine(session.day, clock, BJ_TZ), previous, prior)
        base = bases.get(clock)
        if base is not None:
            path._check_quote(base, symbol, ledger._local(base.at), previous, q)
        prior = base or q
        yield q, base
    _require(ledger._natural(session.close, 1) and _cents(prior.lower_limit) <= session.close
             <= _cents(prior.upper_limit), "收盘价异常")


class _Copy:
    def __init__(self, rule, buy):
        self.rule, self.buy = rule, buy
        self.qty, self.cost = buy.qty, -buy.net_cash
        self.cash = self.target = self.peak = self.protection = 0
        self.reduced = False
        self.exempt = False
        self.reason = ""
        self.events, self.sales = [], []
        self.pending = None
        self.volume = 0
        self.lot = path._Lot(buy.trade, 0, buy.occurred.date(), buy.qty, self.cost, self.cost, buy.qty)
        self.account = Portfolio(self.cost / 100)
        self.account.apply_fill(Fill(buy.order, buy.symbol, Side.BUY, buy.qty, buy.price/100,
                                     buy.fee/100, buy.occurred))
        self.fees, self.slip, _ = cost_model(False, decimal_slippage=True)
        self.broker = PaperBroker(self.account, ashare_pipeline(), self.fees, self.slip, volume_cap=.05)
        self.check(False)
        self.emit(buy.available, "买入", "当日锁定", buy.qty, buy.order)

    def emit(self, at, kind, reason, qty, order=None, risk=None):
        frozen = self.broker.remaining(self.pending.order_id) if self.pending else 0
        _require(0 <= frozen <= self.target <= self.qty and (not self.events or self.events[-1].at <= at),
                 "时标或冻结冲突")
        self.events.append(Event(at, kind, reason, qty, self.qty, self.target, frozen, self.cash,
                                 self.cost, order, risk, self.protection))

    def check(self, unlocked=True):
        pos = self.account.position(self.buy.symbol)
        _require(pos.total_qty == self.qty and pos.available_qty == (self.qty if unlocked else 0)
                 and _cents(pos.cost_basis) == self.cost
                 and _signed(self.account.cash) == self.cash,
                 "持仓、可卖或成本对账不符")

    def open(self, day):
        self.account.unfreeze()
        self.broker.begin_session()
        self.check()
        self.emit(datetime.combine(day, time(9), BJ_TZ), "开盘", "承接余量", self.qty)

    def decide(self, q, age, risk):
        if not self.qty:
            return
        if risk and self.rule in ("X2", "X3", "X4"):
            if risk.protection is not None:
                self.protection = risk.protection
            if risk.regime is not None and risk.regime not in _MEDIUM:
                self.reduced = False
        reason, amount = self.action(q, age, risk)
        if risk:
            self.exempt = reason == "冰点豁免至下次复核"
        at = q.at + timedelta(seconds=5)
        if amount > self.target:
            self.target, self.reason = amount, reason
            self.emit(at, "触发", reason, amount, risk=risk)
        elif risk:
            self.emit(at, "复核", reason, self.target, risk=risk)

    def action(self, q, age, r):
        price = _cents(q.price)
        valid = not q.suspended and q.volume > 0
        priority = []
        if age >= 5 and q.at.time() >= time(14, 55):
            priority.append("第五日到期")
        if r and r.major:
            priority.append("重大风险")
        if r and r.hard:
            priority.append("个股硬止损")
        if priority:
            return "、".join(priority), self.qty
        # match 已撤销上一分钟的余单，尚未完成的减仓目标仍可升级为全退。
        if (self.rule != "X0" and r and r.red and self.pending is None and self.target < self.qty and valid
                and q.price < q.upper_limit and price * self.buy.qty * 100 <= -self.buy.net_cash * 98):
            return "红灯止损", self.qty
        if self.rule in ("X0", "X1"):
            if self.target:
                return self.reason, self.target
            signal = self.lot.observe(q, age)
            if signal:
                return signal.reason, self.qty
        else:
            if r and r.regime == "明确退潮":
                return "明确退潮", self.qty
            if valid and price <= self.protection:
                return "动态保护", self.qty
            if self.target == self.qty:
                return self.reason, self.target
            if r and self.exempt and r.regime is None:
                return "冰点豁免到期缺证", self.qty
            if r and r.regime == "冰点延续":
                if (self.rule in ("X3", "X4") and r.sector and r.core and r.major is False
                        and r.hard is False and r.protection is not None and r.red is not None):
                    return "冰点豁免至下次复核", 0
                return "冰点高风险", self.qty
            if (r and self.rule in ("X3", "X4") and r.regime in _MEDIUM
                    and r.sector is False and r.core is False):
                if self.rule == "X3":
                    return "中风险双弱退出", self.qty
                if self.reduced or self.target:
                    return "本阶段已减仓", 0
                amount = self.qty // (2 * LOT_SIZE) * LOT_SIZE
                if not amount:
                    return "不足两手", 0
                self.reduced = True
                return "中风险整手减半", amount
        if r and None in (r.regime, r.sector, r.core, r.red, r.major, r.hard, r.protection):
            return "复核缺证", 0
        return "持有观察", 0

    def quote(self, q):
        self.broker.on_quote(q, limits=(q.upper_limit, q.lower_limit), board=board_of(self.buy.symbol.code))

    def submit(self, q, base):
        if not self.target or q.at.time() in (time(11, 30), time(14, 56)):
            return
        at = q.at + timedelta(seconds=6)
        key = f"{self.buy.trade}/{self.rule}/{at.isoformat()}"
        self.emit(at, "计划", self.reason, self.target, key)
        for tick in (q, base):
            _require(tick is not None, "缺少卖出提交基线")
            if tick.suspended or not tick.volume or tick.price <= tick.lower_limit:
                self.emit(max(at, tick.at), "受阻", "停牌、无量或跌停", self.target, key)
                return
        self.quote(base)
        limit = (_cents(base.lower_limit) + 1) / 100
        order = Order(key, self.buy.symbol, Side.SELL, self.target, OrderType.LIMIT, limit, base.at)
        self.broker.submit(order)
        _require(not self.broker.poll_rejects() and self.broker.pending() == (order,)
                 and self.broker.remaining(key) == self.target, "提交拒绝或冻结不符")
        self.pending = order
        self.volume = base.volume
        self.emit(base.at, "委托", self.reason, order.qty, key)

    def match(self, q):
        if self.qty and not q.suspended and q.volume:
            self.peak = max(self.peak, _cents(q.price))
        order = self.pending
        if not order:
            return
        _require(q.at == order.created_at.replace(second=0, microsecond=0) + timedelta(minutes=1),
                 "不能跨分钟撮合")
        self.quote(q)
        fills = self.broker.poll_fills()
        _require(not self.broker.poll_rejects() and len(fills) <= 1, "卖单拒绝或重复成交")
        key = order.order_id
        for fill in fills:
            _require(fill.side == Side.SELL and fill.order_id == key and fill.filled_at == q.at
                     and fill.symbol == self.buy.symbol and ledger._natural(fill.qty, 1)
                     and fill.qty <= self.target == order.qty and 20 * fill.qty <= q.volume - self.volume
                     and not q.suspended and q.price > q.lower_limit
                     and fill.price == self.slip.adjust(Side.SELL, q.price) and fill.price >= order.limit_price,
                     "成交错配")
            qty, price, fee = fill.qty, _cents(fill.price), _cents(fill.fee)
            _require(fee == _cents(self.fees.fee_for(Side.SELL, price * qty / 100, symbol=str(fill.symbol))),
                     "成交费用不符")
            net = price * qty - fee
            rest = path._residual(self.cost, self.qty, self.qty - qty)
            # 兑现率按原始含费单位成本计算，不把分摊尾差当作价格变动。
            gain = self.peak * self.buy.qty + self.buy.net_cash
            capture = (net * self.buy.qty + self.buy.net_cash * qty) / (gain * qty) if gain > 0 else None
            self.sales.append(Sale(key, q.at, qty, price, fee, net - self.cost + rest, self.peak, capture))
            self.cost = rest
            self.cash += net
            self.qty -= qty
            self.target -= qty
            self.emit(q.at, "成交", self.reason, qty, key)
        _require(self.broker.remaining(key) == self.target, "成交余量不符")
        if self.target:
            # 撤销的仅是本次挂单，下一次重新取提交基线。
            self.broker.cancel_all(q.at, "下一分钟撤余")
            replies = self.broker.poll_rejects()
            _require(len(replies) == 1 and replies[0].order_id == key and replies[0].at == q.at
                     and replies[0].qty == self.target, "撤余回执不符")
            self.emit(q.at, "撤余", self.reason, self.target, key)
        self.pending = None
        _require(not self.broker.pending(), "未释放委托")
        self.check()

    def close(self, mark):
        # 兑现率覆盖 T+1 起仍持有时的已见收盘样点，X0 的分钟触发峰值独立保存。
        if self.qty:
            self.peak = max(self.peak, mark.price)
        self.check()
        _require(not self.pending and not self.broker.pending()
                 and self.cash == sum(s.qty * s.price - s.fee for s in self.sales)
                 and self.qty + sum(s.qty for s in self.sales) == self.buy.qty
                 and self.cash + self.buy.net_cash + self.cost == sum(s.realized for s in self.sales)
                 and _signed(self.account.total_value({self.buy.symbol: mark.price / 100}))
                 == self.cash + self.qty * mark.price, "收盘账务冲突")
        self.emit(mark.at, "收盘", self.reason if self.target else "已核账", self.target)


def _entry(calendar, entries, group, trade):
    groups = five.simulate_five(calendar, entries)
    _require(group in tuple("ABCDE"), "入场组别无效")
    source = groups["ABCDE".index(group)].result
    day = entries[-1].day
    state = source.review(calendar, datetime.combine(day, time(20, 11), BJ_TZ))
    buys = [s for s in state.slips if s.trade == trade and s.side == Side.BUY and s.occurred.date() == day]
    _require(len(buys) == 1 and state.statement.settled_at and trade in state.costs, "缺本组当日已结算买入")
    buy = buys[0]
    _require(state.statement.lots[trade] == ledger.Lot(buy.symbol, day, buy.qty, 0)
             and state.costs[trade] == -buy.net_cash, "买入批次不符")
    return source.book, buy, ledger._map(entries[-1].closes)[buy.symbol]


def compare_exits(calendar: TradingCalendar, entries: tuple[five.Day, ...], group: str, trade: str,
                  sessions: tuple[Session, ...]) -> Comparison:
    """从入场情景最后一个交易日复制指定成交。仅通过 review 截至可见秒回查。"""
    book, buy, previous = _entry(calendar, entries, group, trade)
    _require(type(sessions) is tuple and all(isinstance(d, Session) for d in sessions), "退出情景无效")
    prior = entries[-1].day
    samples = [Sample(datetime.combine(prior, time(15, 1), BJ_TZ), previous, True, False)]
    copies = [_Copy(rule, buy) for rule in _RULES]
    protection = 0
    sources = {item.source for d in entries for item in (d.am, d.pm, *d.points)}
    for age, session in enumerate(sessions, start=2):
        day = session.day
        _require(type(day) is date and calendar.next_session(prior) == day
                 and calendar.close_time(day).time() == time(15)
                 and all(type(x) is tuple for x in (session.minutes, session.bases, session.risks)), "交易日或输入不连续")
        risks, protection = _risk_points(session, book, buy, sources, protection)
        for run in copies:
            run.open(day)
        for q, base in _frames(session, buy.symbol, previous):
            samples.append(Sample(q.at, _cents(q.price), False, not q.suspended and q.volume > 0))
            for run in copies:
                run.match(q)
                run.decide(q, age, risks.get(q.at.time()))
                run.submit(q, base)
        mark = Sample(datetime.combine(day, time(15, 1), BJ_TZ), session.close, True, False)
        samples.append(mark)
        for run in copies:
            run.close(mark)
        prior, previous = day, session.close
    routes = tuple(Route(run.rule, tuple(run.events), tuple(run.sales)) for run in copies)
    return Comparison(book, buy, tuple(samples), routes)
