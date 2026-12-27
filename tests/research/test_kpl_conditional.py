"""固定入场执行实验，覆盖订单时序、分钟容量与真实引擎对账。"""

from dataclasses import replace
from datetime import date, datetime, time, timedelta

import polars as pl
import pytest

from qsys.backtest.corporate import CorporateAction
from qsys.core.trading import Side
from qsys.core.types import Symbol
from qsys.research.kpl_auction_shadow.conditional import (
    DECISIONS, Entry, History, Minute, replay,
)
from qsys.research.kpl_auction_shadow.rules import classify_sentiment

S = Symbol.parse("000823.SZ")
PREV, BUY, SELL = (date(2026, 9, d) for d in (9, 10, 11))


@pytest.fixture
def sample():
    bars = {}
    for day in (BUY, SELL):
        for t in DECISIONS:
            for delay in (0, 1):
                at = datetime.combine(day, t) + timedelta(minutes=delay)
                bars[at, S] = Minute(at, 10., 100_000.)
    return History(
        [PREV, BUY, SELL],
        pl.DataFrame([dict(dt=d, symbol=str(S), open=10., high=11., low=9.,
                           close=10., volume=1e6, amount=1e9) for d in (BUY, SELL)]),
        bars, {d: {S: (11., 9.)} for d in (BUY, SELL)},
        {BUY: [Entry(S, PREV, 1e9, datetime.combine(BUY, time(9, 25)), 2e7)]},
        {PREV: classify_sentiment(60, 10, 2)}, {}, set(),
    )


def test_next_minute_capacity_and_cash_dividend(sample):
    at = datetime.combine(BUY, time(9, 33))
    sample.minutes[at, S] = Minute(at, 10.1, 200.)
    sample.actions[SELL] = [CorporateAction(S, SELL, 0.1, 0)]
    result, orders = replay(sample, 100_000)
    buy, sell = result.fills
    assert orders[0].at.time() == time(9, 32)
    assert buy.filled_at == at and buy.price > 10.1
    assert buy.qty == 1000 < orders[0].qty
    assert result.rejects[0].qty == orders[0].qty - buy.qty
    assert sell.side == Side.SELL and sell.qty == 1000
    assert sell.filled_at == datetime.combine(SELL, time(14, 56))
    assert result.final_value == pytest.approx(100_000 + buy.cash_delta + sell.cash_delta + 100)


def test_partial_exit_preserves_remaining_position_and_peak(sample):
    for t, price, lots in [(time(9, 35), 10.8, 1e5), (time(9, 40), 10.2, 1e5),
                           (time(9, 41), 10.2, 100.), (time(9, 45), 10.2, 1e5)]:
        at = datetime.combine(SELL, t)
        sample.minutes[at, S] = Minute(at, price, lots)
    result, _ = replay(sample, 100_000)
    buy, first, last = result.fills
    assert first.qty == 500
    assert last.qty == buy.qty - first.qty == result.rejects[0].qty
    assert [f.filled_at.time() for f in (first, last)] == [time(9, 41), time(9, 46)]


@pytest.mark.parametrize("changes", [
    {"previous_amount": 0}, {"auction_amount": float("nan")}, {"previous_day": BUY},
    {"auction_at": datetime.combine(BUY, time(9, 25, 16))},
])
def test_bad_inputs_stop_performance(sample, changes):
    sample.entries[BUY][0] = replace(sample.entries[BUY][0], **changes)
    with pytest.raises(ValueError, match="成交额或竞价时点"):
        replay(sample, 100_000)


def test_late_quote_is_not_used(sample):
    at = datetime.combine(BUY, time(9, 33))
    sample.minutes[at, S] = Minute(at + timedelta(seconds=1), 10., 1e5)
    with pytest.raises(ValueError, match="分钟价量"):
        replay(sample, 100_000)


def test_no_liquidity_at_last_exit_keeps_inventory(sample):
    at = datetime.combine(SELL, time(14, 56))
    sample.minutes[at, S] = Minute(at, 10., 0.)
    result, _ = replay(sample, 100_000)
    assert len(result.fills) == 1
    assert result.rejects[0].qty == result.fills[0].qty
    assert result.equity["market_value"][-1] == result.fills[0].qty * 10


def test_suspended_candidate_is_not_bought(sample):
    sample.suspended.add((BUY, S))
    result, orders = replay(sample, 100_000)
    assert orders[0].reason == "停牌"
    assert result.final_value == 100_000 and not result.orders


def test_later_bar_cannot_resize_frozen_order(sample):
    before, decisions = replay(sample, 100_000)
    at = datetime.combine(BUY, time(9, 33))
    sample.minutes[at, S] = Minute(at, 10.6, 0.)
    after, revised = replay(sample, 100_000)
    assert decisions[0] == revised[0]
    assert before.orders[0] == after.orders[0]
    assert after.rejects[0].qty == decisions[0].qty
    assert not after.fills and after.final_value == 100_000


def test_limit_up_on_matching_minute_rejects_buy(sample):
    at = datetime.combine(BUY, time(9, 33))
    sample.minutes[at, S] = Minute(at, 11., 1e5)
    result, decisions = replay(sample, 100_000)
    assert decisions[0].qty > 0
    assert not result.fills
    assert "limit up" in result.rejects[0].reason


def test_repeated_volume_deduction_blocks_performance(sample):
    for t, price, lots in [(time(9, 35), 10.8, 1e5), (time(9, 40), 10.2, 1e5),
                           (time(9, 41), 10.2, 100.), (time(9, 45), 10.2, 1e5),
                           (time(9, 46), 10.2, 480.)]:
        at = datetime.combine(SELL, t)
        sample.minutes[at, S] = Minute(at, price, lots)
    with pytest.raises(ValueError, match="同日已成交量"):
        replay(sample, 100_000)
