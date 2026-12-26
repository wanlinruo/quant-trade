"""End-to-end BacktestEngine & PaperRuntime-style tests for KplAuctionResonanceStrategy."""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from direct_truth import auction_lots

from qsys.backtest.engine import BacktestEngine
from qsys.backtest.fees import AShareFeeModel
from qsys.backtest.slippage import FixedRateSlippage
from qsys.core.calendar import AShareCalendar
from qsys.core.portfolio import Portfolio
from qsys.core.trading import Fill, Side
from qsys.core.types import Symbol
from qsys.data.feed import Adjustment, DataFeed
from qsys.data.market_feed import IntradayQuote
from qsys.markets.ashare import ashare_pipeline
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ, append_premarket_chain, atomic_write_json, read_json_safe
from qsys.strategy.context import Context, PortfolioView
from qsys.strategy.kpl_auction_resonance import KplAuctionResonanceStrategy
from qsys.strategy.orders import OrderApi
from qsys.strategy.schedule import Schedule


class _FakeFeed(DataFeed):
    def __init__(self, frame: pl.DataFrame) -> None:
        self._frame = frame

    def get(self, symbols, start, end, *, as_of, adjustment=Adjustment.NONE) -> pl.DataFrame:
        return self._frame.filter(
            pl.col("symbol").is_in(list(symbols))
            & (pl.col("dt") >= start)
            & (pl.col("dt") <= end)
        )


def _make_snapshot(session: date) -> dict:
    return {
        "schema_version": 1,
        "session": session.isoformat(),
        "prev_day": "2026-09-10",
        "frozen_at": f"{session.isoformat()}T09:00:10+08:00",
        "sentiment": {
            "regime": "strong",
            "max_exposure": 0.90,
            "max_slots": 3,
            "per_slot_budget": 0.30,
            "n_zt": 60,
            "n_zb": 12,
            "n_dt": 3,
            "zb_rate": 0.1667,
        },
        "hot_p80_threshold": 1000.0,
        "pools": {"expanded": ["000823.SZ", "002463.SZ"], "zt_only": ["000823.SZ", "002463.SZ"]},
        "t1_hot": {"000823.SZ": 4820, "002463.SZ": 6000},
        "t1_themes_all": {"000823.SZ": [["PCB", "PCB / AI硬件"]], "002463.SZ": [["PCB", "PCB / AI硬件"]]},
        "prev_close": {"000823.SZ": 10.0, "002463.SZ": 20.0},
        "prev_amount": {"000823.SZ": 300_000_000.0, "002463.SZ": 400_000_000.0},
    }


def test_kpl_strategy_end_to_end_in_real_backtest_engine():
    """Verify real BacktestEngine: premarket checkpoints submit 0 orders, 09:32 buy, T+1 lock, Day2 E3 exit."""
    d1, d2 = date(2026, 9, 11), date(2026, 9, 14)
    cal = AShareCalendar([d1, d2])
    feed = _FakeFeed(pl.DataFrame({
        "symbol": ["000823.SZ", "000823.SZ"],
        "dt": [d1, d2],
        "open": [10.35, 10.60],
        "high": [10.60, 11.20],
        "low": [10.30, 10.40],
        "close": [10.50, 10.45],
        "volume": [100_000.0, 120_000.0],
        "amount": [300_000_000.0, 320_000_000.0],
    }))

    def intraday(session: date, at: time, symbols):
        out = {}
        for s in symbols:
            if s != "000823.SZ":
                continue
            if session == d1:
                if at == time(9, 32):
                    out[s] = IntradayQuote(10.40, 50_000)
                else:
                    out[s] = IntradayQuote(10.50, 50_000)
            else:
                if at == time(9, 35):
                    out[s] = IntradayQuote(11.15, 50_000)  # +7.2% peak
                elif at == time(9, 40):
                    out[s] = IntradayQuote(10.70, 50_000)  # drawdown > 3% -> E3 sell
                else:
                    out[s] = IntradayQuote(10.50, 50_000)
        return out

    market = SimpleNamespace(
        bind=lambda as_of: SimpleNamespace(
            session_open=lambda syms, d: {"000823.SZ": 10.35 if d == d1 else 10.60, "002463.SZ": 22.0},
            auction_volume=lambda syms, d: {"000823.SZ": 25_000, "002463.SZ": 10_000},  # 002463 yiziban >= 5M (+3)
            limit_up_price=lambda syms, d: {"000823.SZ": 11.0 if d == d1 else 11.55, "002463.SZ": 22.0},
            suspended_symbols=lambda syms, d: set(),
            intraday=lambda syms, d, at: intraday(d, at, syms),
        )
    )

    strat = KplAuctionResonanceStrategy(
        backtest_snapshot_provider=lambda d: _make_snapshot(d) if d == d1 else None,
        backtest_micro_provider=lambda d, syms: {"000823.SZ": (10.15, 10.32)},
    )
    def engine_intraday(session: date, at: time, symbols):
        out = {}
        for s in symbols:
            if str(s) != "000823.SZ":
                continue
            if session == d1:
                out[s] = (10.40 if at == time(9, 32) else 10.50, 50_000)
            else:
                if at == time(9, 35):
                    out[s] = (11.15, 50_000)
                elif at == time(9, 40):
                    out[s] = (10.70, 50_000)
                else:
                    out[s] = (10.50, 50_000)
        return out

    sym_obj = Symbol.parse("000823.SZ")
    engine = BacktestEngine(
        strat,
        opening_volume=auction_lots,
        feed=feed,
        calendar=cal,
        universe=[sym_obj],
        initial_cash=1_000_000.0,
        pipeline=ashare_pipeline(),
        fees=AShareFeeModel(),
        slippage=FixedRateSlippage(0.001),
        price_limits=lambda s, e: {
            d1: {sym_obj: (11.0, 9.0)},
            d2: {sym_obj: (11.55, 9.45)},
        },
        intraday=engine_intraday,
        market=market,
    )
    result = engine.run(d1, d2)

    buys = [f for f in result.fills if f.side == Side.BUY]
    sells = [f for f in result.fills if f.side == Side.SELL]
    assert len(buys) == 1 and buys[0].filled_at.date() == d1
    assert len(sells) == 1 and sells[0].filled_at.date() == d2
    assert sells[0].filled_at.time() == time(9, 40)


def test_live_mode_quote_latest_degraded_and_pending_exit_dedup(tmp_path: Path):
    shadow_root = tmp_path / "shadow"
    d1, d2 = date(2026, 9, 11), date(2026, 9, 14)
    snap = _make_snapshot(d1)
    atomic_write_json(shadow_root, "snapshots/premarket_20260911.json", snap)
    append_premarket_chain(
        shadow_root, session=d1, frozen_at=datetime(2026, 9, 11, 9, 0, 10, tzinfo=BJ_TZ), snapshot_payload=snap
    )

    fake_quote = SimpleNamespace(open=10.35, price=10.35, bid1=10.20, bid1_volume=5000, amount=24_000_000.0, prev_close=10.0)
    yz_quote = SimpleNamespace(open=22.0, price=22.0, bid1=22.0, bid1_volume=9000, amount=12_000_000.0, prev_close=20.0)
    owner = SimpleNamespace(get=lambda syms: {"000823.SZ": fake_quote, "002463.SZ": yz_quote})
    bound_market = SimpleNamespace(
        _owner=owner,
        limit_up_price=lambda syms, d: {"000823.SZ": 11.0, "002463.SZ": 22.0},
        intraday=lambda syms, d, at: {"000823.SZ": IntradayQuote(10.45, 10_000)},
        suspended_symbols=lambda syms, d: set(),
    )

    # quote_latest returns stale -> must explicitly mark degraded_pool_only
    strat = KplAuctionResonanceStrategy(
        shadow_root=shadow_root,
        quote_latest_reader=lambda d: ({}, None),
    )
    clock = SimpleNamespace(now=datetime(2026, 9, 11, 9, 15))
    portfolio = Portfolio(1_000_000.0)
    state: dict = {}
    sched = Schedule()

    def make_ctx(dt: datetime):
        clock.now = dt
        pv = PortfolioView.of(portfolio, {Symbol.parse("000823.SZ"): 10.4})
        api = OrderApi(pv, {Symbol.parse("000823.SZ"): 10.4})
        return Context(
            clock, None, pv, api, params={}, state=state,
            market=SimpleNamespace(bind=lambda as_of: bound_market), schedule=sched,
        ), api

    ctx0, _ = make_ctx(datetime(2026, 9, 11, 9, 0))
    strat.on_init(ctx0)
    ctx1, _ = make_ctx(datetime(2026, 9, 11, 9, 15))
    strat.on_session_start(ctx1)

    for at in (time(9, 20, 15), time(9, 24, 0), time(9, 25, 15)):
        c, api = make_ctx(datetime.combine(d1, at))
        strat.on_checkpoint(c, at)
        assert api.drain() == ()  # Premarket checkpoints NEVER submit orders

    live_doc = read_json_safe(shadow_root, "live/intraday_20260911.json")
    assert live_doc is not None
    assert live_doc["degraded"] is True
    assert live_doc["theme_source"] == "degraded_pool_only"
    assert [x["symbol"] for x in live_doc["selected"]] == ["000823.SZ"]

    # Simulate Day 2 holding with peak_ret=0.08 -> check two consecutive checkpoints only emit ONE sell order
    sym = Symbol.parse("000823.SZ")
    portfolio.apply_fill(Fill("ord-1", sym, Side.BUY, 1000, 10.0, 0.0, datetime.combine(d1, time(9, 32))))
    portfolio.unfreeze()
    state["buy_dates"] = {"000823.SZ": d1.isoformat()}
    state["peak_rets"] = {"000823.SZ": 0.08}
    state["pending_exit_symbols"] = []

    c_sell1, api1 = make_ctx(datetime.combine(d2, time(9, 40)))
    strat.on_checkpoint(c_sell1, time(9, 40))
    orders1 = api1.drain()
    assert len(orders1) == 1 and orders1[0].side == Side.SELL

    c_sell2, api2 = make_ctx(datetime.combine(d2, time(9, 45)))
    strat.on_checkpoint(c_sell2, time(9, 45))
    assert api2.drain() == ()  # Deduplicated by pending_exit_symbols
