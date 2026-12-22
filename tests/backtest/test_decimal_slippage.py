"""新版工作台价格精度与原口径隔离。"""
from dataclasses import replace
from datetime import time

import pytest

from qsys.backtest.entry_fill import EntryFill, EntryFillMode, MinuteBar, decide
from qsys.backtest.runner import cost_model
from qsys.backtest.slippage import DecimalRateSlippage, FixedRateSlippage
from qsys.core.portfolio import Portfolio
from qsys.core.trading import OrderType, Side
from tests.backtest.test_engine import BuyFirstBar, SESSIONS, engine
from tests.backtest.test_sim_broker import broker, order, snapshot


@pytest.mark.parametrize("price,buy,sell", [
    (29.99, 30.00, 29.98),
    (30.00, 30.02, 29.99),
    (30.01, 30.03, 29.99),
    (10.00, 10.01, 10.00),
    (0.01, 0.01, 0.01),
])
def test_direction_and_half_cent(price, buy, sell):
    model = DecimalRateSlippage(.0005)
    assert model.adjust(Side.BUY, price) == buy
    assert model.adjust(Side.SELL, price) == sell


def test_cost_profiles_do_not_switch_paper_or_research(monkeypatch):
    monkeypatch.setenv("QSYS_WORKBENCH_DECIMAL_SLIPPAGE", "1")
    for jq, rate in [(False, .0005), (True, .00123)]:
        fees, legacy, label = cost_model(jq)
        new_fees, exact, new_label = cost_model(jq, decimal_slippage=True)
        assert isinstance(legacy, FixedRateSlippage)
        assert fees == new_fees and label == new_label
        assert exact.identity() == {"slippage_version": "fixed-rate-decimal-v2", "slippage_rate": rate}
        assert exact.adjust(Side.BUY, 500.) == (500.62 if jq else 500.25)
    assert cost_model(False)[1].adjust(Side.BUY, 30.) == 30.01
    assert DecimalRateSlippage(2.).adjust(Side.SELL, 10.) == .01
    with pytest.raises(ValueError):
        DecimalRateSlippage(-.1)


def test_decimal_rounding_precedes_stress_and_limit():
    rule = EntryFill(EntryFillMode.CONTINUOUS, minute_at=time(9, 32), price_stress=.001)
    limit = replace(order(Side.BUY, 100), order_type=OrderType.LIMIT, limit_price=30.04)
    result = decide(rule, limit, 20., MinuteBar(30., 29.), DecimalRateSlippage(.0005))
    assert result.before_limit == 30.05
    assert result.price == 30.04


def test_cent_boundary_can_exhaust_cash():
    fees, old, _ = cost_model(False)
    legacy = broker(Portfolio(1005.01), fees=fees, slippage=old)
    exact = broker(Portfolio(1005.01), fees=fees, slippage=DecimalRateSlippage(.0005))
    for b in (legacy, exact):
        b.submit(order(Side.BUY, 100))
        b.on_market_data(snapshot(10.))
    assert legacy.poll_fills()[0].cash_delta == -1005.01
    assert not exact.poll_fills()
    assert "cash" in exact.poll_rejects()[0].reason


def test_only_new_model_adds_version_and_rate_to_run_id():
    def identity(model):
        return engine(BuyFirstBar(), slippage=model).run(SESSIONS[0], SESSIONS[-1]).run_id

    assert identity(FixedRateSlippage(.0005)) == "e08686634462e987"
    assert len({identity(DecimalRateSlippage(.0005)), identity(DecimalRateSlippage(.00123)),
                identity(FixedRateSlippage(.0005))}) == 3


def test_strategy_decimal_context_cannot_change_execution():
    from decimal import ROUND_DOWN, localcontext

    with localcontext() as context:
        context.prec = 4
        context.rounding = ROUND_DOWN
        assert DecimalRateSlippage(.0005).adjust(Side.BUY, 30.) == 30.02
        assert context.prec == 4 and context.rounding == ROUND_DOWN


def test_strategy_default_traps_do_not_prevent_half_cent_rounding(monkeypatch):
    from decimal import DefaultContext, Inexact

    monkeypatch.setitem(DefaultContext.traps, Inexact, True)
    monkeypatch.setattr(DefaultContext, "Emax", 1)
    assert DecimalRateSlippage(.0005).adjust(Side.BUY, 30.) == 30.02
    assert DecimalRateSlippage(.0005).adjust(Side.BUY, 100.) == 100.05
