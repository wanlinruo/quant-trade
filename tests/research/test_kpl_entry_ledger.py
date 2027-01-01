"""只使用合成回执。金额单位为分，卖出批次来自买入成交而非计划日期。"""

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Side
from qsys.core.types import Symbol
from qsys.research.kpl_auction_shadow import entry_ledger as l

D1, D2, D3 = date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)
CAL = AShareCalendar([D1, D2, D3])
S, T = Symbol.parse("990001.SH"), Symbol.parse("990002.SZ")
BOOK = l.Book("isolated", D1, "expanded", "D", 10_000_000, l.VERSION, "X0")
CASH = BOOK.capital


def at(t, day=D1):
    return datetime.combine(day, time.fromisoformat(t), l.BJ_TZ)


def receipt(seq, key, t, payload, day=D1, book=BOOK):
    return l.Receipt(book, seq, key, at(t, day), at(t, day), payload)


def read(events, t="23:59:59", day=D1, book=BOOK):
    return l.replay(book, CAL, events, at(t, day))


def morning():
    return [
        receipt(1, "opening", "09:00", l.Open(CASH, ())),
        receipt(2, "am", "09:25:16", l.Selection("am", "am-lock", (S,))),
        receipt(3, "p", "09:32", l.Plan(S, Side.BUY, 300, "am", "risk-a")),
        receipt(4, "o", "09:32:01", l.Submitted("p", 310_000)),
        receipt(5, "f1", "09:33", l.Execution("o", 100, 1000, 501, 9499, 200_000)),
        receipt(6, "ask", "09:33:01", l.CancelRequested("o")),
        receipt(7, "f2", "09:33:02", l.Execution("o", 50, 990, 100, 400, 150_000)),
        receipt(8, "ack", "09:33:04", l.Cancelled("o", 150_000, "余单已撤")),
    ]


def settled():
    return morning() + [
        receipt(9, "mark", "15:00", l.Mark(((S, 1010),))),
        receipt(10, "close", "20:10", l.Settlement(9_849_899, ((S, 150),), 10_001_399, "day-close")),
    ]


def overnight():
    return settled() + [
        receipt(11, "next", "09:00", l.Open(9_849_899, ((S, 150),)), D2),
        receipt(12, "out", "09:35", l.Plan(S, Side.SELL, 100, "f1", "x0"), D2),
        receipt(13, "sell", "09:35:01", l.Submitted("out", 100), D2),
    ]


def test_partial_cancel_and_fills_during_cancel():
    events = morning()
    plan = read(events, "09:32:01")
    assert plan.status["p"] == "planned" and plan.available_cash == CASH and not plan.lots
    pending = read(events, "09:33")
    assert pending.frozen_cash == 310_000 and pending.cash == CASH
    partial = read(events, "09:33:01")
    assert partial.status["o"] == "partial"
    assert partial.available_cash == CASH - 100_501 - 200_000
    requested = read(events, "09:33:02")
    assert requested.frozen_cash == 200_000 and requested.status["o"] == "cancelling"
    more = read(events, "09:33:04")
    assert more.status["o"] == "cancelling" and more.frozen_cash == 150_000
    assert more.cash == 9_849_899 and more.current is None
    done = read(events)
    assert done.status["o"] == "cancelled" and done.available_cash == more.cash
    assert done.lots == {"f1": l.Lot(S, D1, 100, 0), "f2": l.Lot(S, D1, 50, 0)}
    assert done.receipts == tuple(events)
    assert read(events, day=D2) is None


def test_receipt_time_strict_cutoff_and_future_corruption():
    events = morning()[:5]
    events[4] = replace(events[4], available=at("09:33:10"))
    end = at("09:33:10").astimezone(timezone.utc)
    before = l.replay(BOOK, CAL, events, end)
    assert before == read(events[:4], "09:33:10")
    assert not before.lots and before.cash == CASH
    assert read(events, "09:33:11").lots["f1"].qty == 100
    invalid = replace(events[4], id="", seq=99, payload=None)
    assert read(events[:4] + [invalid], "09:33:10") == before
    with pytest.raises(ValueError):
        read(events[:4] + [invalid], "09:33:11")
    with pytest.raises(ValueError, match="时区"):
        l.replay(BOOK, CAL, events, end.replace(tzinfo=None))
    with pytest.raises(ValueError, match="精确到秒"):
        l.replay(BOOK, CAL, events, end + timedelta(microseconds=1))


def test_marks_and_settlement_are_independent():
    events = settled()
    close = read(events, "20:10")
    assert close.settled_at is None and close.current.equity == 10_001_399
    assert close.current.net_value == 10_001_399 / CASH
    assert read(events).settled_at == at("20:10")
    later = overnight()[:11]
    assert read(later, day=D2).current is None
    result = read(later + [receipt(12, "lower", "10:00", l.Mark(((S, 900),)), D2)], day=D2)
    assert result.current.drawdown == (9_849_899 + 135_000) / 10_001_399 - 1
    assert len(result.marks) == 2 and result.settled_at is None


def test_sell_locks_one_fill_lot_and_keeps_other_lots_separate():
    events = overnight()
    out = read(events, day=D2)
    assert out.lots["f1"].sellable == 0 and out.lots["f2"].sellable == 50
    events.extend([
        receipt(14, "sale", "09:36", l.Execution("sell", 60, 1100, 520, 0, 40), D2),
        receipt(15, "stop", "09:37", l.CancelRequested("sell"), D2),
        receipt(16, "stopped", "09:38", l.Cancelled("sell", 40, "确认撤余量"), D2),
    ])
    assert read(events, "09:38", D2).lots["f1"] == l.Lot(S, D1, 40, 0)
    final = read(events, day=D2)
    assert final.lots["f1"] == l.Lot(S, D1, 40, 40)
    assert final.cash == 9_849_899 + 66_000 - 520
    assert final.lots["f2"] == out.lots["f2"]
    filled = read(overnight() + [receipt(14, "all", "09:36", l.Execution("sell", 100, 1100, 555, 0, 0), D2)], day=D2)
    assert set(filled.lots) == {"f2"} and filled.status["sell"] == "filled"


@pytest.mark.parametrize("group", list("ABCDE"))
@pytest.mark.parametrize("capital", [10_000_000, 100_000_000])
@pytest.mark.parametrize("pool", ["expanded", "zt_only"])
def test_group_and_capital_isolation(group, capital, pool):
    book = replace(BOOK, group=group, capital=capital, pool=pool)
    events = [replace(e, book=book) for e in morning()]
    events[0] = replace(events[0], payload=l.Open(capital, ()))
    events.extend([
        receipt(9, "pm", "14:45", l.Selection("pm", "pm-lock", (T,)), book=book),
        receipt(10, "late", "14:45:01", l.Plan(T, Side.BUY, 100, "pm", "risk-pm"), book=book),
        receipt(11, "halt", "14:45:02", l.Blocked("late", "不可成交"), book=book),
    ])
    if group in "AB":
        with pytest.raises(ValueError, match="入场时点"):
            read(events, book=book)
    else:
        r = read(events, book=book)
        assert r.status["late"] == "blocked" and r.cash == capital - 150_101
        assert set(r.lots) == {"f1", "f2"}
    if book != BOOK:
        with pytest.raises(ValueError, match="错配"):
            read(events[:4] + [morning()[4]], book=book)


def test_explicit_empty_selection_is_not_missing():
    events = morning()[:1]
    assert read([]) is None
    assert not any(isinstance(r.payload, l.Selection) for r in read(events).receipts)
    events.append(receipt(2, "empty", "09:25:16", l.Selection("am", "zero", ())))
    assert read(events).receipts[-1].payload.symbols == ()
    assert read(events).current is None
    with pytest.raises(ValueError, match="入选依据"):
        read(events + [replace(morning()[2], payload=l.Plan(S, Side.BUY, 100, "empty", "risk"))])


@pytest.mark.parametrize("index,payload", [
    (0, l.Open(CASH - 1, ())),
    (1, l.Selection("am", "", (S,))),
    (1, l.Selection("pm", "wrong", (S,))),
    (1, l.Selection("am", "dup", (S, S))),
    (2, l.Plan(T, Side.BUY, 100, "am", "wrong")),
    (2, l.Plan(S, Side.BUY, 100, "pm", "wrong")),
    (3, l.Submitted("p", CASH + 1)),
    (3, l.Submitted("unknown", 10)),
    (4, l.Execution("o", 301, 1000, 501, 8499, 0)),
    (4, l.Execution("o", 100, 1000, None, 10000, 200000)),
    (4, l.Execution("o", True, 1000, 501, 9499, 200000)),
    (4, l.Execution("o", 100, 1000, 501, 9498, 200000)),
    (4, l.Execution("o", 100, 1000, 501, 209499, 0)),
    (4, l.Execution("o", 300, 1000, 501, 9498, 1)),
    (5, l.Cancelled("o", 200000, "无申请")),
    (6, l.CancelRequested("o")),
    (7, l.Cancelled("o", 149999, "差额")),
    (8, l.Mark(())),
    (9, l.Settlement(9_849_899, ((S, 149),), 10_001_399, "mismatch")),
    (9, l.Settlement(9_849_899, ((S, 150),), 10_001_400, "mismatch")),
])
def test_bad_receipt_rejects_whole_statement(index, payload):
    events = settled()
    events[index] = replace(events[index], payload=payload)
    with pytest.raises(ValueError):
        read(events)


def test_prefix_must_balance_before_offsetting_later_error():
    events = morning()
    events[4] = replace(events[4], payload=replace(events[4].payload, remaining=199999))
    events[6] = replace(events[6], payload=replace(events[6].payload, released=399))
    with pytest.raises(ValueError, match="冻结不守恒"):
        read(events)


@pytest.mark.parametrize("replacement", [
    dict(id="f1"), dict(seq=88), dict(available=at("09:32")),
    dict(occurred=at("09:31")), dict(book=replace(BOOK, experiment="other")),
    dict(book=replace(BOOK, version="parallel-v1")), dict(book=replace(BOOK, exit_rule="X1")),
])
def test_duplicate_reordered_or_foreign(replacement):
    events = morning()
    events[6] = replace(events[6], **replacement)
    with pytest.raises(ValueError):
        read(events)


def test_cannot_sell_new_lot_reuse_shares_or_reopen_cancelled_order():
    sell = l.Plan(S, Side.SELL, 1, "f1", "x0")
    with pytest.raises(ValueError, match="T\\+1"):
        read(morning() + [receipt(9, "out", "14:55", sell)])
    with pytest.raises(ValueError, match="T\\+1"):
        read(overnight() + [receipt(14, "again", "10:00", sell, D2)], day=D2)
    with pytest.raises(ValueError, match="终结"):
        read(morning() + [receipt(9, "after", "10:00", l.Execution("o", 150, 1000, 0, 0, 0))])


def test_no_reset_on_missing_or_skipped_settlement():
    opening = overnight()[10]
    with pytest.raises(ValueError, match="缺结算"):
        read(settled()[:-1] + [replace(opening, seq=10)], day=D2)
    with pytest.raises(ValueError, match="不连续"):
        read(settled() + [replace(opening, occurred=at("09:00", D3), available=at("09:00", D3))], day=D3)
    with pytest.raises(ValueError, match="期初"):
        read(settled() + [replace(opening, payload=l.Open(CASH, ()))], day=D2)


def test_order_must_use_an_available_selection_and_stay_in_its_window():
    events = morning()[:3]
    events[1] = replace(events[1], available=events[2].occurred)
    with pytest.raises(ValueError, match="入选依据"):
        read(events)
    with pytest.raises(ValueError, match="早盘买单超窗"):
        read(morning()[:3] + [receipt(4, "late", "14:45", l.Submitted("p", 310000))])
    with pytest.raises(ValueError, match="终筛"):
        read(morning() + [receipt(9, "pm", "14:45", l.Selection("pm", "am-lock", (S,)))])
    with pytest.raises(ValueError, match="终筛"):
        read(morning() + [receipt(9, "pm", "14:55", l.Selection("pm", "pm-lock", (S,)))])


def test_buy_full_fill_after_cancel_request_finishes_without_second_release():
    events = morning()[:6] + [receipt(7, "last", "09:33:02", l.Execution("o", 200, 990, 100, 1900, 0))]
    result = read(events)
    assert result.status["o"] == "filled" and result.frozen_cash == 0
    assert result.available_cash == CASH - 100501 - 198100
    assert result.lots["last"] == l.Lot(S, D1, 200, 0)
    with pytest.raises(ValueError, match="终结"):
        read(events + [morning()[-1]])


def test_a_and_c_one_batch_per_window():
    for group in ("A", "C"):
        book = replace(BOOK, group=group)
        events = [replace(e, book=book) for e in morning()]
        with pytest.raises(ValueError, match="重复单次窗口"):
            read(events + [receipt(9, "again", "09:35", events[2].payload, book=book)], book=book)


def test_late_settlement_cannot_backfill_next_open():
    events = overnight()[:11]
    events[9] = replace(events[9], available=at("09:01", D2))
    events[10] = replace(events[10], available=at("09:02", D2))
    with pytest.raises(ValueError, match="尚不可用"):
        read(events, day=D2)


def test_unresolved_freeze_prevents_settlement_and_double_sell_is_rejected():
    events = morning()[:7] + [replace(r, seq=r.seq - 1) for r in settled()[8:]]
    with pytest.raises(ValueError, match="未决"):
        read(events)
    pre = overnight()[:12]
    together = pre + [
        receipt(13, "second", "09:35:01", pre[-1].payload, D2),
        receipt(14, "sell", "09:35:02", l.Submitted("out", 100), D2),
        receipt(15, "sell2", "09:35:03", l.Submitted("second", 100), D2),
    ]
    with pytest.raises(ValueError, match="超卖"):
        read(together, day=D2)


def test_close_cannot_be_replaced_by_postmarket_estimate():
    events = settled()
    events[8] = replace(events[8], occurred=at("15:01"), available=at("15:01"))
    with pytest.raises(ValueError, match="估值时标"):
        read(events)


def test_settlement_received_at_next_open_is_too_late():
    events = overnight()[:11]
    events[9] = replace(events[9], available=events[10].occurred)
    with pytest.raises(ValueError, match="尚不可用"):
        read(events, day=D2)


@pytest.mark.parametrize("mark_time", ["09:33:30", "09:34:00"])
def test_late_fill_does_not_reprice_earlier_or_simultaneous_mark(mark_time):
    events = morning()[:5]
    events[4] = replace(events[4], available=at("09:34"))
    mark = receipt(6, "stale", mark_time, l.Mark(((S, 1010),)))
    events.append(replace(mark, available=at("09:34:01")))
    with pytest.raises(ValueError, match="尚不可用"):
        read(events)


def test_same_second_with_subsecond_precision_still_excludes_a_dependent_mark():
    events = morning()[:5]
    events[4] = replace(events[4], available=at("09:34:00.001"))
    mark = receipt(6, "simultaneous", "09:34:00.999", l.Mark(((S, 1010),)))
    with pytest.raises(ValueError, match="尚不可用"):
        read(events + [mark])
    later = receipt(6, "later", "09:34:01", l.Mark(((S, 1010),)))
    result = read(events + [later])
    assert result.current.equity == CASH - 100_501 + 101_000
    assert result.current.cumulative_return == result.current.equity / CASH - 1


def test_independent_plans_in_same_batch_still_require_prior_selection():
    events = morning()[:3]
    events[1] = replace(events[1], payload=l.Selection("am", "lock", (S, T)))
    events.append(receipt(4, "also", "09:32", l.Plan(T, Side.BUY, 100, "am", "other")))
    assert read(events).status == {"p": "planned", "also": "planned"}
    events[1] = replace(events[1], available=at("09:32"))
    with pytest.raises(ValueError, match="尚不可用"):
        read(events)


def test_close_fill_requires_independent_price_time_and_later_calculation():
    stream = overnight() + [
        replace(receipt(14, "auction", "15:00", l.Execution("sell", 100, 1100, 555, 0, 0), D2),
                available=at("15:00:04", D2)),
    ]
    close = at("15:00", D2)
    valuation = l.Mark(((S, 1100),), close_at=close)
    mark = receipt(15, "closing", "15:00:05", valuation, D2)
    cash = 9_849_899 + 110_000 - 555
    settlement = receipt(16, "settle", "20:00", l.Settlement(cash, ((S, 50),), cash + 55000, "last"), D2)
    assert read(stream + [mark], "15:00:04", D2).lots["f1"].qty == 100
    pending = read(stream + [mark], "15:00:05", D2)
    assert "f1" not in pending.lots and pending.current is None
    done = read(stream + [mark, settlement], day=D2)
    assert done.current.at == mark.occurred and done.current.price_at == close
    assert done.settled_at == settlement.available and done.current.equity == cash + 55000
    with pytest.raises(ValueError, match="尚不可用"):
        read(stream + [replace(mark, occurred=at("15:00:04", D2))], day=D2)
    with pytest.raises(ValueError, match="估值时标"):
        read(stream + [replace(mark, payload=replace(valuation, close_at=at("14:59", D2)))], day=D2)
    with pytest.raises(ValueError, match="估值时标"):
        read(stream + [mark, replace(mark, seq=16, id="duplicate", occurred=at("15:00:06", D2),
                                     available=at("15:00:06", D2))], day=D2)


def test_estimate_before_late_close_fill_is_not_the_final_balance():
    close = at("15:00", D2)
    initial = receipt(14, "indicative", "15:00", l.Mark(((S, 1100),)), D2)
    late = replace(receipt(15, "auction", "15:00", l.Execution("sell", 100, 1100, 555, 0, 0), D2),
                   available=at("15:00:04", D2))
    updated = receipt(16, "final", "15:00:05", l.Mark(((S, 1100),), close_at=close), D2)
    events = overnight() + [initial, late, updated]
    earlier = read(events, "15:00:04", D2)
    assert earlier.current.equity == 9_849_899 + 165_000
    assert read(events, "15:00:05", D2).current is None
    revised = read(events, day=D2)
    assert revised.current.equity == earlier.current.equity - 555
    assert revised.marks[-2] == earlier.current and revised.settled_at is None
