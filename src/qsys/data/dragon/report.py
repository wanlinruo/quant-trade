"""龙虎榜盘后回顾。仅接受同一轮完整查询，未知周期不参与历史统计。"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
import json
from math import prod
import re
from statistics import mean, median
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from qsys.data.events.models import Fingerprint, Record, Symbol
from qsys.data.events.sources import digest
from qsys.data.events.watch import benchmark, fixed, keyed


class DragonSeat(Record):
    side: Literal["0", "1"]
    exalter: str = Field(min_length=1)
    buy: str | None
    sell: str | None


class DragonEntry(Record):
    symbol: Symbol
    name: str
    reason: str
    period: Literal["单日", "多日", "分类披露", "待核"]
    buy: str | None
    sell: str | None
    seats: list[DragonSeat] = Field(min_length=1)


class DragonWindow(Record):
    length: Literal[5, 10, 20]
    cutoff: date
    eligible: int
    valid: int
    starts: int
    symbols: int
    average: float | None
    middle: float | None
    index_mean: float | None
    wins: int | None


    @model_validator(mode="after")
    def consistent(self):
        if not (0 <= self.starts <= min(self.valid, 25 - self.length)
                and 0 <= self.symbols <= self.valid <= self.eligible
                and self.valid <= self.starts * self.symbols):
            raise ValueError("样本计数冲突")
        enough = self.valid >= 30 and self.starts >= 5
        if any((x is not None) != enough for x in (self.wins, self.average, self.middle, self.index_mean)):
            raise ValueError("统计资格异常")
        if self.wins is not None and not 0 <= self.wins <= self.valid:
            raise ValueError("跑赢次数异常")
        return self


class DragonName(Record):
    name: str = Field(min_length=1)
    orgs: list[str]


class DragonReport(Record):
    schema_version: Literal[1]
    created: AwareDatetime
    session: date
    start: date
    fingerprint: Fingerprint
    entries: list[DragonEntry] = Field(min_length=1)
    directory: list[DragonName] = Field(min_length=1)
    windows: list[DragonWindow]

    @model_validator(mode="after")
    def complete(self):
        if not self.start < self.session <= self.created.date() or (
            self.created.date() - self.session > timedelta(days=12)
        ) or [w.length for w in self.windows] != [5, 10, 20]:
            raise ValueError("快照日期或窗口异常")
        short, medium, long = self.windows
        for field in ("eligible", "valid", "starts", "symbols"):
            if not getattr(short, field) >= getattr(medium, field) >= getattr(long, field):
                raise ValueError("嵌套窗口样本冲突")
        if not self.start <= long.cutoff < medium.cutoff < short.cutoff < self.session or any(
            (self.session - w.cutoff).days < w.length + 1 for w in self.windows
        ):
            raise ValueError("窗口截止异常")
        return self


# 仅接受交易所对照样本中的单日形状，未识别事项保留展示。
DAILY = re.compile(
    r"(?:有价格涨跌幅限制的)?(?:当日|日)(?:收盘价格?|价格)?"
    r"(?:[涨跌]幅(?:偏离值)?|振幅值?|换手率)达到-?(?:7|15|20|30)%的前[五5]只(?:证券|股票)"
)


def period(reason):
    if re.search("严重异常|30个交易日|三十个交易日", reason):
        return "分类披露"
    if re.search("连续|累计|多个交易日|[0-9二三五十]+个?交易日内", reason):
        return "多日"
    if DAILY.fullmatch(reason) or reason in {"日涨幅偏离", "日跌幅偏离"}:
        return "单日"
    return "待核"


def yuan(value):
    if value is None:
        return None
    if type(value) not in (int, float):
        raise ValueError("金额类型异常")
    n = Decimal(str(value))
    if not n.is_finite() or n < 0:
        raise ValueError("金额异常")
    return format(n, "f")


def match(stamp, listings, rows):
    def key(row):
        if row["trade_date"] != stamp or not row["reason"].strip():
            raise ValueError("事项日期或原因异常")
        return row["ts_code"], row["reason"]

    groups = defaultdict(list)
    for r in rows:
        seat = DragonSeat(side=r["side"], exalter=r["exalter"], buy=yuan(r["buy"]), sell=yuan(r["sell"]))
        if (seat.buy if seat.side == "0" else seat.sell) is None:
            raise ValueError("方向金额缺失")
        groups[key(r)].append(seat)
    entries = []
    for r in listings:
        symbol, reason = key(r)
        seats = groups.pop((symbol, reason), None)
        if not seats:
            raise ValueError("缺少席位或存在歧义")
        entries.append(DragonEntry(symbol=symbol, name=r["name"], reason=reason, period=period(reason),
                                   buy=yuan(r["l_buy"]), sell=yuan(r["l_sell"]), seats=seats))
    if groups or not entries:
        raise ValueError("未匹配披露")
    return entries


def performance(days, events, prices, index, length):
    returns, controls, symbols, starts = [], [], set(), set()
    eligible = 0
    for i, day in enumerate(days[:-length-1]):
        span = days[i+1:i+length+2]
        for code in sorted(events[day]):
            eligible += 1
            if any(code not in prices[d] or d not in index for d in span):
                continue
            returns.append(prod(prices[d][code] for d in span[1:]) - 1)
            controls.append(prod(index[d] for d in span[1:]) - 1)
            symbols.add(code)
            starts.add(day)
    enough = len(returns) >= 30 and len(starts) >= 5
    return DragonWindow(
        length=length, cutoff=date.fromisoformat(days[-length-2]), eligible=eligible,
        valid=len(returns), starts=len(starts), symbols=len(symbols),
        average=mean(returns) if enough else None, middle=median(returns) if enough else None,
        index_mean=mean(controls) if enough else None,
        wins=sum(a > b for a, b in zip(returns, controls, strict=True)) if enough else None,
    )


def build(query, anchor, clock):
    start = anchor - timedelta(days=65)
    params = dict(start_date=start.strftime("%Y%m%d"), end_date=anchor.strftime("%Y%m%d"))
    hashes = []

    def batch(name, args, fields, cap):
        rows = query(name, args, fields, cap)
        if not rows:
            raise ValueError("空批次")
        hashes.append(dict(source=name, params=args, rows=digest(rows)))
        return rows

    cal = batch("trade_cal", dict(params, exchange="SSE"), "cal_date,is_open", 1000)
    expected = {(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(66)}
    if (len(cal) != 66 or {r["cal_date"] for r in cal} != expected
            or any(str(r["is_open"]) not in ("0", "1") for r in cal)):
        raise ValueError("日历缺失")
    days = sorted(r["cal_date"] for r in cal if str(r["is_open"]) == "1")[-26:]
    if len(days) != 26 or anchor - date.fromisoformat(days[-1]) > timedelta(days=12):
        raise ValueError("交易日不足")
    fields = "ts_code,trade_date,close,pre_close"
    rows = batch("index_daily", dict(params, ts_code="000300.SH", start_date=days[0]), fields, 8000)
    index = {r["trade_date"]: fixed(r["close"]) for r in rows if r["ts_code"] == "000300.SH"}
    if (set(index) != set(days) or len(rows) != len(days) or not all(index.values())
            or any(fixed(r["pre_close"]) != index[days[days.index(r["trade_date"])-1]]
                   for r in rows if r["trade_date"] != days[0])):
        raise ValueError("基准不连续")
    factors = {d: index[d] / index[p] for p, d in zip(days, days[1:])}
    events, prices = {}, {}
    for d in days:
        listings = batch("top_list", dict(trade_date=d), "trade_date,ts_code,name,l_buy,l_sell,reason", 10000)
        if any(r["trade_date"] != d or not r["reason"].strip() for r in listings):
            raise ValueError("披露错日")
        events[d] = {r["ts_code"] for r in listings if period(r["reason"]) == "单日"
                     and benchmark(r["ts_code"]) and not r["ts_code"].endswith(".BJ")
                     and not r["ts_code"].startswith("689")}
        if d == days[0]:
            continue
        bars = keyed(batch("daily", dict(trade_date=d), fields, 6000), d)
        if len(bars) < 5000:
            raise ValueError("行情覆盖不足")
        prices[d] = {code: fixed(r["close"]) / fixed(r["pre_close"]) for code, r in bars.items()
                     if fixed(r["close"]) and fixed(r["pre_close"])}
    seats = batch("top_inst", dict(trade_date=days[-1]), "trade_date,ts_code,exalter,side,buy,sell,reason", 10000)
    directory = batch("hm_list", {}, "name,orgs", 1000)
    return DragonReport(
        schema_version=1, created=clock(), session=date.fromisoformat(days[-1]),
        start=date.fromisoformat(days[0]), fingerprint=digest(hashes),
        entries=match(days[-1], listings, seats),
        directory=[DragonName(name=r["name"], orgs=json.loads(r["orgs"])) for r in directory],
        windows=[performance(days, events, prices, factors, n) for n in (5, 10, 20)],
    )
