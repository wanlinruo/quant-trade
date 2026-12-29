"""KPL 五组离线条件观察。没有交易接口，不把重建的信号升级为实时证据。"""

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from math import isfinite

from . import conditional as c
from .io_guard import compute_payload_sha256
from .rules import classify_sentiment

POINTS = (c.ENTRY_TIME, time(9, 35), time(9, 45))
CAPITALS = (100_000, 1_000_000)
VARIANTS = "ABCDE"


@dataclass(frozen=True)
class Target:
    symbol: c.Symbol
    previous_amount: float
    bid_amount: float


@dataclass(frozen=True)
class Leader:
    """09:35 由剔自身板块规则冻结。价格单位分，edge 为相对同伴优势百分点。"""
    target: Target
    edge: float
    auction: int
    at_935: int
    at_940: int
    at_945: int


@dataclass(frozen=True)
class Risk:
    hot: str
    fade: str

    @property
    def flag(self):
        return "Y" if "Y" in (self.hot, self.fade) else "N" if self.hot == self.fade == "N" else "?"


@dataclass(frozen=True)
class Signals:
    previous: date
    source_sha256: str
    ranked: tuple[Target, ...]
    risks: tuple[Risk, ...]
    leaders: tuple[Leader, ...]


def _breakout(leaders):
    for row in sorted(leaders, key=lambda x: (-x.edge, str(x.target.symbol))):
        if row.at_945 > row.at_935 > row.at_940 > row.auction:
            return row.target
    return None


def _valid(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def _inputs(history, sessions, signals):
    """sessions 来自独立交易日历，含首个交易日的前一交易日。"""
    days = sessions[1:]
    if (not days or list(sessions) != sorted(set(sessions)) or list(sessions) != history.calendar
            or set(days) != set(signals) or set(history.regimes) != set(sessions[:-1]) or history.entries):
        raise ValueError("交易日历、信号或情绪日期不完整，禁止混用旧入场名单")
    closes = {}
    daily = defaultdict(list)
    for row in history.daily.iter_rows(named=True):
        d, s = row["dt"], c.Symbol.parse(row["symbol"])
        if (d not in signals or (d, s) in closes or not _valid(row["close"])
                or not all(_valid(row[k]) for k in ("open", "high", "low"))
                or any(not isfinite(row[k]) or row[k] < 0 for k in ("volume", "amount"))):
            raise ValueError("日线缺失、重复或非法")
        closes[d, s] = row["close"]
        daily[d].append(s)
    if not set(history.actions) <= set(days) or not set(history.suspended) <= closes.keys():
        raise ValueError("分红或停牌日期异常")
    symbols = set()
    fingerprints = {}
    for prev, d in zip(sessions[:-1], days, strict=True):
        sig = signals[d]
        rule = history.regimes[prev]
        counts = (rule.n_zt, rule.n_zb, rule.n_dt)
        if (sig.previous != prev or len(sig.source_sha256) != 64
                or any(ch not in "0123456789abcdef" for ch in sig.source_sha256)
                or not all(type(n) is int and n >= 0 for n in counts)
                or rule != classify_sentiment(*counts)):
            raise ValueError("盘前输入与情绪不一致")
        if (len(sig.risks) != (3 if rule.regime == "strong" else 0)
                or any(x not in ("Y", "N", "?") for r in sig.risks for x in (r.hot, r.fade))
                or (sig.leaders and rule.regime != "frozen") or (sig.ranked and rule.regime == "frozen")):
            raise ValueError("警戒截面或候选池与市况不符")
        for row in sig.leaders:
            if (not _valid(row.edge) or row.edge < 1 or
                    not all(type(x) is int and x > 0 for x in (
                        row.auction, row.at_935, row.at_940, row.at_945))):
                raise ValueError("冰点路径资料不完整")
        targets = (*sig.ranked, *(r.target for r in sig.leaders))
        if len({x.symbol for x in targets}) != len(targets) or any(
            not _valid(x.previous_amount) or not _valid(x.bid_amount) for x in targets
        ):
            raise ValueError("重复候选或流动性依据不足")
        # 只要求自首次入选起的完整分区，不把将来入选的股票取回过去。
        symbols.update(x.symbol for x in sig.ranked)
        # 完整路径已在上方校验，未形成突破的领涨股不要求提供后续成交分区。
        probe = _breakout(sig.leaders)
        if probe:
            symbols.add(probe.symbol)
        if not symbols <= set(daily[d]):
            raise ValueError(f"{d} 缺少候选或历史标的日线")
        facts = []
        for s in sorted(symbols, key=str):
            limits = history.limits.get(d, {}).get(s)
            if not limits or not all(map(c.is_valid_limit_price, limits)) or limits[0] <= limits[1]:
                raise ValueError(f"{d} {s} 限价无效")
            points = []
            for t in c.DECISIONS:
                for moment in (datetime.combine(d, t), datetime.combine(d, t) + c.DELAY):
                    bar = history.quote(moment, s)
                    points.append((str(moment), bar.close, bar.lots))
            facts.append((str(s), limits, (d, s) in history.suspended, closes[d, s], points))
        actions = history.actions.get(d, [])
        if len({a.symbol for a in actions}) != len(actions) or any(
            a.ex_date != d or (d, a.symbol) not in closes or a.stock_per_share
            or not isfinite(a.cash_per_share) for a in actions
        ):
            raise ValueError("仅支持当日唯一、明确的现金分红")
        fingerprints[d] = compute_payload_sha256({
            "date": str(d), "previous": str(prev), "source": sig.source_sha256,
            "counts": counts, "facts": facts, "actions": [(str(a.symbol), a.cash_per_share) for a in actions],
            "risks": [asdict(x) for x in sig.risks], "ranked": [asdict(x) for x in sig.ranked],
            "leaders": [asdict(x) for x in sig.leaders],
        })
    return sorted(symbols, key=str), closes, fingerprints


class _Trial(c._Replay):
    def __init__(self, history, signals, variant, release=None):
        super().__init__(history)
        self.signals = signals
        self.variant = variant
        self.release = release
        self.windows = {}
        self.states = {}
        self.closing = {}
        self.plans = {}

    def on_session_end(self, ctx):
        self.closing[ctx.now.date()] = {
            str(s): (str(day), self.peaks[s]) for s, day in self.bought.items()
        }

    def buy(self, ctx, day, held):
        rule = self.history.regimes[self.signals[day].previous]
        self.mode = rule.regime
        self.remaining_cash = ctx.portfolio.cash
        equity = ctx.portfolio.total_value
        self.stop = None
        self.schedule = defaultdict(list)
        self.probe_budget = 0.
        self.plans[day] = []
        if self.mode == "frozen":
            if not held and self.variant in "DE":
                self.probe_budget = min(equity * .1, self.remaining_cash)
            return
        free = max(0, rule.max_slots - len(held))
        self.slots = free
        picks = [x for x in self.signals[day].ranked if x.symbol not in held][:free]
        budget = min(self.remaining_cash, max(0., equity * rule.max_exposure - (equity - self.remaining_cash)))
        for i, target in enumerate(picks):
            slot = min(budget, equity * rule.per_slot_budget)
            at = POINTS[i] if self.mode == "strong" and self.variant != "A" else c.ENTRY_TIME
            self.schedule[at].append((target, slot))
            self.plans[day].append((str(at), str(target.symbol), slot))
            budget -= slot

    def _submit(self, ctx, target, budget):
        s = target.symbol
        day = ctx.now.date()
        if s in self.bought or (day, s) in self.history.suspended:
            self.record(c.Decision(ctx.now, s, c.Side.BUY, 0, "持有或停牌"))
            return
        price = self.history.quote(ctx.now, s).close
        up, down = self.history.limits[day][s]
        qty = c.compute_entry_qty(
            budget=budget, avail_cash=min(ctx.portfolio.cash, self.remaining_cash) * .995,
            buy_price=price, prev_amount=target.previous_amount, bid_amt=target.bid_amount,
            limit_up=up, limit_down=down,
        )
        self.record(c.Decision(ctx.now, s, c.Side.BUY, qty, self.mode if qty else "价格或资金约束"))
        self.remaining_cash -= price * qty

    def on_checkpoint(self, ctx, at):
        # 父类在 09:32 只调用上面的冻结方法，其他决策点先处理 E3，下一分钟统一撮合。
        super().on_checkpoint(ctx, at)
        if at not in POINTS:
            return
        day = ctx.now.date()
        sig = self.signals[day]
        if self.mode == "frozen" and at == POINTS[-1] and self.variant in "DE":
            target = _breakout(sig.leaders)
            if target and self.probe_budget:
                self.schedule[at].append((target, self.probe_budget))
                self.plans[day].append((str(at), str(target.symbol), self.probe_budget))
        targets = self.schedule[at]
        if self.mode == "strong" and self.variant in "CE":
            risk = sig.risks[POINTS.index(at)]
            if self.stop is None and risk.flag != "N":
                self.stop = risk.flag
            if self.stop and targets:
                portfolio = ctx.portfolio
                self.states[ctx.now] = (
                    portfolio.cash, portfolio.total_value, self.remaining_cash,
                    {s: (portfolio.position(s), self.bought[s], self.peaks[s]) for s in self.bought},
                    {k: tuple(v) for k, v in self.schedule.items()}, len(self.decisions),
                )
            blocked = bool(self.stop) and self.release not in ((day, at), (day, None))
            self.windows[ctx.now] = dict(flag=risk.flag, stop=self.stop, scheduled=len(targets),
                                         free=max(0, self.slots - POINTS.index(at)),
                                         remaining=sum(len(v) for k, v in self.schedule.items() if k >= at),
                                         vacant=max(0, 3 - len(self.bought)),
                                         hot=risk.hot, fade=risk.fade, blocked=blocked)
            if blocked:
                return
        for target, budget in targets:
            self._submit(ctx, target, budget)


def _run(history, signals, symbols, closes, capital, variant, release=None):
    strategy = _Trial(history, signals, variant, release)
    fees, slip, _ = c.cost_model(False)
    engine = c.BacktestEngine(
        strategy, feed=history, calendar=c.AShareCalendar(history.calendar), universe=symbols,
        initial_cash=capital, pipeline=c.ashare_pipeline(), fees=fees, slippage=slip,
        price_limits=lambda start, end: history.limits, checkpoint_minute_lots=history.prices,
        corporate_actions=history.actions, boards={s: c.board_of(s.code) for s in symbols},
        params={"experiment": "parallel-v1", "variant": variant, "release": str(release)},
    )
    result = engine.run(history.calendar[1], history.calendar[-1])
    if strategy.settled != len(strategy.ledger):
        raise ValueError("未结算意图")
    c._reconcile(history, result, strategy.ledger, closes, capital, independent_minutes=True)
    return strategy, result


def _counterfactual(main, other, moment):
    trial, result = main
    branch, alt = other
    state = trial.states[moment]
    n = state[-1]
    if (branch.states.get(moment) != state or trial.decisions[:n] != branch.decisions[:n]
            or [x for x in result.fills if x.filled_at <= moment] !=
               [x for x in alt.fills if x.filled_at <= moment]
            or [x for x in result.rejects if x.at <= moment] !=
               [x for x in alt.rejects if x.at <= moment]):
        raise ValueError("警戒分支的前缀不一致")


def _diagnose(run, main, capital, variant):
    trial, _ = main
    result = defaultdict(list)
    for moment, info in trial.windows.items():
        row = dict(at=str(moment), **info, requested=0, possible=0)
        day = moment.date()
        if info["blocked"] and info["scheduled"]:
            single = run((day, moment.time()))
            _counterfactual(main, single, moment)
            cutoff = moment + c.DELAY
            row["requested"] = sum(o.qty for o in single[1].orders
                                   if o.created_at == cutoff and o.side == c.Side.BUY)
            row["possible"] = sum(f.qty for f in single[1].fills
                                  if f.filled_at == cutoff and f.side == c.Side.BUY)
            probe = _ledger(single, defaultdict(list), capital, variant)[day]
            row["attempt"] = {key: [r for r in probe[key] if r[0] == str(at) and r[2] == "buy"]
                              for key, at in (("decisions", moment), ("fills", cutoff), ("rejects", cutoff))}
            # 只在首次有差异的时点记录一次全天解除路径，不累计单点模拟收益。
            if not any("continuous" in x for x in result[day]):
                continuous = run((day, None))
                _counterfactual(main, continuous, moment)
                row["released"] = _ledger(continuous, defaultdict(list), capital, variant)[day]
                row["continuous"] = [
                    (str(f.filled_at), str(f.symbol), f.qty, f.price, f.fee)
                    for f in continuous[1].fills
                    if f.filled_at.date() == day and f.filled_at >= cutoff and f.side == c.Side.BUY
                ]
        result[day].append(row)
    return result


def _ledger(main, windows, capital, variant):
    trial, result = main
    days = {}
    peak = last = capital
    for day, cash, market, equity in result.equity.iter_rows():
        peak = max(peak, equity)
        days[day] = dict(
            capital=capital, variant=variant, cash=cash, market=market, equity=equity,
            daily=equity / last - 1, drawdown=1 - equity / peak,
            plan=trial.plans[day], e3=trial.closing[day],
            positions=[], decisions=[], fills=[], rejects=[], windows=windows[day],
        )
        last = equity
    for day, *row in result.positions.iter_rows():
        days[day]["positions"].append(row)
    for d in trial.decisions:
        days[d.at.date()]["decisions"].append((str(d.at), str(d.symbol), d.side.value, d.qty, d.reason))
    for f in result.fills:
        days[f.filled_at.date()]["fills"].append(
            (str(f.filled_at), str(f.symbol), f.side.value, f.qty, f.price, f.fee, f.order_id)
        )
    for r in result.rejects:
        days[r.at.date()]["rejects"].append((str(r.at), str(r.symbol), r.side.value, r.qty, r.reason, r.order_id))
    return days


def observe(history: c.History, sessions: tuple[date, ...], signals: dict[date, Signals]):
    """从共同起点重算。调用方须另从受管日历提供 sessions，不能从可用快照推断。"""
    symbols, closes, hashes = _inputs(history, sessions, signals)
    days = {d: dict(day=str(d), source=hashes[d], books=[],
                    regime=history.regimes[signals[d].previous].regime) for d in sessions[1:]}
    for capital in CAPITALS:
        for variant in VARIANTS:
            def run(release, amount=capital, group=variant):
                return _run(history, signals, symbols, closes, amount, group, release)

            main = run(None)
            ledger = _ledger(main, _diagnose(run, main, capital, variant), capital, variant)
            for d, row in ledger.items():
                days[d]["books"].append(row)
    return list(days.values())


def summary(days):
    """只导出展示所需的聚合字段，无账户标识、持仓明细或证券代码。"""
    series = []
    for day in days:
        books = []
        for r in day["books"]:
            w = r["windows"]
            buys = [f for f in r["fills"] if f[2] == c.Side.BUY.value]
            books.append(dict(
                capital=r["capital"], variant=r["variant"], equity=r["equity"], daily=r["daily"],
                drawdown=r["drawdown"], market=r["market"], fees=c.to_cents(sum(f[5] for f in r["fills"])),
                buys=len(buys), rejects=len(r["rejects"]),
                warning=int(any(x["stop"] == "Y" for x in w)),
                unknown=int(any(x["stop"] == "?" for x in w)),
                possible=int(any(x["stop"] == "Y" and x["possible"] for x in w)),
                repair=int(day["regime"] == "frozen" and bool(buys)),
            ))
        series.append(dict(day=day["day"], regime=day["regime"], books=books))
    return dict(schema="kpl-observation-v1", days=series)
