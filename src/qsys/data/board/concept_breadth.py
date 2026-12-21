"""#881 盘后概念广度的离线研究。只计算给定样本，不提供正式榜单或发布资格。"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, time
from fractions import Fraction
from typing import Literal
from zoneinfo import ZoneInfo

import polars as pl

from qsys.data.board.concepts import EXCLUDED_CONCEPTS, ConceptSnapshot


@dataclass(frozen=True)
class BreadthInputs:
    snapshot: ConceptSnapshot
    daily: pl.DataFrame
    flags: pl.DataFrame
    limits: pl.DataFrame


@dataclass(frozen=True)
class Metric:
    value: int | Fraction | None
    rank: int | None = None
    missing: str | None = None


@dataclass(frozen=True)
class ConceptBreadth:
    code: str
    members: int
    excluded: int
    missing: int
    valid: int
    advancing: int
    comparable: int | None
    up_symbols: frozenset[str]
    broken_symbols: frozenset[str]
    advance_ratio: Metric
    up: Metric
    broken: Metric
    highest: Metric
    amount_change: Metric


@dataclass(frozen=True)
class OfflineBreadth:
    day: date
    rows: tuple[ConceptBreadth, ...]
    scope: Literal["offline_research"] = field(default="offline_research", init=False)


@dataclass(frozen=True)
class _Sample:
    members: dict[str, frozenset[str]]
    valid: dict[str, Fraction | None]  # 有效证券 → 当日金额，金额缺失不影响广度
    advancing: set[str]
    st: set[str]
    up: dict[str, int | None]
    broken: set[str]
    first_times: dict[str, str | None]


def _symbol(value: str, *, member: bool = False) -> bool:
    # 历史概念成分可能包含 .NQ，保留原始计数，不纳入沪深有效样本或日线名单。
    pattern = r"[0-9]{6}\.(SH|SZ|BJ|NQ)" if member else r"[0-9]{6}\.(SH|SZ|BJ)"
    return isinstance(value, str) and bool(re.fullmatch(pattern, value))


def _rows(frame: pl.DataFrame, day: date, *fields: str):
    columns = ("dt", "symbol", *fields)
    if frame.is_empty() or not set(columns).issubset(frame.columns):
        raise ValueError("数据源为空或缺列")
    seen = set()
    for dt, symbol, *values in frame.select(columns).iter_rows():
        if dt != day or not _symbol(symbol) or symbol in seen:
            raise ValueError("日期不符、证券无效或重复")
        seen.add(symbol)
        yield symbol, *values


def _number(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _sample(inputs: BreadthInputs) -> _Sample:
    snap = inputs.snapshot
    stamp = snap.fetched_at
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(ZoneInfo("Asia/Shanghai"))
    if stamp.date() != snap.day or stamp.time() >= time(9, 15):
        raise ValueError("非当日盘前概念快照")
    members = {code: group for code, group in snap.members.items() if code not in EXCLUDED_CONCEPTS}
    if not members or members.keys() != snap.index_count.keys() - EXCLUDED_CONCEPTS:
        raise ValueError("概念集合不完整")
    for code, group in members.items():
        if (not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}\.TI", code)
                or not isinstance(group, frozenset)
                or not group or not all(_symbol(s, member=True) for s in group)):
            raise ValueError("概念代码或成员无效")

    flags = dict(_rows(inputs.flags, snap.day, "is_st"))
    st = {s for s, value in flags.items() if value is True}
    valid = {}
    advancing = set()
    for s, close, pre, amount in _rows(inputs.daily, snap.day, "close", "pre_close", "amount"):
        if (not s.endswith((".SH", ".SZ")) or flags.get(s) is not False
                or not _number(close) or close <= 0 or not _number(pre) or pre <= 0):
            continue
        valid[s] = Fraction(str(amount)) if _number(amount) and amount >= 0 else None
        if close > pre:
            advancing.add(s)

    up = {}
    broken = set()
    first_times = {}
    optional = ("first_time",) if "first_time" in inputs.limits.columns else ()
    for s, kind, height, *first in _rows(inputs.limits, snap.day, "limit_type", "limit_times", *optional):
        if kind == "U":
            first_times[s] = first[0] if first and isinstance(first[0], str) else None
            up[s] = height if type(height) is int and height > 0 else None
        elif kind == "Z":
            broken.add(s)
        else:
            raise ValueError("只接受涨停和炸板名单")
    if not up or not broken:
        raise ValueError("涨停或炸板名单缺失")
    return _Sample(members, valid, advancing, st, up, broken, first_times)


def _turnover(code: str, valid: frozenset[str], today: _Sample,
              previous: _Sample | None) -> tuple[int | None, Metric]:
    if previous is None or code not in previous.members:
        return None, Metric(None, missing="缺相邻交易日同概念样本")
    common = valid & previous.members[code] & previous.valid.keys()
    if not common:
        return 0, Metric(None, missing="无共同有效成员")
    if any(today.valid[s] is None or previous.valid[s] is None for s in common):
        return len(common), Metric(None, missing="共同成员成交额缺失")
    base = sum(previous.valid[s] for s in common)
    if not base:
        return len(common), Metric(None, missing="前日成交额为零")
    return len(common), Metric(sum(today.valid[s] for s in common) / base - 1)


def _breadth(code: str, today: _Sample, previous: _Sample | None) -> ConceptBreadth:
    group = today.members[code]
    excluded = sum(not s.endswith((".SH", ".SZ")) or s in today.st for s in group)
    valid = group.intersection(today.valid.keys())
    missing = len(group) - excluded - len(valid)
    advances = len(valid & today.advancing)
    up = valid.intersection(today.up.keys())
    broken = valid & today.broken
    comparable, change = _turnover(code, valid, today, previous)
    if not valid:
        ratio = count_up = count_broken = highest = change = Metric(None, missing="无有效成员")
    else:
        ratio = Metric(Fraction(advances, len(valid)))
        count_up, count_broken = Metric(len(up)), Metric(len(broken))
        if not up:
            highest = Metric(None, missing="无涨停")
        elif any(today.up[s] is None for s in up):
            highest = Metric(None, missing="涨停高度缺失")
        else:
            highest = Metric(max(today.up[s] for s in up))
    return ConceptBreadth(code, len(group), excluded, missing, len(valid), advances,
                          comparable, up, broken, ratio, count_up, count_broken, highest, change)


def _current_sample(day: date, inputs: BreadthInputs,
                    sessions: Sequence[date]) -> tuple[_Sample, date | None]:
    calendar = tuple(sessions)
    if (type(day) is not date or inputs.snapshot.day != day or day not in calendar
            or any(type(d) is not date for d in calendar)
            or any(a >= b for a, b in zip(calendar, calendar[1:]))):
        raise ValueError("目标日或交易日历无效")
    pos = calendar.index(day)
    return _sample(inputs), calendar[pos - 1] if pos else None


def offline_breadth(day: date, inputs: BreadthInputs, *, sessions: Sequence[date],
                    previous: BreadthInputs | None = None) -> OfflineBreadth:
    """调用方提供实际成分、完整 SSE 开市日序列与收盘输入。比例为小数，按原值排名。

    历史样本可无新版指纹。本函数不验证来源、批次最终性或质检，结果限离线研究。
    """
    today, prior_day = _current_sample(day, inputs, sessions)
    prior = None
    if previous is not None and prior_day is not None and previous.snapshot.day == prior_day:
        prior = _sample(previous)
    rows = [_breadth(code, today, prior) for code in sorted(today.members)]
    # 每项独立计算竞争名次。初始代码顺序仅用于稳定展示，不参与打破并列。
    for name in ("advance_ratio", "up", "broken", "highest", "amount_change"):
        metrics = [getattr(row, name) for row in rows]
        values = sorted((m.value for m in metrics if m.value is not None), reverse=True)
        ranks = {}
        for position, value in enumerate(values, 1):
            ranks.setdefault(value, position)
        rows = [replace(row, **{name: replace(m, rank=ranks[m.value])}) if m.value is not None
                else row for row, m in zip(rows, metrics, strict=True)]
    return OfflineBreadth(day, tuple(rows))


@dataclass(frozen=True)
class Rotation:
    common: int
    risingBoth: int
    turnedUp: int
    lostAdvance: int


def rotation(today: _Sample, previous: _Sample | None, code: str) -> Rotation | None:
    """只比较上游已验证相邻开市日的共同有效成员。"""
    if previous is None or code not in previous.members:
        return None
    common = (today.members[code] & previous.members[code]
              & today.valid.keys() & previous.valid.keys())
    if not common:
        return None
    now = common & today.advancing
    prior = common & previous.advancing
    return Rotation(len(common), len(now & prior), len(now - prior), len(prior - now))
