"""#971 尾盘三池与终筛，纯盘后重建。时点表示分钟右端，不能证明盘中实收。

调用方按同一交易日绑定完整的 T−1 沪深样本和题材、09:25 竞价、当日涨停价、
早盘退潮锁、QMT 分钟和日历。价格均为整数分。来源、版本、停牌及竞价有效性
由调用方核实，不可用的字段传 None。这里只接收 visible_at 与分钟标签一致的记录。
"""
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from fractions import Fraction
from math import isfinite
from typing import Iterable

from qsys.core.calendar import TradingCalendar
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ

FREEZE, FINAL = time(14, 30), time(14, 45)
# 09:30 独立竞价归档，09:31–11:30 与 13:01–14:45 连续分钟。
_CLOCKS = tuple(time(m // 60, m % 60) for m in (*range(570, 691), *range(781, 886)))
_BITS = {clock: 1 << i for i, clock in enumerate(_CLOCKS)}
_PREFIX = (_BITS[FREEZE] << 1) - 1


@dataclass(frozen=True)
class Stock:
    symbol: str
    themes: tuple[str, ...]
    previous_close: int | None
    auction: int | None
    upper: int | None
    full_day_halt: bool = False  # 只认受管全天停牌，仍计入全市场及题材分母。


@dataclass(frozen=True)
class Sample:
    session: date
    previous: date
    stocks: tuple[Stock, ...]
    stop_day: bool | None


@dataclass(frozen=True)
class Minute:
    symbol: str
    at: datetime
    high: int | None
    close: int | None
    volume: float | None
    amount: float | None


@dataclass(frozen=True)
class Sector:
    code: str
    members: int
    rise: Fraction
    strong: bool | None


@dataclass(frozen=True)
class Market:
    coverage: int
    rise: Fraction
    ranking: tuple[Sector, ...]


@dataclass(frozen=True)
class Row:
    symbol: str
    tags: tuple[bool, bool, bool]  # 涨停核心、主线趋势、潜在启动
    sector: str
    status: str
    main: str | None = None
    gap: time | None = None


@dataclass(frozen=True)
class Result:
    session: date
    state: str
    selected: tuple[str, ...] | None
    rows: tuple[Row, ...] = ()
    freeze: Market | None = None
    final: Market | None = None
    freeze_gaps: tuple[str, ...] = ()  # 可能入池但无法确认的标的，不混进已冻结名单
    mode: str = field(default="盘后重建", init=False)
    received_at: None = field(default=None, init=False)
    available_at: None = field(default=None, init=False)


def _clock(value: datetime, session: date) -> time:
    if type(value) is not datetime or value.utcoffset() is None:
        raise ValueError("需有时区的时标")
    local = value.astimezone(BJ_TZ)
    if local.date() != session:
        raise ValueError("跨日时标")
    return local.time()


def _positive(value) -> bool:
    return (type(value) is int or type(value) is float and isfinite(value)) and value > 0


def _price(value) -> bool:
    return type(value) is int and value > 0


@dataclass
class _Series:
    seen: int = 0
    valid: int = 0
    peak: int = 0
    noon: int = 0
    prior: int = 0
    freeze: int = 0
    final: int = 0

    def add(self, clock: time, bar: Minute, upper: int | None) -> None:
        bit = _BITS.get(clock)
        if not bit or self.seen & bit:
            raise ValueError("非交易分钟或重复分钟")
        self.seen |= bit
        if not (_price(bar.close) and _positive(bar.volume) and _positive(bar.amount)):
            return
        # 广度只要求当点价量额；三池和微观另要求分钟最高价有效。
        if clock == FREEZE:
            self.freeze = bar.close
        if clock == FINAL:
            self.final = bar.close
        if not _price(bar.high) or bar.high < bar.close:
            return
        # 末价越界留给终筛判缺证，其余微观分钟的异常最高价不得放行。
        if (clock > FREEZE and _price(upper) and bar.high > upper
                and not (clock == FINAL and bar.close > upper)):
            return
        self.valid |= bit
        if clock <= FREEZE:
            self.peak = max(self.peak, bar.high)
            if clock == time(11, 30):
                self.noon = bar.close
            if clock == time(14, 15):
                self.prior = bar.close


def _index(sample: Sample, calendar: TradingCalendar):
    if (type(sample.session) is not date or type(sample.previous) is not date
            or not calendar.is_trading_day(sample.session)
            or calendar.prev_session(sample.session) != sample.previous
            or not sample.stocks or type(sample.stocks) is not tuple
            or sample.stop_day is not None and type(sample.stop_day) is not bool):
        raise ValueError("交易日、样本或退潮锁异常")
    stocks, groups = {}, {}
    for stock in sample.stocks:
        if (type(stock.symbol) is not str or not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", stock.symbol)
                or stock.symbol in stocks or type(stock.themes) is not tuple):
            raise ValueError("沪深样本标识异常")
        if type(stock.full_day_halt) is not bool or (stock.full_day_halt and stock.auction is not None):
            raise ValueError("全天停牌标记与竞价冲突")
        stocks[stock.symbol] = stock
        for code in stock.themes:
            if type(code) is not str or not code or code.strip() != code:
                raise ValueError("题材代码异常")
            members = groups.setdefault(code, set())
            if stock.symbol in members:
                raise ValueError("重复题材成员")
            members.add(stock.symbol)
    return stocks, groups


def _market(stocks, groups, prices) -> Market:
    """以全集计算上下界。缺失不能从分母中剔除，也不能当成确定落后。"""
    known = {s for s, x in stocks.items() if _price(x.previous_close) and prices[s]}
    paired = {s for s in known if _price(stocks[s].auction)}
    higher = {s for s in paired if prices[s] > stocks[s].auction}
    green = {s for s in known if prices[s] > stocks[s].previous_close}
    n = len(stocks)
    low = Fraction(len(higher), n)
    high = low + Fraction(n - len(paired), n)
    ranking = []
    if len(paired) * 10 > n * 9:
        for code, members in groups.items():
            size, seen = len(members), len(members & paired)
            if size < 20 or seen * 10 <= size * 9:
                continue
            rise = Fraction(len(members & higher), size)
            rise_hi = rise + Fraction(size - seen, size)
            up = Fraction(len(members & green), size)
            up_hi = up + Fraction(len(members - known), size)
            strong = None
            if rise >= Fraction(3, 5) and rise - high >= Fraction(3, 20) and up >= Fraction(1, 2):
                strong = True
            elif rise_hi < Fraction(3, 5) or rise_hi - low < Fraction(3, 20) or up_hi < Fraction(1, 2):
                strong = False
            ranking.append(Sector(code, size, rise, strong))
    ranking.sort(key=lambda x: (-x.rise, x.code))
    return Market(len(paired), low, tuple(ranking))


def _freeze(stocks, series, market):
    strong = {x.code: i for i, x in enumerate(market.ranking) if x.strong}
    unknown = {x.code for x in market.ranking if x.strong is None}
    rows, gaps = [], []
    eligible = 0
    for symbol, stock in sorted(stocks.items()):
        if stock.full_day_halt:
            continue
        data = series[symbol]
        matches = strong.keys() & stock.themes
        uncertain = not unknown.isdisjoint(stock.themes)
        if (data.valid & _PREFIX != _PREFIX or not _price(stock.previous_close)
                or not _price(stock.auction) or not _price(stock.upper)
                or max(data.peak, stock.auction) > stock.upper):
            if matches or uncertain:
                gaps.append(symbol)
            continue
        eligible += 1
        if not matches and not uncertain:
            continue
        peak = max(data.peak, stock.auction)
        now, pc = data.freeze, stock.previous_close
        tags = (peak == stock.upper,
                peak < stock.upper and data.noon > pc and now * 100 >= pc * 103,
                now * 100 >= data.noon * 102 and now * 100 >= data.prior * 101)
        if any(tags) and matches:
            rows.append(Row(symbol, tags, min(matches, key=strong.__getitem__), "待终筛"))
        elif any(tags):
            gaps.append(symbol)
    return tuple(rows), tuple(gaps), eligible


def _evaluate(row: Row, stock: Stock, data: _Series, market: Market) -> Row:
    gap = next((t for t in _CLOCKS if t >= FREEZE and not data.valid & _BITS[t]), None)
    if gap:
        return replace(row, status="微观缺证", gap=gap)
    if data.final <= data.freeze:
        return replace(row, status="微观淘汰")
    if len(market.ranking) < 5:
        return replace(row, status="主线缺证")
    matches = [x for x in market.ranking[:5] if x.code in stock.themes]
    main = next((x.code for x in matches if x.strong), None)
    if main is None:
        status = "主线缺证" if any(x.strong is None for x in matches) else "主线淘汰"
    elif data.final > stock.upper:
        status = "终筛缺证"
    else:
        status = "入选" if data.final < stock.upper else "终筛淘汰"
    return replace(row, status=status, main=main)


def reconstruct(sample: Sample, minutes: Iterable[Minute], calendar: TradingCalendar,
                cutoff: datetime) -> Result:
    """仅消费截止点所需分钟。None 表示未到或缺证，空元组表示拦截或确证无入选。"""
    stocks, groups = _index(sample, calendar)
    day = sample.session
    clock = _clock(cutoff, day)
    if clock < FREEZE:
        return Result(day, "未到冻结", None)
    end = FINAL if clock >= FINAL and sample.stop_day is False else FREEZE
    series = {s: _Series() for s in stocks}
    for bar in minutes:
        t = _clock(bar.at, day)
        if t > end:
            continue
        if bar.symbol not in stocks:
            raise ValueError("非本日样本")
        if stocks[bar.symbol].full_day_halt:
            raise ValueError("全天停牌与分钟归档冲突")
        series[bar.symbol].add(t, bar, stocks[bar.symbol].upper)

    freeze = _market(stocks, groups, {s: data.freeze for s, data in series.items()})
    # 总览两个时点均要求至少五个可排名板块；冻结用合格全榜，终筛才截取前五。
    incomplete = any(series[s].seen & _PREFIX != _PREFIX for s in stocks if not stocks[s].full_day_halt)
    if len(freeze.ranking) < 5 or incomplete:
        return Result(day, "冻结缺证", None, freeze=freeze)
    rows, gaps, eligible = _freeze(stocks, series, freeze)
    base = Result(day, "待终筛", None, rows, freeze, freeze_gaps=gaps)
    if sample.stop_day is not False or freeze.rise < Fraction(1, 2):
        state = "门禁缺证" if sample.stop_day is None else "门禁拦截"
        return replace(base, state=state, selected=None if sample.stop_day is None else (),
                       rows=tuple(replace(r, status=state) for r in rows))
    if not eligible or not rows and gaps:
        return replace(base, state="冻结缺证")
    if end < FINAL:
        return base

    final = _market(stocks, groups, {s: data.final for s, data in series.items()})
    rows = tuple(_evaluate(r, stocks[r.symbol], series[r.symbol], final) for r in rows)
    result = replace(base, rows=rows, final=final)
    selected = tuple(r.symbol for r in rows if r.status == "入选")
    if len(final.ranking) < 5 or any(r.status in ("主线缺证", "终筛缺证") for r in rows):
        return replace(result, state="终筛未决")
    if gaps or any(r.status == "微观缺证" for r in rows):
        return replace(result, state="部分缺证", selected=selected or None)
    return replace(result, state="完成", selected=selected)
