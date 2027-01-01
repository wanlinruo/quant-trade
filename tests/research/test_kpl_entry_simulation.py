"""#971 扩大池 A–X0 单本隔离仿真。金额为分，行情单位为元和股。"""

from dataclasses import replace
from datetime import date, datetime, time

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.core.types import Symbol
from qsys.live.messages import MarketQuote
from qsys.research.kpl_auction_shadow import entry_ledger as ledger
from qsys.research.kpl_auction_shadow import entry_simulation as sim

DAY, NEXT = date(2026, 12, 31), date(2027, 1, 4)
CAL = AShareCalendar([DAY, NEXT])
S, T = Symbol.parse("600000.SH"), Symbol.parse("000001.SZ")


def at(clock, day=DAY):
    return datetime.combine(day, time.fromisoformat(clock), ledger.BJ_TZ)


def quote(symbol=S, clock="09:33:00", volume=1_002_000, price=10.0, **overrides):
    fields = dict(symbol=str(symbol), at=at(clock), received_at=at(clock), price=price,
                  volume=volume, amount=volume * price, open=10., high=max(10., price),
                  low=min(10., price), prev_close=10., upper_limit=11., lower_limit=9.)
    return MarketQuote(**(fields | overrides))


def ticket(symbol=S, clock="09:32:05"):
    return sim.Ticket(symbol, 300_000, 1000, 1020, quote(symbol, clock, 1_000_000), at("09:32:01"))


def decision(**changes):
    return replace(sim.Decision(
        DAY, "expanded-frozen", (S,), at("09:25:15"), at("09:25:16"), at("09:25:17"),
        at("09:25:18"), "rules-1", "中性市场", 5_000_000, at("09:32:02"),
    ), **changes)


def run(d=None, tickets=None, quotes=None, closes=None):
    return sim.simulate(CAL, d or decision(), (ticket(),) if tickets is None else tickets,
                        (quote(),) if quotes is None else quotes,
                        ((S, 1010),) if closes is None else closes)


def read(result, clock):
    return ledger.replay(result.book, CAL, result.receipts, at(clock))


def test_partial_fill_cash_and_next_session_are_independently_replayed():
    result = run()
    assert result.book.pool == "expanded" and result.book.group == "A"
    assert result.book.capital == 10_000_000 and result.book.exit_rule == "X0"
    assert result.book.experiment.startswith("simulation:")
    assert read(result, "09:32:05").frozen_cash == 0
    pending = read(result, "09:33:00")
    assert pending.frozen_cash == 306_503 and pending.available_cash == 9_693_497
    partial = read(result, "09:33:01")
    assert partial.cash == 9_899_399  # 100 股×10.01 元及 5.01 元费用
    assert partial.frozen_cash == 204_502 and partial.available_cash == 9_694_897
    assert [lot.sellable for lot in partial.lots.values()] == [0]
    assert read(result, "09:34:01").frozen_cash == 0
    assert result.settled.cash == partial.cash and result.settled.current.equity == 10_000_399
    assert result.overnight.cash == partial.cash
    assert list(result.overnight.lots.values()) == [ledger.Lot(S, DAY, 100, 100)]
    assert result.receipts[-1].occurred == at("09:00", NEXT)
    assert not result.overnight.current
    assert run().receipts == result.receipts


def test_volume_is_incremental_and_unmatched_balance_is_released():
    result = run(quotes=(quote(volume=1_000_000),), closes=())
    assert result.settled.cash == 10_000_000 and not result.overnight.lots
    assert "cancelled" in result.settled.status.values()
    assert not any(isinstance(r.payload, ledger.Execution) for r in result.receipts)


def test_full_fill_and_future_quote_cannot_alter_order():
    filled = run(quotes=(quote(volume=1_006_000),))
    assert list(filled.overnight.lots.values()) == [ledger.Lot(S, DAY, 300, 300)]
    assert "filled" in filled.settled.status.values()
    assert not any(isinstance(r.payload, ledger.Cancelled) for r in filled.receipts)
    assert read(filled, "09:33") == read(run(), "09:33")


def test_orders_share_one_budget_even_before_any_fills():
    d = decision(symbols=(S, T), budget=500_000)
    result = run(d, (ticket(), ticket(T, "09:32:06")))
    blocked = [r.payload for r in result.receipts if isinstance(r.payload, ledger.Blocked)]
    assert len(blocked) == 1 and "预算" in blocked[0].reason
    assert read(result, "09:33").frozen_cash == 306_503
    assert {lot.symbol for lot in result.settled.lots.values()} == {S}


def test_empty_selection_and_blocked_are_distinct():
    empty = run(decision(symbols=()), (), (), ())
    blocked = run(decision(regime="明确退潮", budget=0), quotes=(), closes=())
    assert empty.settled.status == {}
    assert list(blocked.settled.status.values()) == ["blocked"]
    assert empty.overnight.cash == blocked.overnight.cash == 10_000_000
    assert not empty.overnight.lots and not blocked.overnight.lots


@pytest.mark.parametrize("changes", [
    dict(regime="未知"), dict(regime="冰点延续", budget=1), dict(regime="过热分歧", budget=5_000_001),
    dict(budget=True), dict(budget=-1), dict(rule=""), dict(source=" "),
    dict(first_seen=at("09:25:17")), dict(received=None), dict(available=at("09:32:00")),
    dict(available=at("09:25:18", NEXT)), dict(frozen=at("09:25:19")),
    dict(planned=at("09:32:01")), dict(planned=at("09:35")), dict(received=at("09:25:16").replace(tzinfo=None)),
    dict(symbols=(T,)), dict(symbols=(S, S)),
])
def test_no_fallback_when_decision_or_timing_is_unproven(changes):
    with pytest.raises(ValueError):
        run(decision(**changes))


@pytest.mark.parametrize("changes", [
    dict(volume=999_999), dict(amount=0.), dict(amount=float("nan")), dict(upper_limit=None),
    dict(upper_limit=11.1), dict(price=10.001), dict(price=11.01), dict(received_at=None),
    dict(received_at=at("09:34")), dict(clock="09:32:58"), dict(clock="09:34:01"),
    dict(received_at=at("09:32:59")), dict(symbol=T), dict(amount=10_000_001.),
])
def test_quote_gaps_or_counter_reset_must_not_create_liquidity(changes):
    with pytest.raises(ValueError):
        run(quotes=(quote(**changes),))


@pytest.mark.parametrize("changes", [
    dict(target=99_999), dict(reference=True), dict(limit=1100), dict(limit=899),
    dict(baseline=quote(T, "09:32:04")), dict(baseline=quote(clock="09:32:01")),
    dict(baseline=quote(clock="09:32:02")), dict(baseline=quote(clock="09:32:04", received_at=at("09:32:05"))),
    dict(reference_available=at("09:31:59")), dict(reference_available=None),
])
def test_invalid_or_late_plan_is_not_an_order(changes):
    with pytest.raises(ValueError):
        run(tickets=(replace(ticket(), **changes),))


def test_no_synthetic_timestamps_for_same_second_or_missing_data():
    with pytest.raises(ValueError, match="尚不可用"):
        run(decision(symbols=(S, T)), (ticket(), ticket(T)), (quote(), quote(T)), ((S, 1010), (T, 1010)))
    with pytest.raises(ValueError, match="行情缺证"):
        run(quotes=())
    with pytest.raises(ValueError, match="持仓"):
        run(closes=())
    with pytest.raises(ValueError, match="收盘价"):
        run(closes=((S, 1101),))
    with pytest.raises(ValueError, match="持仓"):
        run(closes=((S, 1010), (S, 1010)))


def test_only_prior_available_evidence_is_visible():
    r = run(quotes=(quote(received_at=at("09:33:12")),))
    assert not read(r, "09:33:12").lots
    assert read(r, "09:33:13").lots
    assert read(r, "15:01").current is None
    assert read(r, "15:01:01").current.price_at == at("15:00")
    assert not read(r, "20:10").settled_at


def test_submit_after_plan_even_for_a_blocked_ticket():
    with pytest.raises(ValueError):
        run(decision(budget=0), (ticket(clock="09:32:02"),), (), ())


def test_two_symbols_settle_without_sharing_liquidity_or_doubling_positions():
    r = run(decision(symbols=(S, T)), (ticket(), ticket(T, "09:32:06")),
            (quote(T, volume=1_004_000), quote()), ((T, 998), (S, 1010)))
    assert r.settled.cash == 10_000_000 - 100_601 - 200_702
    assert {lot.symbol: lot.sellable for lot in r.overnight.lots.values()} == {S: 100, T: 200}
    assert r.settled.frozen_cash == 0


@pytest.mark.parametrize("changes", [
    dict(suspended=True), dict(price=11., amount=10_022_000.), dict(price=10.20, amount=10_020_400.),
])
def test_no_fill_when_halted_limit_up_or_slippage_above_limit(changes):
    r = run(quotes=(quote(**changes),), closes=())
    assert not r.settled.lots and r.settled.cash == r.settled.available_cash == 10_000_000
    assert "cancelled" in r.settled.status.values()


def test_post_submit_rejection_is_not_rewritten_as_blocked(monkeypatch):
    original = sim.PaperBroker.on_quote

    def reject(self, q, **kwargs):
        if self.pending():
            self.cancel_all(q.at, "注入成交前拒绝")
        else:
            original(self, q, **kwargs)

    monkeypatch.setattr(sim.PaperBroker, "on_quote", reject)
    with pytest.raises(ValueError, match="提交后拒单"):
        run()


def test_account_side_divergence_is_not_accepted(monkeypatch):
    original = sim.Portfolio.apply_fill

    def drift(self, fill):
        original(self, fill)
        self.cash = round(self.cash - .01, 2)

    monkeypatch.setattr(sim.Portfolio, "apply_fill", drift)
    with pytest.raises(ValueError, match="独立结算不符"):
        run()


def test_next_session_must_really_unlock_positions(monkeypatch):
    monkeypatch.setattr(sim.Portfolio, "unfreeze", lambda self: None)
    with pytest.raises(ValueError, match="次日可卖量"):
        run()


def test_same_second_cannot_use_first_orders_freeze_to_block_second():
    with pytest.raises(ValueError, match="尚不可用"):
        run(decision(symbols=(S, T), budget=500_000), (ticket(), ticket(T)))


def test_fees_count_towards_budget_even_if_gross_exactly_fits():
    r = run(decision(budget=306_000), quotes=(), closes=())
    assert "blocked" in r.settled.status.values() and not r.settled.lots
    assert not any(isinstance(e.payload, ledger.Submitted) for e in r.receipts)


def test_blocked_by_market_has_no_order_or_cash_reservation():
    t = replace(ticket(), baseline=quote(clock="09:32:03", suspended=True))
    r = run(tickets=(t,), quotes=(), closes=())
    assert [e.payload.reason for e in r.receipts if isinstance(e.payload, ledger.Blocked)] == ["停牌或涨停"]
    assert read(r, "09:33").available_cash == 10_000_000


@pytest.mark.parametrize("amount", [10_018_000., 10_022_000.])
def test_eligible_last_trade_must_fit_incremental_turnover(amount):
    with pytest.raises(ValueError, match="量额"):
        run(quotes=(quote(amount=amount),))


@pytest.mark.parametrize("fault", ["total", "extra"])
def test_open_must_reconcile_actual_account_after_unlock(monkeypatch, fault):
    original = sim.Portfolio.unfreeze

    def drift(self):
        original(self)
        if fault == "total":
            self.positions[S].total_qty += 100
        else:
            self.positions[T] = self.position(S)
            self.positions[T].symbol = T

    monkeypatch.setattr(sim.Portfolio, "unfreeze", drift)
    with pytest.raises(ValueError, match="期初"):
        run()


@pytest.mark.parametrize("amount", [10_018_000., 10_022_000.])
def test_incremental_turnover_excludes_prior_trades_even_with_wide_day_range(amount):
    baseline = quote(clock="09:32:05", volume=1_000_000, low=9., high=11.)
    with pytest.raises(ValueError, match="最新价与成交量额"):
        run(tickets=(replace(ticket(), baseline=baseline),),
            quotes=(quote(amount=amount, low=9., high=11.),))


@pytest.mark.parametrize("changes", [
    dict(high=11.), dict(low=9.), dict(volume=1_000_000, high=10.01),
    dict(volume=1_000_000, low=9.99),
])
def test_new_intraday_extremes_require_actual_incremental_volume_and_amount(changes):
    with pytest.raises(ValueError, match="量额"):
        run(quotes=(quote(**changes),))


def test_last_price_can_also_be_the_new_high():
    r = run(quotes=(quote(price=10.01, amount=10_020_000.01),))
    assert list(r.overnight.lots.values()) == [ledger.Lot(S, DAY, 100, 100)]


@pytest.mark.parametrize("baseline", [
    quote(clock="09:32:05", volume=0),
    quote(clock="09:32:05", volume=1_000_000, price=10.10, low=10.10, open=10.10),
    quote(clock="09:32:05", volume=2, price=10.10, low=9.90, open=9.90, amount=20.0),
])
def test_reference_requires_actual_prior_trades(baseline):
    with pytest.raises(ValueError, match="检查价"):
        run(tickets=(replace(ticket(), baseline=baseline),), quotes=(quote(volume=2000),))
