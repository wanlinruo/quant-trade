"""#971 冻结合成入场与独立退出情景。绝非实收、前向样本或账户订单。"""
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from functools import cache

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.core.types import Symbol
from qsys.live.messages import MarketQuote
from qsys.research.kpl_auction_shadow import entry_five as five
from qsys.research.kpl_auction_shadow import exit_pair as pair

DAYS = (date(2026, 12, 31), *(date(2027, 1, i) for i in (*range(4, 9), *range(11, 16))))
CAL = AShareCalendar(DAYS)
S = Symbol.parse("600000.SH")
BUY = "A/2026-12-31/0932/fill:600000.SH"
ICE = dict(regime="冰点延续", sector=True, core=True)
WEAK = dict(regime="冰点局部修复", sector=False, core=False)
EXIT = dict(regime="明确退潮", sector=True, core=True)


def at(i, clock):
    return datetime.combine(DAYS[i], time.fromisoformat(clock), pair.BJ_TZ)


def quotes(i, prices=None, increments=None, suspended=(), pc=1000):
    total = amount = 0
    price = opening = high = low = (prices or {}).get("09:31", pc)
    result = []
    for minute in (*range(571, 691), *range(781, 897)):
        clock = f"{minute // 60:02d}:{minute % 60:02d}"
        price = (prices or {}).get(clock, price)
        high, low = max(high, price), min(low, price)
        inc = (increments or {}).get(clock, 10000)
        total += inc
        amount += inc * price
        result.append(MarketQuote(symbol=str(S), at=at(i, clock), received_at=at(i, clock),
                                  open=opening/100, price=price/100, low=low/100, high=high/100,
                                  prev_close=pc/100, upper_limit=11., lower_limit=9., volume=total,
                                  amount=amount/100, suspended=clock in suspended))
    return tuple(result)


def baseline(q):
    stamp = q.at + timedelta(seconds=10)
    return q.model_copy(update={"at": stamp, "received_at": stamp})


def entry(qty=400):
    tape = quotes(0)
    am = five.Selection("auction", (S,), *(at(0, f"09:25:{i}") for i in range(15, 19)))
    pm = five.Selection("tail", (), *(at(0, f"14:45:0{i}") for i in range(4)))
    points = []
    for clock in ("09:32", "09:35", "09:45", "14:45", "14:55"):
        q = next(q for q in tape if q.at == at(0, clock))
        bids = (five.Bid(S, 1020, baseline(q)),) if clock.startswith("09") else ()
        points.append(five.Checkpoint(f"source-{clock}", at(0, clock+":04"), at(0, clock+":05"),
                                      "中性市场", False, 5_000_000, bids, 2000, (S,) if bids else ()))
    return five.Day(DAYS[0], "study", 1020*qty + 1000, at(0, "09:25"), am, pm, tuple(points),
                    ((S, 1000),), ((S, 1000),), tape, ())


@cache
def binding(qty):
    group = five.simulate_five(CAL, (entry(qty),))[0]
    return group.result.book, group.review(CAL, at(0, "20:11")).account.slips[0]


def session(i=1, risks=None, close=1000, qty=400, **kwargs):
    tape = quotes(i, **kwargs)
    points = []
    for clock, changes in ({"09:46": {}, "10:15": {}, "14:55": {}} | (risks or {})).items():
        t = at(i, clock)
        r = pair.Risk(*binding(qty), f"risk-{i}-{clock}", t, t+timedelta(seconds=1), t+timedelta(seconds=2),
                      "中性市场", True, True, False, False, False, 0)
        points.append(replace(r, **changes))
    bases = tuple(baseline(q) for q in tape if q.at.time() not in (time(11, 30), time(14, 56)))
    return pair.Session(DAYS[i], tape, bases, tuple(points), close)


def run(*sessions, qty=400):
    return pair.compare_exits(CAL, (entry(qty),), "A", BUY, sessions)


def view(result, i=1, clock="20:11"):
    return result.review(at(i, clock))


def events(route, kind):
    return [e for e in route.events if e.kind == kind]


def test_same_fill_t_plus_one_red_stop_and_strict_review_cutoff():
    d = session(risks={"09:46": dict(ICE, red=True)}, prices={"09:31": 970})
    result = run(d)
    assert result.buy.trade == BUY and result.buy.qty == 400 and result.buy.price == 1001
    assert result.buy.fee == 504 and result.buy.net_cash == -400904
    assert view(result, 0, "09:33") is None
    assert all(r.sellable == 0 and r.equity is None for r in view(result, 0, "09:33:01"))
    assert all(r.equity == 400000 and not r.sales for r in view(result, 0))
    assert view(result, 0) == view(run(), 0)
    assert all(r.sellable == 0 for r in view(result, 1, "09:00"))
    assert all(r.sellable == 400 for r in view(result, 1, "09:00:01"))
    assert all(not events(r, "触发") for r in view(result, 1, "09:46:05"))
    assert [r.rule for r in view(result)] == ["X0", "X1", "X2", "X3", "X4"]
    assert not events(view(result, 1, "09:47:01")[0], "触发")
    for j in range(1, 5):
        r = view(result, 1, "09:46:06")[j]
        assert r.events[-1].reason == "红灯止损" and not events(r, "计划")
        assert view(result, 1, "09:46:10")[j].sellable == 400
        assert view(result, 1, "09:46:11")[j].sellable == 0
        assert not view(result, 1, "09:47")[j].sales
        sale = view(result, 1, "09:47:01")[j].sales[0].sale
        assert sale.at == at(1, "09:47") and sale.qty == 400 and sale.capture is None
        assert sale.realized == view(result)[j].equity + result.buy.net_cash
    assert len({r.sales[0].sale.order for r in view(result)}) == 5


def test_red_unconfirmed_or_loss_below_threshold_does_not_trigger():
    d = session(risks={"09:46": dict(red=True)}, prices={"09:31": 983})
    missing = session(risks={"09:46": dict(red=None)}, prices={"09:31": 970})
    for i, data in enumerate((d, missing)):
        early = view(run(data), 1, "09:48")
        assert not any(r.sales for r in early)
        if i:
            assert early[1].events[-1].reason == "复核缺证"


@pytest.mark.parametrize(("qty", "half"), [(100, 0), (200, 100), (300, 100), (400, 200)])
def test_exemption_weakness_and_retreat(qty, half):
    d = session(qty=qty, risks={"09:46": ICE, "10:15": WEAK, "14:55": EXIT})
    x0, x1, x2, x3, x4 = view(run(d, qty=qty))
    assert x0.sales[0].sale.at == x1.sales[0].sale.at == at(1, "14:56")
    assert x2.sales[0].sale.at == at(1, "09:47")
    assert events(x3, "复核")[0].reason == "冰点豁免至下次复核"
    assert x3.sales[0].sale.at == at(1, "10:16") and x3.sales[0].sale.qty == qty
    assert [s.sale.qty for s in x4.sales] == ([half, qty-half] if half else [qty])
    assert x4.sales[-1].sale.at == at(1, "14:56")
    assert sum(s.sale.realized for s in x4.sales) == x4.equity - x4.events[0].cost


@pytest.mark.parametrize("upgrade", [False, True])
def test_partial_reduction_only_retries_unfilled_target_unless_upgraded(upgrade):
    d = session(risks={"10:15": WEAK, "10:16": EXIT if upgrade else WEAK}, increments={"10:16": 1600})
    result = run(d)
    partial = view(result, 1, "10:16:01")[4]
    assert partial.sales[0].sale.qty == 80
    cancel = partial.events[-1]
    assert (cancel.kind, cancel.held, cancel.target, cancel.frozen) == ("撤余", 320, 120, 0)
    assert cancel.cost == 320723 and partial.sellable == 320
    pending = view(result, 1, "10:16:11")[4]
    assert pending.events[-1].frozen == (320 if upgrade else 120)
    end = view(result)[4]
    assert [s.sale.qty for s in end.sales] == [80, 320 if upgrade else 120]
    assert end.sellable == (0 if upgrade else 200)


def test_one_reduction_per_continuous_phase_including_unknown_and_overnight():
    first = session(risks={"09:46": WEAK, "10:15": dict(regime=None), "14:55": dict(WEAK, regime="过热分歧")})
    second = session(2, {"09:46": WEAK, "10:15": {}, "14:55": WEAK})
    result = run(first, second)
    assert len(view(result, 2, "10:00")[4].sales) == 1
    assert [s.sale.qty for s in view(result, 2)[4].sales] == [200, 100]
    assert view(result, 2)[4].sellable == 100


def test_expiry_overrides_seal_blocked_sale_carries_to_next_session():
    sessions = [session(i) for i in range(1, 4)]
    sessions.append(session(4, prices={"09:31": 1100}, increments={"14:56": 0}))
    sessions.append(session(5, prices={"09:31": 1100}))
    result = run(*sessions)
    for j in range(2, 5):
        expiry = view(result, 4)[j]
        assert not expiry.sales and events(expiry, "触发")[0].reason == "第五日到期"
        assert events(expiry, "撤余")[0].qty == expiry.events[-1].target == 400
        assert view(result, 5)[j].sales[0].sale.at == at(5, "09:32")
    assert view(result, 5)[0].sales[0].sale.at == at(1, "14:56")


@pytest.mark.parametrize(("field", "reason"), [("hard", "个股硬止损"), ("major", "重大风险")])
def test_major_or_hard_overrides_ice_even_when_suspended(field, reason):
    d = session(risks={"09:46": ICE | {field: True}}, suspended=("09:46",))
    for route in view(run(d)):
        assert events(route, "触发")[0].reason == reason
        assert events(route, "受阻")[0].at == at(1, "09:46:06")
        assert route.sales[0].sale.at == at(1, "09:48")


@pytest.mark.parametrize("missing", ["major", "hard", "core", "sector", "protection", "red"])
def test_no_ice_exemption_without_renewed_evidence(missing):
    d = session(risks={"09:46": ICE, "10:15": ICE | {missing: None}})
    for route in view(run(d))[3:]:
        assert events(route, "复核")[0].reason == "冰点豁免至下次复核"
        assert events(route, "触发")[0].reason == "冰点高风险"
        assert route.sales[0].sale.at == at(1, "10:16")


def test_dynamic_protection_not_retroactive_and_missing_cannot_clear_it():
    d = session(risks={"09:46": dict(protection=990), "10:15": dict(protection=None),
                       "14:55": dict(protection=990)},
                prices={"09:31": 950, "09:45": 1000, "10:16": 980})
    result = run(d)
    for route in view(result)[2:]:
        assert events(route, "复核")[1].reason == "复核缺证"
        assert events(route, "复核")[1].protection == 990
        assert events(route, "触发")[0].at == at(1, "10:16:05")
        assert route.sales[0].sale.at == at(1, "10:17")
    for level in (0, 989, True):
        with pytest.raises(ValueError, match="保护"):
            run(d, session(2, {"09:46": dict(protection=level)}))


def test_baseline_peak_updates_after_block_but_never_after_sale():
    d = session(prices={"09:31": 1060, "09:32": 1020, "09:34": 1090, "09:35": 1040, "09:37": 1100},
                increments={"09:33": 0}, suspended=("09:34",))
    # 09:33 零增量。下一分钟停牌不能将 10.90 当作峰值，恢复后再刷新峰值。
    resumed = session(prices={"09:31": 1060, "09:32": 1020, "09:34": 1090, "09:35": 1040, "09:36": 1100},
                      increments={"09:33": 0, "09:34": 2000})
    for route in view(run(d))[:2]:
        assert events(route, "触发")[0].reason == "X0移动止盈"
        assert route.sales[0].sale.peak == 1060
    result = run(resumed)
    sale, rest = view(result)[0].sales
    assert sale.sale.at == at(1, "09:34") and sale.sale.qty == 100
    assert sale.sale.peak == rest.sale.peak == 1090
    net = sale.sale.price * sale.sale.qty - sale.sale.fee
    assert sale.sale.capture == pytest.approx((net * 4 - 400904) / (1090 * 400 - 400904))
    assert sale.sample_high == pytest.approx(1100 / sale.sale.price - 1)
    assert not view(result)[2].sales


def test_follow_up_each_fill_uses_own_sale_day_and_visible_closes_only():
    first = session(increments={"14:56": 2000}, close=1010)
    prices = [1010, 990, 1000, 1020, 1030, 1050, 1060, 1090]
    later = [session(i, close=prices[i-1], pc=prices[i-2]) for i in range(2, 9)]
    result = run(first, *later)
    early = view(result, 1, "15:01")[0].sales[0]
    assert early.closes == (None, None, None, None)
    assert early.sample_high is None and early.sample_low is None
    partial = view(result, 1, "15:01:01")[0].sales[0]
    assert partial.closes[0] == pytest.approx(1010 / partial.sale.price - 1)
    assert partial.closes[1:] == (None, None, None)
    a, b = view(result, 6)[0].sales
    assert a.sale.at == at(1, "14:56") and b.sale.at == at(2, "09:32")
    assert a.closes == pytest.approx(tuple(p / a.sale.price - 1 for p in (1010, 990, 1020, 1050)))
    assert b.closes[-1] is None and a.sample_low == pytest.approx(990 / a.sale.price - 1)
    final = view(result, 8)[0].sales
    assert final[0] == a and final[1].closes[-1] == pytest.approx(1060 / b.sale.price - 1)
    assert final[1].sample_high == pytest.approx(1060 / b.sale.price - 1)
    assert view(result) == view(run(first))


def test_future_change_to_risk_or_execution_keeps_prior_visible_prefix():
    neutral = run(session())
    red = run(session(risks={"09:46": EXIT}))
    blocked = run(session(risks={"09:46": EXIT}, increments={"09:47": 0}))
    assert view(neutral, 1, "09:46:05") == view(red, 1, "09:46:05")
    assert view(red, 1, "09:47") == view(blocked, 1, "09:47")
    assert not view(blocked, 1, "09:47:01")[2].sales
    assert view(red, 1, "09:47:01")[2].sales
    with pytest.raises(ValueError, match="精确到秒"):
        view(red, 1, "09:47:00.1")


@pytest.mark.parametrize("field", ["day", "base", "volume", "same", "duplicate", "late", "tick", "close",
                                   "missing", "pc", "trade", "cross", "red", "flag", "duplicate_base", "count"])
def test_invalid_input_rejects_all_five(field):
    d = session()
    r, mid, late = d.risks
    if field == "day":
        d = session(2)
    elif field == "base":
        d = replace(d, bases=())
    elif field == "volume":
        q = d.bases[0]
        d = replace(d, bases=(q.model_copy(update={"volume": 50}), *d.bases[1:]))
    elif field == "same":
        q = d.bases[0]
        d = replace(d, bases=(q.model_copy(update={"at": at(1, "09:31:06")}), *d.bases[1:]))
    elif field == "duplicate":
        d = replace(d, risks=(r, mid, replace(late, source=r.source)))
    elif field == "late":
        d = replace(d, risks=(replace(r, available=at(1, "09:46:05")), mid, late))
    elif field == "tick":
        d = replace(d, minutes=(d.minutes[0].model_copy(update={"received_at": None}), *d.minutes[1:]))
    elif field == "close":
        d = replace(d, close=1101)
    elif field == "missing":
        d = replace(d, risks=(r, mid))
    elif field == "pc":
        d = session(pc=999)
    elif field == "trade":
        d = replace(d, risks=(replace(r, buy=replace(r.buy, trade="other")), mid, late))
    elif field == "cross":
        d = replace(d, risks=(replace(r, source="auction"), mid, late))
    elif field == "red":
        d = replace(d, risks=(r, replace(mid, red=True), late))
    elif field == "flag":
        d = replace(d, risks=(replace(r, major=1), mid, late))
    elif field == "duplicate_base":
        d = replace(d, bases=d.bases*2)
    else:
        d = replace(d, minutes=d.minutes[:-1])
    with pytest.raises(ValueError):
        run(d)


def test_wrong_group_and_unconfirmed_entry_cannot_seed_exits():
    for group, trade in (("B", BUY), ("A", "missing"), ("F", BUY)):
        with pytest.raises(ValueError, match="组"):
            pair.compare_exits(CAL, (entry(),), group, trade, ())


def test_broker_reject_and_cash_drift_fail_closed(monkeypatch):
    original = pair.PaperBroker.on_quote

    def drift(self, q, **kwargs):
        selling = any(o.side == pair.Side.SELL for o in self.pending())
        original(self, q, **kwargs)
        if selling and self.portfolio.cash > 0:
            self.portfolio.cash = round(self.portfolio.cash + .01, 2)

    with monkeypatch.context() as patch:
        patch.setattr(pair.PaperBroker, "on_quote", drift)
        with pytest.raises(ValueError, match="对账"):
            run(session())

    def reject(self, q, **kwargs):
        if any(o.side == pair.Side.SELL for o in self.pending()):
            self.cancel_all(q.at, "模拟拒单")
        else:
            original(self, q, **kwargs)

    monkeypatch.setattr(pair.PaperBroker, "on_quote", reject)
    with pytest.raises(ValueError, match="卖单拒绝"):
        run(session())


def test_ice_exemption_cannot_be_renewed_by_unknown_regime():
    result = run(session(risks={"09:46": ICE, "10:15": dict(regime=None)}))
    for route in view(result)[3:]:
        assert events(route, "触发")[0].reason == "冰点豁免到期缺证"
        assert route.sales[0].sale.at == at(1, "10:16")


def test_no_trades_on_holiday_or_during_lunch_and_no_cross_lot_reuse():
    source = entry(1200)
    group = five.simulate_five(CAL, (source,))[1]
    slips = group.review(CAL, at(0, "20:11")).account.slips
    assert len(slips) == 3
    d = session(risks={"11:30": dict(major=True)})
    d = replace(d, risks=tuple(replace(r, book=group.result.book, buy=slips[1]) for r in d.risks))
    result = pair.compare_exits(CAL, (source,), "B", slips[1].trade, (d,))
    assert result.buy == slips[1]
    assert result.review(datetime(2027, 1, 1, 12, tzinfo=pair.BJ_TZ)) is None
    for route in view(result):
        assert events(route, "触发")[0].at == at(1, "11:30:05")
        assert events(route, "委托")[0].at == at(1, "13:01:10")
        assert route.sales[0].sale.at == at(1, "13:02")
    with pytest.raises(ValueError, match="批次错配"):
        pair.compare_exits(CAL, (source,), "B", slips[0].trade, (d,))


def test_late_trigger_and_limit_down_require_fresh_baseline_after_reopening():
    first = session(risks={"14:56": dict(major=True)}, prices={"14:55": 1100})
    second = session(2, prices={"09:31": 900, "09:32": 950})
    result = run(first, second)
    assert all(not r.sales and not events(r, "委托") for r in view(result))
    for route in view(result, 2):
        assert events(route, "受阻")[0].at == at(2, "09:31:06")
        assert route.sales[0].sale.at == at(2, "09:33")


def test_partial_average_cost_one_cent_mismatch_stops_the_comparison():
    d = session(qty=200, increments={"14:56": 1000})
    with pytest.raises(ValueError, match="成本对账"):
        run(d, qty=200)


def test_same_trade_id_different_quantity_and_experiment_rejected():
    d = session()
    with pytest.raises(ValueError, match="批次错配"):
        run(d, qty=200)
    with pytest.raises(ValueError, match="批次错配"):
        pair.compare_exits(CAL, (replace(entry(), rule="other"),), "A", BUY, (d,))


def test_prior_close_is_a_visible_holding_peak_for_capture_only():
    first = session(close=1080)
    second = session(2, {"09:46": EXIT}, pc=1080, prices={"09:31": 1010})
    for route in view(run(first, second), 2)[2:]:
        sale = route.sales[0].sale
        assert sale.peak == 1080
        assert sale.capture == pytest.approx(sale.realized / (1080 * 400 - 400904))
    assert view(run(first, second))[0].sales[0].sale.peak == 1000


def test_priority_risk_at_expiry_and_during_existing_exit_is_retained():
    first = session(risks={"09:46": ICE, "09:47": dict(major=True)}, increments={"09:47": 0})
    x2 = view(run(first))[2]
    assert events(x2, "触发")[0].reason == "冰点高风险"
    assert events(x2, "复核")[0].reason == "重大风险"
    result = run(session(), session(2), session(3), session(4, {"14:55": dict(major=True)}))
    for route in view(result, 4)[2:]:
        trigger, = events(route, "触发")
        assert "重大风险" in trigger.reason and "第五日到期" in trigger.reason


@pytest.mark.parametrize("changed", [{"fee": 505, "net_cash": -400905}, {"qty": 400.0},
                                      {"price": 1000}, {"available": at(0, "09:33:01")}])
def test_same_trade_id_cannot_hide_different_fill_facts(changed):
    d = session()
    r, *rest = d.risks
    altered = replace(r, buy=replace(r.buy, **changed))
    with pytest.raises(ValueError, match="批次错配|字段类型"):
        run(replace(d, risks=(altered, *rest)))


@pytest.mark.parametrize("filled", [0, 80])
def test_red_upgrades_unfinished_reduction_after_cancel(filled):
    result = run(session(risks={"09:45": WEAK, "09:46": dict(red=True)},
                         prices={"09:31": 970}, increments={"09:46": filled * 20}))
    canceled = view(result, 1, "09:46:05")[4].events[-1]
    assert (canceled.kind, canceled.target, canceled.held, canceled.frozen) == ("撤余", 200-filled, 400-filled, 0)
    pending = view(result, 1, "09:46:11")[4]
    assert events(pending, "触发")[-1].reason == "红灯止损"
    assert pending.events[-1].frozen == 400-filled
    assert sum(s.sale.qty for s in pending.sales) == filled
    end = view(result)[4]
    assert (end.sales[-1].sale.at, end.sales[-1].sale.qty) == (at(1, "09:47"), 400-filled)
    assert sum(s.sale.qty for s in end.sales) == 400 and end.sellable == 0
