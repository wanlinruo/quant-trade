"""#881 盘后概念内个股对照。仅用于离线研究，不将概念归属解释为涨停原因。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from fractions import Fraction
from typing import Literal, TypeVar

from qsys.data.board.concept_breadth import BreadthInputs, _current_sample
from qsys.data.board.reconcile import _clock


@dataclass(frozen=True)
class StockDetail:
    symbol: str
    concepts: tuple[str, ...]  # 只列所选概念，跨概念按证券合并
    amount: Fraction | None
    limit_type: Literal["U", "Z"] | None
    height: int | None
    first_seal: time | None  # 涨停名单直取时间，不混用盘中观测


@dataclass(frozen=True)
class Leaders:
    symbols: tuple[str, ...]
    missing: str | None = None


@dataclass(frozen=True)
class ConceptDetail:
    code: str
    valid: int
    earliest: Leaders
    highest: Leaders
    largest_amount: Leaders


@dataclass(frozen=True)
class OfflineDrilldown:
    day: date
    concepts: tuple[ConceptDetail, ...]
    stocks: tuple[StockDetail, ...]
    scope: Literal["offline_research"] = field(default="offline_research", init=False)


def _first_seal(raw: str | None, day: date) -> time | None:
    if raw is None:
        return None
    try:
        parsed = _clock(raw, datetime.combine(day, time.min))
    except ValueError:
        return None
    return parsed.time() if parsed else None


_Value = TypeVar("_Value", int, Fraction, time)


def _leaders(values: dict[str, _Value | None], missing: str, *, earliest: bool = False) -> Leaders:
    # 不完整时不把其余成员的最值称为全组第一。
    if not values:
        return Leaders((), "无涨停")
    known = [v for v in values.values() if v is not None]
    if len(known) != len(values):
        return Leaders((), missing)
    best = min(known) if earliest else max(known)
    return Leaders(tuple(sorted(s for s, value in values.items() if value == best)))


def offline_drilldown(day: date, inputs: BreadthInputs, *, sessions: Sequence[date],
                      codes: Sequence[str]) -> OfflineDrilldown:
    """与 offline_breadth 共用样本口径。调用方负责完整日历、快照和收盘输入。

    首封和高度只比较涨停股。成交额比较全部有效成员，包括炸板和未触板的股票。
    """
    sample, _ = _current_sample(day, inputs, sessions)
    selected = tuple(codes)
    if (not selected or any(not isinstance(c, str) or c not in sample.members for c in selected)
            or len(set(selected)) != len(selected)):
        raise ValueError("请选择非空、有效且不重复的概念代码")

    times = {s: _first_seal(raw, day) for s, raw in sample.first_times.items()}
    memberships: dict[str, list[str]] = defaultdict(list)
    concepts = []
    for code in sorted(selected):
        valid = sample.members[code].intersection(sample.valid.keys())
        if not valid:
            empty = Leaders((), "无有效成员")
            concepts.append(ConceptDetail(code, 0, empty, empty, empty))
            continue
        for symbol in valid:
            memberships[symbol].append(code)
        up = valid.intersection(sample.up.keys())
        concepts.append(ConceptDetail(
            code, len(valid),
            _leaders({s: times[s] for s in up}, "首封时间缺失", earliest=True),
            _leaders({s: sample.up[s] for s in up}, "涨停高度缺失"),
            _leaders({s: sample.valid[s] for s in valid}, "成交额缺失"),
        ))

    stocks = tuple(StockDetail(
        symbol, tuple(memberships[symbol]), sample.valid[symbol],
        "U" if symbol in sample.up else "Z" if symbol in sample.broken else None,
        sample.up.get(symbol), times.get(symbol),
    ) for symbol in sorted(memberships))
    return OfflineDrilldown(day, tuple(concepts), stocks)
