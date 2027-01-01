"""A–X0 隔离路径，输入为显式构造的累计快照，绝非生产信号。"""
from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Side
from qsys.core.types import Symbol
from qsys.live.messages import MarketQuote
from qsys.research.kpl_auction_shadow import entry_ledger as ledger
from qsys.research.kpl_auction_shadow import entry_path as path
from qsys.research.kpl_auction_shadow import entry_simulation as sim

DAYS = (date(2026, 12, 31), *(date(2027, 1, i) for i in range(4, 9)))
CAL = AShareCalendar(DAYS)
S, T = Symbol.parse("600000.SH"), Symbol.parse("000001.SZ")


def at(i, clock):
    return datetime.combine(DAYS[i], time.fromisoformat(clock), ledger.BJ_TZ)


def morning(i, symbols=(), qty=300, budget=5_000_000, bought=None):
    d = sim.Decision(DAYS[i], f"source-{i}", symbols, at(i, "09:25:15"), at(i, "09:25:16"),
                     at(i, "09:25:17"), at(i, "09:25:18"), "v1", "中性市场", budget, at(i, "09:32:02"))

    def quote(s, clock, v):
        return MarketQuote(symbol=str(s), at=at(i, clock), received_at=at(i, clock), price=10.,
                           volume=v, amount=v * 10., open=10., high=10., low=10., prev_close=10.,
                           upper_limit=11., lower_limit=9.)

    tickets = tuple(sim.Ticket(s, 1000 * qty, 1000, 1020, quote(s, f"09:32:{5+k:02d}", 10000),
                               at(i, "09:32:01")) for k, s in enumerate(symbols))
    filled = symbols if bought is None else bought
    quotes = tuple(quote(s, "09:33", 10000 + 20 * qty) for s in filled)
    return path.Session(d, tickets, quotes, tuple((s, 1000) for s in filled), (), ())


def tape(i, prices=None, bases=(), *, s=S, volumes=None, suspended=(), pc=1000, upper=1100, lower=900):
    prices = prices or {}
    volumes = volumes or {}
    ticks, orders = [], []
    total = amount = 0
    opening = high = low = price = prices.get("09:31", pc)
    for minute in (*range(571, 691), *range(781, 897)):
        clock = f"{minute // 60:02d}:{minute % 60:02d}"
        price = prices.get(clock, price)
        high, low = max(high, price), min(low, price)
        volume = volumes.get(clock, 10000)
        total += volume
        amount += price * volume
        q = MarketQuote(symbol=str(s), at=at(i, clock), received_at=at(i, clock), price=price/100,
                        open=opening/100, high=high/100, low=low/100, prev_close=pc/100, volume=total,
                        amount=amount/100, suspended=clock in suspended, upper_limit=upper/100, lower_limit=lower/100)
        ticks.append(q)
        for submit in bases:
            if submit[:5] == clock:
                orders.append(q.model_copy(update=dict(at=at(i, submit), received_at=at(i, submit))))
    return tuple(ticks), tuple(orders)


def hold(i=1, prices=None, bases=("14:55:03",), *, closes=(), **kwargs):
    minutes, submissions = tape(i, prices, bases, **kwargs)
    return replace(morning(i), minutes=minutes, submissions=submissions, closes=closes)


def run(*sessions):
    return path.simulate_path(CAL, (morning(0, (S,)), *sessions))


def read(result, i=1, clock="20:11"):
    return result.review(CAL, at(i, clock))


def test_single_day_equivalence_and_next_day_settlement():
    first = morning(0, (S,))
    single = sim.simulate(CAL, first.decision, first.tickets, first.buys, first.closes)
    result = run(hold())
    old = read(result, 0)
    assert old.statement.cash == single.settled.cash == 9_699_197
    assert old.statement.marks == single.settled.marks
    assert [(r.occurred, r.available, type(r.payload)) for r in old.statement.receipts] == [
        (r.occurred, r.available, type(r.payload)) for r in single.settled.receipts]
    buy, = old.slips
    assert buy.qty == 300 and buy.price == 1001 and buy.fee == 503
    assert old.statement.lots[buy.trade].sellable == 0
    assert read(result, 1, "09:00") is None
    opened = read(result, 1, "09:00:01")
    assert opened.statement.lots[buy.trade].sellable == 300
    assert opened.statement.cash == old.statement.cash and opened.costs == {buy.trade: 300803}
    assert read(result, 1, "14:55").triggers == ()
    assert read(result, 1, "14:55:01").triggers[0].reason == "14:55未封板"
    assert read(result, 1, "14:55:03").statement.lots[buy.trade].sellable == 300
    assert read(result, 1, "14:55:04").statement.lots[buy.trade].sellable == 0
    assert read(result, 1, "14:56").slips == (buy,)
    end = read(result)
    sale = end.slips[-1]
    assert sale.lot == buy.trade and sale.side == Side.SELL and sale.qty == 300
    assert (sale.price, sale.fee, sale.net_cash, sale.realized) == (1000, 653, 299347, -1456)
    assert end.statement.cash == sim.CAPITAL + sale.realized == end.statement.current.equity
    assert not end.statement.lots and not end.costs and len(end.statement.marks) == 2
    assert read(result, 1, "20:10").statement.settled_at is None
    assert end.statement.settled_at == at(1, "20:10")
    assert read(result, 0) == read(run(), 0)


def test_partial_odd_lot_cancel_and_carry_to_next_session():
    day = hold(volumes={"14:56": 2020}, closes=((S, 1000),))
    result = run(day, hold(2, bases=("09:31:03",)))
    partial = read(result)
    purchase, sold = partial.slips
    assert sold.qty == 101 and sold.lot == purchase.trade
    assert partial.costs[purchase.trade] == 199533
    assert partial.statement.status[sold.order] == "cancelled"
    assert partial.statement.lots[purchase.trade].sellable == 199
    assert any(isinstance(r.payload, ledger.Cancelled) and r.payload.released == 199
               for r in partial.statement.receipts)
    end = read(result, 2)
    assert len(end.triggers) == 1 and not end.costs
    assert end.slips[-1].qty == 199 and end.slips[-1].occurred == at(2, "09:32")
    assert end.statement.cash - sim.CAPITAL == sum(s.realized for s in end.slips[1:])


def test_trigger_at_peak_boundary_and_partial_sale_cannot_unlock():
    prices = {"09:31": 1060, "09:32": 1030, "09:33": 1029, "09:34": 1100}
    result = run(hold(prices=prices, bases=("09:33:08", "09:34:08"), volumes={"09:34": 2000}))
    end = read(result)
    assert len(end.triggers) == 1 and end.triggers[0].at == at(1, "09:33")
    assert end.triggers[0].reason == "X0移动止盈"
    assert [x.qty for x in end.slips] == [300, 100, 200]
    assert not end.statement.lots


def test_fifth_day_is_per_lot_and_blocked_exit_survives_renewed_limit_up():
    keep = [hold(i, {"09:31": 1100}, (), closes=((S, 1000),)) for i in (1, 2, 3)]
    expiry = hold(4, {"09:31": 1100}, ("14:55:03",), volumes={"14:56": 0}, closes=((S, 1000),))
    result = run(*keep, expiry, hold(5, {"09:31": 1100}, ("09:31:03",)))
    assert not read(result, 3).triggers
    trigger, = read(result, 4).triggers
    assert trigger.age == 5 and trigger.at == at(4, "14:55") and trigger.reason == "第五日到期"
    assert len(read(result, 4).slips) == 1 and "cancelled" in read(result, 4).statement.status.values()
    final = read(result, 5)
    assert len(final.triggers) == 1 and final.slips[-1].occurred == at(5, "09:32")
    assert len(final.statement.marks) == 6 and not final.statement.lots


def test_morning_sale_and_new_buy_share_cash_and_preserve_both_partial_orders():
    day = hold(prices={"09:31": 1060, "09:32": 1029}, bases=("09:32:09", "09:33:09"),
               volumes={"09:33": 2000})
    new = morning(1, (T,))
    partial = new.buys[0].model_copy(update={"volume": 12000, "amount": 120000.})
    result = run(replace(new, minutes=day.minutes, submissions=day.submissions, buys=(partial,)))
    prefix = read(result, 1, "09:33:01")
    assert [(x.symbol, x.side, x.qty) for x in prefix.slips] == [
        (S, Side.BUY, 300), (S, Side.SELL, 100), (T, Side.BUY, 100)]
    assert prefix.statement.frozen_cash > 0
    assert prefix.statement.lots[prefix.slips[-1].trade].sellable == 0
    assert prefix.statement.lots[prefix.slips[0].trade].sellable == 200
    end = read(result)
    assert end.statement.frozen_cash == 0 and end.slips[-1].qty == 200
    assert end.statement.cash == sim.CAPITAL + sum(x.net_cash for x in end.slips)
    assert list(end.statement.lots.values()) == [ledger.Lot(T, DAYS[1], 100, 0)]


def test_no_spending_future_proceeds_no_same_day_rebuy():
    day = hold()
    new = morning(1, (T, S), 4700, bought=())
    first, repeated = new.tickets
    base = repeated.baseline.model_copy(update={"volume": 20000, "amount": 200000.})
    new = replace(new, tickets=(first, replace(repeated, baseline=base)))
    result = run(replace(new, minutes=day.minutes, submissions=day.submissions))
    blocked = [r.payload.reason for r in result.receipts if isinstance(r.payload, ledger.Blocked)]
    assert len(blocked) == 2 and "预算" in blocked[0] and "隔夜" in blocked[1]
    assert len(read(result).slips) == 2


def test_midday_boundary_defers_submission_and_requires_new_baseline():
    day = hold(prices={"11:29": 1060, "11:30": 1029}, bases=("13:01:05",))
    result = run(day)
    assert read(result, 1, "12:00").triggers[0].at == at(1, "11:30")
    assert read(result).slips[-1].occurred == at(1, "13:02")
    with pytest.raises(ValueError, match="基线"):
        run(replace(day, submissions=()))


@pytest.mark.parametrize("kind", ["停牌", "跌停", "无量", "限价"])
def test_exit_blocked_or_cancelled_does_not_credit_cash(kind):
    first = morning(0, (S,))
    quotes = hold(prices={"14:56": 900} if kind == "跌停" else None,
                  volumes={"14:56": 0} if kind == "无量" else None,
                  suspended=("14:56",) if kind == "停牌" else (),
                  closes=((S, 1000),))
    if kind == "限价":
        first = replace(first, closes=((S, 1100),))
        quotes = hold(prices={"09:31": 1046}, lower=1045, pc=1100, upper=1155,
                      closes=((S, 1046),), bases=("14:55:03",))
    result = read(path.simulate_path(CAL, (first, quotes)))
    assert result.statement.cash == 9699197 and len(result.slips) == 1
    assert "cancelled" in result.statement.status.values()
    assert next(iter(result.statement.lots.values())).sellable == 300


def test_blocked_then_reopens_and_capital_can_be_reinvested():
    result = run(hold(prices={"14:55": 900}, bases=(), closes=((S, 900),)),
                 hold(2, {"09:31": 901, "09:32": 910}, ("09:31:05",), pc=900, lower=810, upper=990),
                 morning(3, (S,)))
    day = read(result)
    assert day.statement.cash == 9699197 and list(day.statement.status.values()).count("blocked") == 1
    assert day.statement.current.equity == 9699197 + 270000
    sold = read(result, 2)
    assert sold.slips[-1].occurred == at(2, "09:32") and not sold.costs
    reentered = read(result, 3)
    assert reentered.slips[-1].lot != sold.slips[-1].lot
    assert reentered.statement.cash == sold.statement.cash - 300803
    assert len(reentered.statement.marks) == 4 and reentered.statement.current.drawdown < 0


def test_multi_symbol_orders_same_plan_distinct_submission_seconds():
    first = morning(0, (S, T))
    ticks1, orders1 = tape(1, bases=("14:55:02",))
    ticks2, orders2 = tape(1, bases=("14:55:03",), s=T)
    ticks = tuple(q for pair in zip(ticks2, ticks1, strict=True) for q in pair)
    second = replace(morning(1), minutes=ticks, submissions=orders2 + (
        orders1[0].model_copy(update=dict(at=at(1, "14:55:04"), received_at=at(1, "14:55:04"))),))
    result = read(path.simulate_path(CAL, (first, second)))
    assert [f.symbol for f in result.slips] == [S, T, T, S]
    assert result.slips[2].lot == result.slips[1].trade and result.slips[3].lot == result.slips[0].trade
    assert result.statement.cash == sim.CAPITAL - 2 * 1456
    same = orders1[0].model_copy(update=dict(at=at(1, "14:55:03"), received_at=at(1, "14:55:03")))
    with pytest.raises(ValueError, match="同秒"):
        path.simulate_path(CAL, (first, replace(second, submissions=orders2 + (same,))))


def test_signal_only_at_last_sample_and_overnight_obligation():
    day = hold(prices={"14:55": 1100, "14:56": 1050}, bases=(), closes=((S, 1050),))
    result = run(day, hold(2, {"09:31": 1110}, ("09:31:03",), pc=1050, upper=1155))
    assert not read(result, 1, "14:56").triggers
    assert read(result).triggers[0].at == at(1, "14:56")
    assert len(read(result).slips) == 1
    assert read(result, 2).slips[-1].occurred == at(2, "09:32")


def test_future_fill_cannot_change_earlier_review():
    full = run(hold())
    empty = run(hold(volumes={"14:56": 0}, closes=((S, 1000),)))
    assert read(full, 1, "14:56") == read(empty, 1, "14:56")
    assert read(full, 1, "14:56:01").statement.cash > read(empty).statement.cash
    with pytest.raises(ValueError, match="精确到秒"):
        full.review(CAL, at(1, "14:56:00.100"))


@pytest.mark.parametrize("field", ["pc", "source", "rule", "missing", "reverse", "extra",
                                   "close", "same_second", "wrong_day", "mark", "delay"])
def test_discontinuous_or_ambiguous_inputs_fail_closed(field):
    day = hold()
    if field == "pc":
        day = hold(pc=1010)
    elif field == "source":
        day = replace(day, decision=replace(day.decision, source="source-0"))
    elif field == "rule":
        day = replace(day, decision=replace(day.decision, rule="v2"))
    elif field == "missing":
        day = replace(day, minutes=day.minutes[1:])
    elif field == "reverse":
        day = replace(day, minutes=day.minutes[::-1])
    elif field == "extra":
        day = replace(day, submissions=day.submissions * 2)
    elif field == "close":
        day = replace(day, closes=((S, 1000),))
    elif field == "same_second":
        day = hold(bases=("14:55:01",))
    elif field == "wrong_day":
        day = hold(2)
    elif field == "mark":
        day = hold(bases=(), prices={"14:55": 1100}, closes=((S, 1101),))
    else:
        q = day.minutes[0]
        day = replace(day, minutes=(q.model_copy(update={"received_at": q.at + timedelta(seconds=1)}),
                                    *day.minutes[1:]))
    with pytest.raises(ValueError):
        run(day)


@pytest.mark.parametrize("change", [
    {"volume": 1}, {"amount": float("nan")}, {"amount": 1.}, {"price": 9.8},
    {"upper_limit": None}, {"lower_limit": 8.}, {"prev_close": 9.}, {"symbol": str(T)},
])
def test_execution_requires_consistent_submit_baseline(change):
    day = hold()
    bad = day.submissions[0].model_copy(update=change)
    with pytest.raises(ValueError):
        run(replace(day, submissions=(bad,)))


def test_reject_or_portfolio_drift_cannot_be_treated_as_cancellation(monkeypatch):
    original = path.PaperBroker.on_quote

    def reject(self, q, **kwargs):
        if any(o.side == Side.SELL for o in self.pending()):
            self.cancel_all(q.at, "拒单")
            return
        original(self, q, **kwargs)

    monkeypatch.setattr(path.PaperBroker, "on_quote", reject)
    with pytest.raises(ValueError, match="卖单提交后拒绝"):
        run(hold())


@pytest.mark.parametrize("field", ["available_qty", "cost_basis"])
def test_overnight_reconciliation_rejects_portfolio_drift(field, monkeypatch):
    original = path.Portfolio.unfreeze

    def drift(self):
        original(self)
        if self.positions:
            pos = self.positions[S]
            setattr(pos, field, getattr(pos, field) + 1)

    monkeypatch.setattr(path.Portfolio, "unfreeze", drift)
    with pytest.raises(ValueError, match="成本或可卖量"):
        run(hold())


def test_tampering_with_settlement_rejected_only_when_available():
    result = run(hold())
    last = result.receipts[-1]
    bad = replace(last, payload=replace(last.payload, equity=last.payload.equity + 1))
    altered = replace(result, receipts=(*result.receipts[:-1], bad))
    assert read(altered, 1, "20:10") == read(result, 1, "20:10")
    with pytest.raises(ValueError, match="独立结算"):
        read(altered)


def test_half_cent_residual_never_silently_changes_realized_profit():
    # 200702 分 × 150 / 200 为 150526.5 分，必须保留 150527 分。
    # 独立核算与实际执行端只要有 1 分差异，即使下一分钟清仓也不能掩盖。
    assert path._residual(200702, 200, 150) == 150527
    first = morning(0, (S,), qty=200)
    partial = hold(prices={"09:31": 1060, "09:32": 1029}, bases=("09:32:05", "09:33:05"),
                   volumes={"09:33": 1000})
    with pytest.raises(ValueError, match="成本舍入"):
        path.simulate_path(CAL, (first, partial))


def test_same_minute_new_cash_is_spendable_only_after_fill_confirmation():
    day = hold(prices={"14:55": 900}, bases=(), closes=((S, 900),))
    next_day = hold(2, {"09:31": 950}, ("09:31:04",), pc=900, upper=990, lower=810)
    buy = morning(2, (T,), qty=4700)
    result = run(day, replace(buy, minutes=next_day.minutes, submissions=next_day.submissions))
    before = read(result, 2, "09:32")
    after = read(result, 2, "09:32:01")
    assert before.statement.cash < after.statement.cash
    assert after.statement.frozen_cash == 0
    assert read(result, 2, "09:32:06").statement.frozen_cash > 0
    assert read(result, 2).slips[-1].symbol == T and read(result, 2).slips[-1].qty == 4700


def test_sell_order_cannot_reuse_the_signal_second():
    day = hold(prices={"09:31": 1060, "09:32": 1029}, bases=("09:32:06",))
    new = morning(1, (T,))
    with pytest.raises(ValueError, match="基线缺失或同秒"):
        run(replace(new, minutes=day.minutes, submissions=day.submissions))


def test_morning_sale_waits_for_buy_quotes_even_without_a_fill():
    day = hold(prices={"09:31": 1060, "09:32": 1029}, bases=("09:32:09", "09:33:40"),
               volumes={"09:33": 2000})
    new = morning(1, (T,))
    quote = new.buys[0].model_copy(update={"received_at": at(1, "09:33:20")})
    empty = quote.model_copy(update={"volume": 10000, "amount": 100000.})
    base = replace(new, minutes=day.minutes, submissions=day.submissions)
    filled = run(replace(base, buys=(quote,)))
    missed = run(replace(base, buys=(empty,), closes=()))
    assert read(filled, 1, "09:33:02") == read(missed, 1, "09:33:02")
    assert read(filled, 1, "09:33:20") == read(missed, 1, "09:33:20")
    for result in (filled, missed):
        sales = [r for r in result.receipts if isinstance(r.payload, ledger.Plan)
                 and r.payload.side == Side.SELL]
        assert sales[-1].available == at(1, "09:33:21")


@pytest.mark.parametrize("volume", [10000, 40000])
def test_repeat_selection_must_fit_between_overnight_quotes(volume):
    day = hold()
    new = morning(1, (S,), bought=())
    ticket, = new.tickets
    bad = ticket.baseline.model_copy(update={"volume": volume, "amount": volume * 10.})
    with pytest.raises(ValueError, match="累计量额"):
        run(replace(new, minutes=day.minutes, submissions=day.submissions,
                    tickets=(replace(ticket, baseline=bad),)))


def test_overnight_price_limits_must_cover_previous_close():
    with pytest.raises(ValueError, match="前收或限价"):
        run(hold(prices={"09:31": 1100}, bases=(), lower=1050, closes=((S, 1100),)))


def test_end_of_day_unsealed_check_is_a_single_checkpoint():
    day = hold(prices={"14:55": 1100, "14:56": 1099}, bases=(), closes=((S, 1099),))
    result = read(run(day))
    assert not result.triggers and len(result.slips) == 1


def test_suspended_mark_is_not_a_trade_but_cannot_postpone_expiry():
    def suspended(i):
        clocks = tuple(c.strftime("%H:%M") for c in path._CLOCKS)
        return hold(i, bases=(), volumes=dict.fromkeys(clocks, 0), suspended=clocks, closes=((S, 1000),))

    result = run(*(suspended(i) for i in range(1, 5)))
    assert not read(result, 3).triggers
    expired = read(result, 4)
    assert len(expired.triggers) == 1 and expired.triggers[0].reason == "第五日到期"
    assert "blocked" in expired.statement.status.values() and len(expired.slips) == 1
