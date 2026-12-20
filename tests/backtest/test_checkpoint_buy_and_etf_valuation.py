"""TDD tests for BacktestEngine checkpoint BUY, on_fill callback, and extra-symbol (ETF) EOD valuation."""

from __future__ import annotations

from datetime import date, datetime, time

import polars as pl
import pytest

from direct_truth import auction_lots

from qsys.backtest.engine import BacktestEngine
from qsys.backtest.fees import AShareFeeModel
from qsys.backtest.slippage import FixedRateSlippage
from qsys.markets.ashare import ashare_pipeline
from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Fill, OrderType, Side
from qsys.core.types import Symbol
from qsys.data.feed import Adjustment, DataFeed
from qsys.strategy.base import Strategy


class _FakeFeed(DataFeed):
    def __init__(self, frame: pl.DataFrame) -> None:
        self._frame = frame

    def get(self, symbols, start, end, *, as_of, adjustment=Adjustment.NONE) -> pl.DataFrame:
        return self._frame.filter(
            pl.col("symbol").is_in(list(symbols))
            & (pl.col("dt") >= start)
            & (pl.col("dt") <= end)
        )


class _CheckpointEtfStrategy(Strategy):
    """Buys an ETF (outside stock universe) at 14:50 on day 1, pre-liquidates at 09:25 on day 2."""

    def __init__(self) -> None:
        self.fills: list[Fill] = []

    def on_init(self, ctx) -> None:
        ctx.schedule.auction(time(9, 25))
        ctx.schedule.checkpoint(time(14, 50))

    def on_auction(self, ctx) -> None:
        etf = Symbol.parse("510500.SH")
        pos = ctx.portfolio.position(etf)
        if pos.available_qty > 0:
            ctx.order.submit(etf, Side.SELL, pos.available_qty, order_type=OrderType.MARKET)

    def on_checkpoint(self, ctx, at: time) -> None:
        if at == time(14, 50) and ctx.now.date() == date(2026, 11, 27):
            ctx.order.submit(Symbol.parse("510500.SH"), Side.BUY, 1000, order_type=OrderType.MARKET)

    def on_fill(self, ctx, fill: Fill) -> None:
        self.fills.append(fill)


def test_engine_supports_checkpoint_buy_on_fill_and_extra_symbol_valuation():
    d1, d2 = date(2026, 11, 27), date(2026, 11, 30)
    cal = AShareCalendar([d1, d2])
    feed = _FakeFeed(pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ", "510500.SH", "510500.SH"],
        "dt": [d1, d2, d1, d2],
        "open": [10.0, 10.0, 5.91, 6.41],
        "high": [10.1, 10.1, 6.42, 6.63],
        "low": [9.9, 9.9, 5.90, 6.33],
        "close": [10.0, 10.0, 6.404, 6.595],
        "volume": [100_000.0, 100_000.0, 2_000_000.0, 2_000_000.0],
        "amount": [1_000_000.0, 1_000_000.0, 12_800_000.0, 13_190_000.0],
    }))

    def intraday(session: date, at: time, symbols):
        out = {}
        for s in symbols:
            if str(s) == "510500.SH" and session == d1 and at == time(14, 50):
                out[s] = (6.40, 50_000)
        return out

    strat = _CheckpointEtfStrategy()
    # Note: universe only has stock 000001.SZ; 510500.SH is NOT in universe!
    etf_sym = Symbol.parse("510500.SH")
    result = BacktestEngine(
        strat, opening_volume=auction_lots, feed=feed, calendar=cal, universe=[Symbol.parse("000001.SZ")],
        initial_cash=100_000.0, pipeline=ashare_pipeline(),
        fees=AShareFeeModel(), slippage=FixedRateSlippage(0.0005),
        price_limits=lambda s, e: {
            d1: {etf_sym: (6.477, 5.299)},
            d2: {etf_sym: (7.044, 5.764)},
        },
        intraday=intraday,
    ).run(d1, d2)

    assert len(result.rejects) == 0, f"Unexpected rejects: {result.rejects}"
    assert len(result.fills) == 2
    assert result.fills[0].side is Side.BUY
    assert str(result.fills[0].symbol) == "510500.SH"
    assert result.fills[1].side is Side.SELL
    assert str(result.fills[1].symbol) == "510500.SH"
    # Strategy on_fill MUST have been called for the checkpoint BUY fill too!
    assert len(strat.fills) == 2
    # ETF SELL MUST be exempt from A-share 0.05% stamp duty (only commission + transfer fee)!
    sell_fill = result.fills[1]
    sell_gross = sell_fill.price * sell_fill.qty
    expected_etf_sell_fee = max(sell_gross * 0.0003, 5.0) + sell_gross * 0.00001
    assert sell_fill.fee == pytest.approx(expected_etf_sell_fee, abs=0.02)
    # Day 1 EOD valuation MUST mark 510500.SH at daily close (6.404 * 1000 = 6404), NOT 0!
    eq_d1 = result.equity.filter(pl.col("dt") == d1).row(0, named=True)
    assert eq_d1["market_value"] == pytest.approx(6404.0, abs=1.0)
    assert eq_d1["total_value"] > 99_500.0


def test_auction_settles_sell_proceeds_before_matching_buy():
    """Selling unlocked ETF and buying stock in the same on_auction settles sell cash first."""
    d1, d2 = date(2026, 11, 27), date(2026, 11, 30)
    cal = AShareCalendar([d1, d2])
    etf_sym = Symbol.parse("510500.SH")
    stk_sym = Symbol.parse("000001.SZ")
    feed = _FakeFeed(pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ", "510500.SH", "510500.SH"],
        "dt": [d1, d2, d1, d2],
        "open": [10.0, 10.0, 6.0, 6.0],
        "high": [10.5, 10.5, 6.1, 6.1],
        "low": [9.5, 9.5, 5.9, 5.9],
        "close": [10.0, 10.0, 6.0, 6.0],
        "volume": [100_000.0, 100_000.0, 2_000_000.0, 2_000_000.0],
        "amount": [1_000_000.0, 1_000_000.0, 12_000_000.0, 12_000_000.0],
    }))

    class _RotateStrategy(Strategy):
        def on_init(self, ctx) -> None:
            ctx.schedule.auction(time(9, 25))
            ctx.schedule.checkpoint(time(14, 50))

        def on_checkpoint(self, ctx, at: time) -> None:
            if ctx.now.date() == d1 and at == time(14, 50):
                # Spend 90,000 of 100,000 cash on ETF -> only ~10,000 cash left
                ctx.order.submit(etf_sym, Side.BUY, 15_000, order_type=OrderType.MARKET)

        def on_auction(self, ctx) -> None:
            if ctx.now.date() == d2:
                # Sell ETF (~90k) and buy 50,000 worth of stock in the SAME on_auction
                ctx.order.submit(etf_sym, Side.SELL, 15_000, order_type=OrderType.MARKET)
                ctx.order.submit(stk_sym, Side.BUY, 5_000, order_type=OrderType.MARKET)

    result = BacktestEngine(
        _RotateStrategy(), opening_volume=auction_lots, feed=feed, calendar=cal, universe=[stk_sym],
        initial_cash=100_000.0, pipeline=ashare_pipeline(),
        fees=AShareFeeModel(), slippage=FixedRateSlippage(0.0005),
        price_limits=lambda s, e: {
            d1: {etf_sym: (6.6, 5.4), stk_sym: (11.0, 9.0)},
            d2: {etf_sym: (6.6, 5.4), stk_sym: (11.0, 9.0)},
        },
        intraday=lambda session, at, syms: {etf_sym: (6.0, 100_000)} if session == d1 and at == time(14, 50) else {},
    ).run(d1, d2)

    assert len(result.rejects) == 0, f"Unexpected rejects: {result.rejects}"
    stk_buys = [f for f in result.fills if f.symbol == stk_sym and f.side is Side.BUY]
    assert len(stk_buys) == 1
    assert stk_buys[0].qty == 5_000  # Full 50,000 buy funded by same-auction ETF sell proceeds!
