"""#881 离线概念广度。样本为合成数据，不回填历史概念或收盘证据。"""

from dataclasses import replace
from datetime import date, datetime, timezone
from fractions import Fraction

import polars as pl
import pytest

from qsys.data.board.concept_breadth import BreadthInputs, Metric, offline_breadth
from qsys.data.board.concepts import ConceptSnapshot

FRI, MON, TUE = date(2026, 12, 11), date(2026, 12, 14), date(2026, 12, 15)
SESSIONS = (FRI, MON, TUE)
A, B, C, D = "600001.SH", "000002.SZ", "600003.SH", "000004.SZ"
X, Y, Z = "885001.TI", "885002.TI", "885003.TI"
GROUPS = {Z: [C, D], X: [A, B, C], Y: [A, B]}
DAILY = [(A, 11., 10., 100.), (B, 10., 10., 50.), (C, 9., 10., 20.), (D, 12., 10., 30.)]
LIMITS = [(A, "U", 2), (B, "U", 1), (C, "Z", None)]


def sample(day=MON, *, groups=GROUPS, daily=DAILY, flags=None, limits=LIMITS):
    def frame(rows, fields):
        return pl.DataFrame([(day, *row) for row in rows], orient="row",
                            schema=["dt", "symbol", *fields])

    snap = ConceptSnapshot(day, datetime.combine(day, datetime.min.time()).replace(hour=8),
                           {c: frozenset(s) for c, s in groups.items()},
                           {c: 777 for c in groups}, "historical")
    if flags is None:
        flags = [(s, False) for s in (A, B, C, D)]
    return BreadthInputs(snap, frame(daily, ["close", "pre_close", "amount"]),
                         frame(flags, ["is_st"]), frame(limits, ["limit_type", "limit_times"]))


def calculate(today, previous=None):
    result = offline_breadth(MON, today, sessions=SESSIONS, previous=previous)
    assert result.scope == "offline_research" and result.day == MON
    return {r.code: r for r in result.rows}


def test_each_metric_ranks_independently_ties_skip_and_zero_counts_rank():
    rows = calculate(sample())
    assert list(rows) == [X, Y, Z]
    x, y, z = rows.values()
    assert x.up == y.up == Metric(2, 1)
    assert z.up == Metric(0, 3)
    assert x.highest == y.highest == Metric(2, 1)
    assert z.highest == Metric(None, missing="无涨停")
    assert x.broken == z.broken == Metric(1, 1)
    assert y.broken == Metric(0, 3)
    assert x.advance_ratio == Metric(Fraction(1, 3), 3)
    assert y.advance_ratio == z.advance_ratio == Metric(Fraction(1, 2), 1)
    assert x.up_symbols == y.up_symbols == {A, B}
    assert x.broken_symbols | z.broken_symbols == {C}
    assert sum(r.up.value for r in rows.values()) == 4
    assert len(frozenset.union(*(r.up_symbols for r in rows.values()))) == 2


def test_coverage_exclusions_are_disjoint_and_flat_kept_in_denominator():
    # D 为 ST 且缺日线，C 的 ST 未知，缺少 600099 日线，不重复计数。
    groups = {X: [A, A, B, C, D, "600099.SH", "920001.BJ", "430001.NQ"],
              Y: [D, C], "885338.TI": [A]}
    rows = calculate(sample(groups=groups, daily=DAILY[:3],
                            flags=[(A, False), (B, False), (C, None), (D, True)]))
    assert set(rows) == {X, Y}
    r = rows[X]
    assert (r.members, r.excluded, r.missing, r.valid, r.advancing) == (7, 3, 2, 2, 1)
    assert r.advance_ratio.value == Fraction(1, 2)
    assert r.broken.value == 0
    empty = rows[Y]
    for metric in (empty.up, empty.broken, empty.highest, empty.advance_ratio, empty.amount_change):
        assert metric == Metric(None, missing="无有效成员")


@pytest.mark.parametrize("bad", [None, 0., -1., float("nan"), float("inf")])
def test_invalid_prices_not_used_in_any_metric(bad):
    bars = [(A, bad, 10., 1.), (B, 10., bad, 1.), *DAILY[2:]]
    row = calculate(sample(daily=bars))[X]
    assert (row.missing, row.valid, row.up.value, row.broken.value) == (2, 1, 0, 1)


@pytest.mark.parametrize("height", [None, 0, -1])
def test_incomplete_height_does_not_claim_lower_maximum(height):
    row = calculate(sample(limits=[(A, "U", height), *LIMITS[1:]]))[X]
    assert row.up == Metric(2, 1) and row.up_symbols == {A, B}
    assert row.highest == Metric(None, missing="涨停高度缺失")


def test_adjacent_open_days_common_members_only_and_unrounded_ranks():
    old = sample(FRI, groups={X: [A, B, D], Y: [A, C], Z: [D]},
                 daily=[(A, 1., 1., 50.), (B, 1., 1., 25.00001), *DAILY[2:]])
    x, y, z = calculate(sample(), old).values()
    assert x.comparable == 2 and x.amount_change.value == Fraction(15000000, 7500001) - 1
    assert y.comparable == 1 and y.amount_change == Metric(1, 1)
    assert x.amount_change.rank == 2
    assert z.comparable == 1 and z.amount_change == Metric(0, 3)
    assert round(float(x.amount_change.value), 4) == round(float(y.amount_change.value), 4)


@pytest.mark.parametrize("bad", [None, -1., float("nan"), float("inf")])
def test_missing_amount_in_common_set_invalidates_only_that_metric(bad):
    old = sample(FRI, daily=[(A, 11., 10., bad), *DAILY[1:]])
    x, _, z = calculate(sample(), old).values()
    assert x.comparable == 3 and x.up.value == 2
    assert x.amount_change == Metric(None, missing="共同成员成交额缺失")
    assert z.amount_change == Metric(0, 1)


def test_no_substitution_for_missing_base_or_different_day():
    old = sample(FRI, groups={X: [D], Y: [A]}, daily=[(A, 1., 1., 0.), *DAILY[1:]])
    x, y, z = calculate(sample(), old).values()
    assert x.comparable == 0 and x.amount_change == Metric(None, missing="无共同有效成员")
    assert y.comparable == 1 and y.amount_change == Metric(None, missing="前日成交额为零")
    assert z.comparable is None and z.amount_change.rank is None
    rows = offline_breadth(TUE, sample(TUE), sessions=SESSIONS, previous=old).rows
    assert all(r.amount_change == Metric(None, missing="缺相邻交易日同概念样本") for r in rows)
    assert rows[0].up.rank == 1


@pytest.mark.parametrize("limits", [[], LIMITS[:2], LIMITS[2:], LIMITS + [LIMITS[0]],
                                    LIMITS + [(A, "Z", None)], LIMITS + [(D, "D", None)]])
def test_empty_one_sided_duplicate_or_overlapping_lists_rejected(limits):
    with pytest.raises(ValueError):
        calculate(sample(limits=limits))


@pytest.mark.parametrize("source", ["daily", "flags", "limits"])
def test_wrong_day_empty_and_duplicated_sources_rejected(source):
    today = sample()
    frame = getattr(today, source)
    for invalid in (frame.clear(), getattr(sample(FRI), source), frame.vstack(frame)):
        with pytest.raises(ValueError):
            calculate(replace(today, **{source: invalid}))


def test_open_calendar_and_actual_premarket_members_required():
    today = sample()
    for sessions in ((), (FRI, TUE), (MON, MON), (MON, FRI)):
        with pytest.raises(ValueError):
            offline_breadth(MON, today, sessions=sessions)
    for invalid in (sample(FRI), sample(groups={X: []}),
                    replace(today, snapshot=replace(today.snapshot, members={X: frozenset([A])}))):
        with pytest.raises(ValueError):
            calculate(invalid)
    for stamp in (datetime(2026, 12, 13, 8), datetime(2026, 12, 14, 9, 15),
                  datetime(2026, 12, 14, 1, 15, tzinfo=timezone.utc)):
        with pytest.raises(ValueError):
            calculate(replace(today, snapshot=replace(today.snapshot, fetched_at=stamp)))


def test_non_market_member_cannot_satisfy_limit_source_and_previous_st_is_not_comparable():
    with pytest.raises(ValueError):
        calculate(sample(limits=[*LIMITS[:2], ("430001.NQ", "Z", None)]))
    old = sample(FRI, flags=[(A, True), (B, False), (C, False), (D, None)])
    rows = calculate(sample(), old)
    assert rows[X].comparable == 2 and rows[Y].comparable == 1
    assert rows[Z].comparable == 1 and rows[Z].amount_change.value == 0


@pytest.mark.parametrize("bad", [None, -1., float("nan"), float("inf")])
def test_missing_today_amount_preserves_coverage_and_counts(bad):
    today = sample(daily=[(A, 11., 10., bad), *DAILY[1:]])
    x, _, z = calculate(today, sample(FRI)).values()
    assert x.comparable == 3 and x.up == Metric(2, 1)
    assert x.amount_change == Metric(None, missing="共同成员成交额缺失")
    assert z.amount_change == Metric(0, 1)


@pytest.mark.parametrize("height", [None, 1.5])
def test_second_up_missing_or_fractional_height(height):
    today = sample(limits=[LIMITS[0], (B, "U", height), LIMITS[2]])
    row = calculate(today)[X]
    assert row.up == Metric(2, 1) and row.up_symbols == {A, B}
    assert row.highest == Metric(None, missing="涨停高度缺失")


def test_rotation_only_counts_members_valid_on_both_days():
    from qsys.data.board.concept_breadth import Rotation, _sample, rotation

    today = _sample(sample(groups={X: [A, B, C, D]}))
    prior = _sample(sample(FRI, groups={X: [A, B, C]}, daily=[
        (A, 10., 10., None), (B, 11., 10., 20.), (C, 11., 10., 30.),
    ], flags=[(A, False), (B, False), (C, True)]))
    assert rotation(today, prior, X) == Rotation(2, 0, 1, 1)
    assert rotation(today, today, X) == Rotation(4, 2, 0, 0)
    assert rotation(today, None, X) is None
    assert rotation(today, prior, Y) is None
