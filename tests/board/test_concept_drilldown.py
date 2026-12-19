"""#881 下钻与概念广度使用相同有效样本，按证券去重并保留并列。"""

from dataclasses import replace
from datetime import time
from fractions import Fraction

import polars as pl
import pytest

from qsys.data.board.concept_breadth import offline_breadth
from qsys.data.board.concept_drilldown import Leaders, offline_drilldown
from tests.board.test_concept_breadth import (
    A, B, C, D, DAILY, FRI, LIMITS, MON, SESSIONS, X, Y, Z, sample,
)


def with_times(times=("100000", "95959", "92500"), **kwargs):
    inputs = sample(**kwargs)
    return replace(inputs, limits=inputs.limits.with_columns(pl.Series("first_time", times)))


def drill(inputs, codes=(X,)):
    return offline_drilldown(MON, inputs, sessions=SESSIONS, codes=codes)


def test_drill_distinguishes_leaders_and_preserves_overlapping_members():
    inputs = with_times(daily=[*DAILY[:2], (C, 10., 10., 120.), DAILY[3]])
    result = drill(inputs, (Z, Y, X))
    assert result.scope == "offline_research" and result.day == MON
    assert [r.code for r in result.concepts] == [X, Y, Z]
    x, y, z = result.concepts
    assert x.earliest == Leaders((B,)) and x.highest == Leaders((A,))
    assert x.largest_amount == z.largest_amount == Leaders((C,))
    assert y.largest_amount == Leaders((A,))
    assert z.earliest == z.highest == Leaders((), "无涨停")
    assert [r.symbol for r in result.stocks] == sorted((A, B, C, D))
    stocks = {r.symbol: r for r in result.stocks}
    assert stocks[A].concepts == stocks[B].concepts == (X, Y)
    assert stocks[C].concepts == (X, Z)
    assert stocks[A].first_seal == time(10) and stocks[B].first_seal == time(9, 59, 59)
    assert stocks[C].first_seal is None and stocks[C].height is None
    assert stocks[C].limit_type == "Z" and stocks[C].amount == Fraction(120)
    assert stocks[D].limit_type is None and stocks[D].concepts == (Z,)
    breadth = offline_breadth(MON, inputs, sessions=SESSIONS)
    for detail, row in zip(result.concepts, breadth.rows, strict=True):
        matches = [r for r in result.stocks if detail.code in r.concepts]
        assert detail.valid == row.valid == len(matches)
        assert {r.symbol for r in matches if r.limit_type == "U"} == row.up_symbols
        assert {r.symbol for r in matches if r.limit_type == "Z"} == row.broken_symbols
    assert sum(r.up.value for r in breadth.rows) == 4
    assert sum(r.limit_type == "U" for r in result.stocks) == 2


def test_all_ties_and_non_event_turnover_leader():
    inputs = with_times(("92500", "092500", "0"), groups={X: [C, B, A], Y: [D, C]},
                        limits=[(A, "U", 2), (B, "U", 2), LIMITS[2]],
                        daily=[DAILY[0], (B, 10., 10., 100.), *DAILY[2:]])
    x, y = drill(inputs, (X, Y)).concepts
    assert x.earliest == x.highest == x.largest_amount == Leaders(tuple(sorted([A, B])))
    assert y.largest_amount == Leaders((D,))
    assert all(r.concepts == (X,) for r in drill(inputs).stocks)


@pytest.mark.parametrize("bad", [None, "", "0", "96000", "250000", "09:30:00", "９３０００"])
def test_missing_first_seal_keeps_other_metrics_and_old_breadth(bad):
    inputs = with_times(("150003", bad, "92500"))
    result = drill(inputs)
    x = result.concepts[0]
    assert x.earliest == Leaders((), "首封时间缺失")
    assert x.highest == x.largest_amount == Leaders((A,))
    stocks = {r.symbol: r for r in result.stocks}
    assert stocks[A].first_seal == time(15, 0, 3)
    assert stocks[B].first_seal is None and stocks[B].limit_type == "U"
    assert offline_breadth(MON, inputs, sessions=SESSIONS) == offline_breadth(
        MON, sample(), sessions=SESSIONS)


def test_absent_or_non_string_first_time_not_inferred():
    for inputs in (sample(), with_times((92500, 93000, 94500))):
        assert drill(inputs).concepts[0].earliest == Leaders((), "首封时间缺失")
        assert offline_breadth(MON, inputs, sessions=SESSIONS).rows[0].up.value == 2


def test_partial_amount_and_height_missing_independently():
    inputs = with_times(limits=[LIMITS[0], (B, "U", None), LIMITS[2]],
                        daily=[*DAILY[:2], (C, 10., 10., None), DAILY[3]])
    x, y, z = drill(inputs, (X, Y, Z)).concepts
    assert x.highest == y.highest == Leaders((), "涨停高度缺失")
    assert x.earliest == y.earliest == Leaders((B,))
    assert x.largest_amount == z.largest_amount == Leaders((), "成交额缺失")
    assert y.largest_amount == Leaders((A,))


def test_excludes_st_unknown_missing_and_out_of_scope_members():
    inputs = with_times(groups={X: [A, B, C, D, "920001.BJ"], Y: [A, C, D]},
                        flags=[(A, True), (B, False), (C, None), (D, False), ("920001.BJ", False)],
                        daily=[*DAILY[:3], (D, 0., 10., 1000.), ("920001.BJ", 10., 10., 1000.)])
    result = drill(inputs, (Y, X))
    assert len(result.stocks) == 1 and result.stocks[0].symbol == B
    x, y = result.concepts
    assert x.earliest == x.highest == x.largest_amount == Leaders((B,))
    assert y.valid == 0 and y.earliest == y.highest == y.largest_amount == Leaders((), "无有效成员")


@pytest.mark.parametrize("codes", [(), (X, X), (X, "885999.TI"), ("885338.TI",), X])
def test_invalid_selection_never_returns_partial_results(codes):
    with pytest.raises(ValueError):
        drill(sample(groups={X: [A], "885338.TI": [B]}), codes)


def test_whole_market_missing_side_wrong_day_and_conflicts_rejected():
    for limits in (LIMITS[:2], LIMITS[2:], LIMITS + [(A, "Z", None)]):
        with pytest.raises(ValueError):
            drill(sample(limits=limits))
    with pytest.raises(ValueError):
        drill(sample(FRI))
    with pytest.raises(ValueError):
        drill(replace(sample(), limits=sample(FRI).limits))
    with pytest.raises(ValueError):
        offline_drilldown(MON, sample(), sessions=(FRI,), codes=(X,))
