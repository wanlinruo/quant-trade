"""冻结的合成情景，价格、预算按分。跨组共用同一行情和名单。"""
from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Side
from qsys.core.types import Symbol
from qsys.live.messages import MarketQuote
from qsys.research.kpl_auction_shadow import entry_five as five
from qsys.research.kpl_auction_shadow import entry_ledger as ledger

DAYS = (date(2026, 12, 31), *(date(2027, 1, i) for i in range(4, 9)))
CAL = AShareCalendar(DAYS)
S, T = Symbol.parse("600000.SH"), Symbol.parse("000001.SZ")
POINTS = ("09:32", "09:35", "09:45", "14:45", "14:55")


def at(i, clock):
    return datetime.combine(DAYS[i], time.fromisoformat(clock), ledger.BJ_TZ)


def day(i=0, am=(S,), pm=(T,), *, held=(), budget=3_000_000, prices=None, increments=None, sales=(), pc=1000):
    def selection(name, symbols, clock):
        stamp = at(i, clock)
        return five.Selection(f"{i}/{name}", symbols, stamp, stamp + timedelta(seconds=1),
                              stamp + timedelta(seconds=2), stamp + timedelta(seconds=3))

    tape, lookup, last = [], {}, {}
    symbols = sorted(set(am + pm + held), key=str)
    for minute in (*range(571, 691), *range(781, 897)):
        clock = f"{minute // 60:02d}:{minute % 60:02d}"
        for s in symbols:
            q = last.get(s)
            price = (prices or {}).get((s, clock), round(q.price * 100) if q else pc)
            volume = (increments or {}).get((s, clock), 100000)
            stamp = at(i, clock)
            snap = MarketQuote(symbol=str(s), at=stamp, received_at=stamp, price=price/100,
                               prev_close=pc/100, upper_limit=11., lower_limit=9.,
                               open=q.open if q else price/100, high=max(q.high if q else 0., price/100),
                               low=min(q.low if q else 11., price/100), volume=(q.volume if q else 0) + volume,
                               amount=round((q.amount if q else 0) + volume * price/100, 2))
            tape.append(snap)
            lookup[s, clock] = last[s] = snap

    def base(s, clock, second):
        stamp = at(i, clock) + timedelta(seconds=second)
        return lookup[s, clock].model_copy(update={"at": stamp, "received_at": stamp})

    points = []
    for k, clock in enumerate(POINTS):
        selected = am if k < 3 else pm
        bids = tuple(five.Bid(s, 1020, base(s, clock, 10+j)) for j, s in enumerate(selected))
        points.append(five.Checkpoint(f"{i}/{clock}", at(i, clock + ":04"), at(i, clock + ":05"),
                                      "中性市场", False, 5_000_000, bids, (3000, 1000, 1000, 3000, 2000)[k], selected))
    return five.Day(DAYS[i], "v1", budget, at(i, "09:25"), selection("am", am, "09:25:15"),
                    selection("pm", pm, "14:45"), tuple(points), tuple((s, pc) for s in symbols),
                    tuple((s, round(last[s].price*100)) for s in symbols), tuple(tape),
                    tuple(base(s, clock, 40+j) for j, (s, clock) in enumerate(sales)))


def change(data, i, **kwargs):
    points = list(data.points)
    points[i] = replace(points[i], **kwargs)
    return replace(data, points=tuple(points))


def run(*days):
    return five.simulate_five(CAL, days)


def view(group, i=0, clock="20:11"):
    return group.review(CAL, at(i, clock))


def test_five_distinct_books_share_inputs_and_budget_without_reset():
    groups = run(day())
    assert [g.result.book.group for g in groups] == list("ABCDE")
    ids = [r.id for g in groups for r in g.result.receipts]
    assert len(ids) == len(set(ids))
    for g, times in zip(groups, [(0,), (0, 1, 2), (0, 3), (0, 1, 2, 3, 4), (0, 1, 2, 3, 4)], strict=True):
        end = view(g)
        a = end.account
        assert [p.at for p in end.allocations] == [at(0, POINTS[i]+":05") for i in times]
        assert [s.occurred for s in a.slips] == [at(0, POINTS[i])+timedelta(minutes=1) for i in times]
        assert a.statement.book.capital == 10_000_000 and a.statement.frozen_cash == 0
        assert a.statement.cash == 10_000_000 + sum(s.net_cash for s in a.slips) >= 7_000_000
        assert all(lot.sellable == 0 for lot in a.statement.lots.values())
        selections = [r.payload for r in a.statement.receipts if isinstance(r.payload, ledger.Selection)]
        assert selections[0] == ledger.Selection("am", "0/am", (S,))
        if g.result.book.group in "AB":
            assert len(selections) == 1 and all(s.symbol == S for s in a.slips)
        else:
            assert selections[1:] == [ledger.Selection("pm", "0/pm", (T,))]
            assert a.slips[-1].symbol == T
    a, b, c, d, e = [view(g).allocations for g in groups]
    assert a[0].tranche == 3_000_000 and b[0].tranche == 1_000_000
    assert c[0].tranche == 2_000_000 and c[1].tranche == 3_000_000 - c[1].spent
    assert d[0].tranche == 666666 and d[3].tranche == (3_000_000 - d[3].spent)//2
    assert d[4].tranche == 3_000_000 - d[4].spent
    assert [p.tranche for p in e] == [900000, 300000, 300000, 900000, 600000]


def test_same_stock_five_lots_sell_one_per_minute_and_reconcile():
    first = day(pm=(S,))
    second = day(1, (), (), held=(S,), prices={(S, "09:31"): 1060, (S, "09:32"): 1029},
                 sales=tuple((S, f"09:{i}") for i in range(32, 37)))
    for g, count in zip(run(first, second), (1, 3, 2, 5, 5), strict=True):
        start = view(g, 1, "09:00:01").account
        assert len(start.statement.lots) == count and all(
            lot.qty == lot.sellable > 0 for lot in start.statement.lots.values())
        end = view(g, 1).account
        buys, sells = end.slips[:count], end.slips[count:]
        assert len(end.triggers) == count and all(t.at == at(1, "09:32") for t in end.triggers)
        assert [s.lot for s in sells] == [b.trade for b in buys]
        assert [s.qty for s in sells] == [b.qty for b in buys]
        assert [s.occurred.minute for s in sells] == list(range(33, 33+count))
        assert all(s.side == Side.SELL for s in sells)
        assert not end.costs and not end.statement.lots
        assert end.statement.cash == 10_000_000 + sum(s.realized for s in sells)


def test_late_partial_cancels_at_1457_without_a_second_match():
    groups = run(day(am=(), increments={(T, "14:56"): 2020}))
    for g in groups[3:]:
        before = view(g, 0, "14:56").account
        after = view(g, 0, "14:57").account
        end = view(g, 0, "14:57:01").account
        assert len(before.slips) == 1 and after.slips[-1].qty == 100
        assert after.statement.frozen_cash > 0 and not end.statement.frozen_cash
        assert after.slips == end.slips and end.statement.status[end.slips[-1].order] == "cancelled"
        assert end.statement.cash == view(g).account.statement.cash


def test_prefix_is_independent_of_late_selection_and_other_group_changes():
    normal = run(day())
    other = run(day(pm=()))
    unconfirmed = run(change(day(), 3, confirmed=()))
    for index, g in enumerate(normal):
        assert view(g, 0, "14:45:03") == view(other[index], 0, "14:45:03")
        assert view(g, 0, "14:45:05") == view(unconfirmed[index], 0, "14:45:05")
        if index < 2:
            assert g == other[index]
        if index < 4:
            assert g == unconfirmed[index]
    e = view(unconfirmed[-1], 0, "14:45:06")
    assert e.allocations[-1].skipped == ((T, "E 本批未确认"),)
    assert len(view(unconfirmed[-1]).account.slips) == 4


def test_partial_sell_keeps_its_batch_and_does_not_spend_next_lots_volume():
    first = day(pm=(S,))
    second = day(1, (), (), held=(S,), prices={(S, "09:31"): 1060, (S, "09:32"): 1029},
                 increments={(S, "09:33"): 2020}, sales=tuple((S, f"09:{i}") for i in range(32, 38)))
    for g in run(first, second):
        prior = view(g).account
        partial = view(g, 1, "09:33:01").account
        original = prior.slips[0]
        assert partial.slips[-1].qty == 101 and partial.slips[-1].lot == original.trade
        assert partial.statement.lots[original.trade].sellable == original.qty - 101
        for lot in prior.slips[1:]:
            assert partial.statement.lots[lot.trade].sellable == lot.qty
            assert partial.costs[lot.trade] == -lot.net_cash
        end = view(g, 1).account
        assert end.slips[len(prior.slips)+1].qty == original.qty - 101
        assert end.statement.cash == 10_000_000 + sum(s.realized or 0 for s in end.slips)


def test_later_cheaper_lot_exits_before_untriggered_earlier_lot():
    first = day(pm=(), prices={(S, "09:35"): 950, (S, "09:45"): 1000})
    second = day(1, (), (), held=(S,), prices={(S, "09:31"): 1020, (S, "09:32"): 980},
                 sales=((S, "09:32"), (S, "14:55")))
    b = run(first, second)[1]
    morning = view(b, 1, "10:00").account
    assert len(morning.triggers) == 1 and morning.triggers[0].lot == morning.slips[1].trade
    assert morning.slips[-1].lot == morning.slips[1].trade
    assert set(morning.costs) == {morning.slips[i].trade for i in (0, 2)}
    end = view(b, 1).account
    assert list(end.costs) == [morning.slips[2].trade]


def test_retreat_lock_persists_and_does_not_turn_into_a_fake_order():
    sessions = run(change(day(), 1, regime="明确退潮", budget=0))
    for g in sessions:
        end = view(g)
        assert len(end.account.slips) == 1
        assert sum(isinstance(r.payload, ledger.Plan) for r in end.account.statement.receipts) == 1
        for allocation in end.allocations[1:]:
            assert allocation.tranche == 0 and allocation.skipped[0][1] == "退潮锁定"


def test_point_limit_is_cumulative_and_market_exposure_caps_new_risk():
    reduced = change(day(), 3, budget=100000)
    c = view(run(reduced)[2])
    assert c.allocations[-1].spent > 100000 and c.allocations[-1].tranche == 0
    assert len(c.account.slips) == 1
    richer = day(budget=8_000_000, prices={(S, "09:33"): 1010, (S, "14:45"): 1100})
    c = view(run(richer)[2])
    first, later = c.allocations
    assert first.tranche == 5_000_000 * 2 // 3
    assert later.market == c.account.slips[0].qty * 1100
    equity = 10_000_000 - later.spent + later.market
    assert later.tranche == equity // 2 - later.market < 5_000_000 - later.spent


def test_equal_weight_reserves_fees_and_zero_lots_stay_unplanned():
    groups = run(day(am=(T, S), pm=(), budget=408000))
    a = view(groups[0])
    assert [s.qty for s in a.account.slips] == [100, 100]
    b = view(groups[1])
    assert not b.account.slips
    assert b.allocations[0].skipped == ((T, "含费不足一手"), (S, "含费不足一手"))
    assert not any(isinstance(r.payload, ledger.Plan) for r in b.account.statement.receipts)


def test_zero_selection_zero_turnover_and_missing_are_distinct():
    empty = view(run(day(am=(), pm=()))[2])
    assert not empty.account.slips and all(not a.skipped for a in empty.allocations)
    assert [r.payload.symbols for r in empty.account.statement.receipts
            if isinstance(r.payload, ledger.Selection)] == [(), ()]
    unfilled = view(run(day(increments={(S, "09:33"): 0}))[0])
    assert not unfilled.account.slips and "cancelled" in unfilled.account.statement.status.values()
    with pytest.raises(ValueError, match="终筛缺证"):
        run(replace(day(), pm=None))


def test_shared_symbol_overnight_blocks_rebuy_and_exit_is_not_backdated():
    first = day(pm=())
    second = day(1, (S,), (), held=(S,), prices={(S, "09:31"): 1060, (S, "09:32"): 1029},
                 sales=tuple((S, f"09:{i}") for i in range(32, 35)))
    for g in run(first, second):
        assert view(g, 1, "09:32:11").account.statement.lots
        plans = [r for r in g.result.receipts if isinstance(r.payload, ledger.Plan)
                 and r.payload.side == Side.SELL]
        assert plans[0].occurred == at(1, "09:32:11")
        end = view(g, 1)
        assert not end.account.statement.lots
        assert all(p.skipped[0][1] == "隔夜批次当日不重买"
                   for p in end.allocations if p.at.date() == DAYS[1] and p.at.hour == 9)


@pytest.mark.parametrize("field", ["future", "same", "early", "duplicate", "mismatch", "none", "short",
                                   "e_weight", "e_subset", "e_bool", "regime", "ice", "budget", "bid",
                                   "quote", "volume", "frozen", "rule", "prev", "gap", "close"])
def test_reject_inconsistent_or_incomplete_inputs(field):
    d = day()
    point = d.points[3]
    bid, = point.bids
    base = bid.baseline
    if field == "future":
        d = change(d, 3, available=at(0, "14:46"))
    elif field == "same":
        d = replace(d, pm=replace(d.pm, available=point.planned))
    elif field == "early":
        d = replace(d, pm=replace(d.pm, first_seen=at(0, "14:44:59")))
    elif field == "duplicate":
        d = change(d, 4, source=point.source)
    elif field == "mismatch":
        d = change(d, 4, bids=())
    elif field == "none":
        d = change(d, 4, confirmed=None)
    elif field == "short":
        d = replace(d, points=d.points[:-1])
    elif field == "e_weight":
        d = change(d, 4, e_bps=2001)
    elif field == "e_subset":
        d = change(d, 4, confirmed=(S,))
    elif field == "e_bool":
        d = change(d, 4, e_bps=True)
    elif field == "regime":
        d = change(d, 2, regime="未知")
    elif field == "ice":
        d = change(day(pm=(S, T)), 3, regime="冰点局部修复", budget=1000000)
    elif field == "budget":
        d = change(d, 1, budget=5000001)
    elif field == "bid":
        d = change(d, 3, bids=(replace(bid, limit=1100),))
    elif field == "quote":
        bad = base.model_copy(update={"at": point.planned, "received_at": point.planned})
        d = change(d, 3, bids=(replace(bid, baseline=bad),))
    elif field == "volume":
        bad = base.model_copy(update={"volume": base.volume-1, "amount": base.amount-10})
        d = change(d, 3, bids=(replace(bid, baseline=bad),))
    elif field == "frozen":
        d = replace(d, budget_at=at(0, "09:32"))
    elif field == "close":
        d = replace(d, closes=((T, 1000),))
    else:
        second = day(2 if field == "gap" else 1, (), (), held=(T, S), pc=999 if field == "prev" else 1000,
                     sales=((T, "14:55"), (S, "14:55")))
        with pytest.raises(ValueError, match="规则变化|跨日前收"):
            run(d, replace(second, rule="v2") if field == "rule" else second)
        return
    with pytest.raises(ValueError):
        run(d)


def test_no_second_left_for_sell_plan_and_no_missing_sale_baseline():
    first = day(pm=())
    second = day(1, (S,), (), held=(S,), prices={(S, "09:31"): 1060, (S, "09:32"): 1029})
    point = second.points[0]
    bid, = point.bids
    stamp = at(1, "09:32:59")
    late = bid.baseline.model_copy(update={"at": stamp, "received_at": stamp})
    with pytest.raises(ValueError, match="决策秒"):
        run(first, change(second, 0, bids=(replace(bid, baseline=late),)))
    with pytest.raises(ValueError, match="卖单提交基线"):
        run(first, second)


def test_between_window_stop_and_missing_stop_evidence():
    stopped = change(day(), 3, stop_day=True)
    for g in run(stopped)[2:]:
        late = view(g)
        assert late.allocations[-1].locked and not late.allocations[-1].remaining
        assert all(s.symbol == S for s in late.account.slips)
    with pytest.raises(ValueError, match="停买证据"):
        run(change(day(), 3, stop_day=None))
    with pytest.raises(ValueError, match="同秒"):
        run(change(day(), 3, available=at(0, "14:45:03")))
    trial = change(day(), 0, regime="冰点局部修复", budget=1_000_000)
    with pytest.raises(ValueError, match="局部修复"):
        run(change(trial, 3, regime="冰点局部修复", budget=1_000_000))


def test_late_future_bid_and_partial_volume_do_not_change_prior_decisions():
    d = day()
    later = day(increments={(T, "14:56"): 0})
    bid, = d.points[-1].bids
    stamp = at(0, "14:55:59")
    late = bid.baseline.model_copy(update={"at": stamp, "received_at": stamp})
    for left, right, delayed in zip(run(d), run(later), run(change(d, 4, bids=(replace(bid, baseline=late),))),
                                    strict=True):
        assert view(left, 0, "14:56") == view(right, 0, "14:56")
        assert view(left, 0, "14:55:10") == view(delayed, 0, "14:55:10")


def test_other_groups_overnight_symbol_does_not_change_a_sale_schedule():
    first = day()
    with_t = day(1, (), (), held=(S, T), sales=((S, "14:55"),),
                 prices={(T, "09:31"): 1100})
    without_t = day(1, (), (), held=(S,), sales=((S, "14:55"),))
    left = run(first, with_t)
    right = run(day(pm=()), without_t)
    assert left[:2] == right[:2]
    assert view(left[-1], 1).account.statement.lots


def test_actual_sell_submission_order_cannot_reorder_earlier_plans():
    first = day(am=(T, S), pm=())
    prices = {(s, t): p for s in (T, S) for t, p in (("09:31", 1060), ("09:32", 1029))}
    clocks = ("09:32", "09:33", "09:34")

    def second(order):
        return day(1, (), (), held=(S, T), prices=prices, sales=tuple((s, t) for t in clocks for s in order))

    reversed_day = second((S, T))
    for left, right in zip(run(first, second((T, S))), run(first, reversed_day), strict=True):
        assert view(left, 1, "09:32:40") == view(right, 1, "09:32:40")
        rows = view(right, 1, "09:32:41").account.statement.receipts
        assert isinstance(rows[-1].payload, ledger.Submitted)
        assert rows[-1].id.endswith(f"/{S}/order")
        assert not view(right, 1).account.statement.lots
    q, r, *rest = reversed_day.sales
    same = r.model_copy(update={"at": q.at, "received_at": q.at})
    with pytest.raises(ValueError, match="同秒"):
        run(first, replace(reversed_day, sales=(q, same, *rest)))


def test_lower_buy_limit_cannot_increase_quantity_beyond_reference_price():
    d = day(pm=(), budget=98000, prices={(S, "09:33"): 940})
    bid, = d.points[0].bids
    a = view(run(change(d, 0, bids=(replace(bid, limit=950),)))[0])
    assert not a.account.slips and a.allocations[0].skipped == ((S, "按检查价不足一手"),)


def test_average_cost_half_cent_drift_rejects_whole_comparison():
    # E 两次成交 1300、300 股。卖出首批后组合均价计余仓 300490.5 分，按分应为 300491。
    first = day(pm=(), budget=2_000_000)
    for i, bps in enumerate((7000, 1600, 0, 0, 0)):
        first = change(first, i, e_bps=bps)
    assert [s.qty for s in view(run(first)[-1]).account.slips] == [1300, 300]
    second = day(1, (), (), held=(S,), prices={(S, "09:31"): 1060, (S, "09:32"): 1029},
                 sales=tuple((S, f"09:{i}") for i in range(32, 35)))
    with pytest.raises(ValueError, match="成本舍入"):
        run(first, second)
