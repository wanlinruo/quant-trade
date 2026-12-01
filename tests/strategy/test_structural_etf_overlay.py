"""Unit tests for 3-tier StructuralEtfOverlayStrategy and ETF/Repo fee model."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl

from qsys.backtest.fees import AShareFeeModel, is_etf_symbol, is_repo_symbol
from qsys.core.trading import Fill, OrderType, Side
from qsys.core.types import Symbol
from qsys.data.etf_daily import EtfDailyStore
from qsys.strategy.structural_etf_overlay import (
    REPO_AT,
    ROUTE_A_AT,
    RepoConfig,
    RouteAConfig,
    StructuralEtfOverlayStrategy,
)


class _DummyBaseStrategy:
    def __init__(self) -> None:
        self.events: list[str] = []

    def on_init(self, ctx) -> None:
        self.events.append("init")
        ctx.schedule.auction("09:25:10")
        ctx.schedule.checkpoint("11:25", "14:25", "14:50")

    def on_auction(self, ctx) -> None:
        self.events.append("auction")

    def on_checkpoint(self, ctx, at: time) -> None:
        self.events.append(f"cp:{at:%H:%M}")

    def on_fill(self, ctx, fill: Fill) -> None:
        self.events.append(f"fill:{fill.symbol}")


@dataclass
class _Quote:
    price: float
    volume: float
    amount: float = 0.0


@dataclass
class _Pos:
    available_qty: int = 0


class _FakeCtx:
    def __init__(self, dt: date, cash: float = 100_000.0, total_value: float = 100_000.0) -> None:
        from qsys.strategy.schedule import Schedule

        self.schedule = Schedule()
        self.state: dict = {}
        self.now = datetime.combine(dt, time(14, 50))
        self.calendar = None
        self.portfolio_positions: dict[str, int] = {}
        self.cash = cash
        self.total_value = total_value
        self.submitted: list[tuple[str, Side, int, OrderType]] = []
        self.notes: list[str] = []
        self.quotes: dict[str, _Quote] = {}

        outer = self
        self.portfolio = type(
            "Portfolio",
            (),
            {
                "cash": property(lambda _s: outer.cash),
                "total_value": property(lambda _s: outer.total_value),
                "position": lambda _s, sym: _Pos(outer.portfolio_positions.get(str(sym), 0)),
            },
        )()
        self.order = type(
            "OrderApi",
            (),
            {
                "submit": lambda _s, sym, side, qty, order_type=OrderType.MARKET: outer.submitted.append(
                    (str(sym), side, int(qty), order_type)
                )
            },
        )()
        self.market = type(
            "Market",
            (),
            {"intraday": lambda _s, syms, _d, _at: {s: outer.quotes[s] for s in syms if s in outer.quotes}},
        )()

    def report(self, *, note: str = "") -> None:
        self.notes.append(note)


def _write_etf_parquet(path: Path) -> None:
    rows = []
    d0 = date(2026, 10, 1)
    for sym in ("510500.SH", "510300.SH"):
        for i in range(25):
            dt = d0 + timedelta(days=i)
            rows.append(
                {
                    "symbol": sym,
                    "dt": dt,
                    "close": 5.0,
                    "adj_close": 5.0,
                    "amount": 1_000_000_000.0,
                }
            )
    pl.DataFrame(rows).write_parquet(path)


def test_fee_model_exempts_etf_stamp_duty_and_prices_repo() -> None:
    model = AShareFeeModel(commission_rate=0.000075, min_commission=5.0)
    assert is_etf_symbol("510500.SH")
    assert is_etf_symbol("159915.SZ")
    assert not is_etf_symbol("600519.SH")
    assert is_repo_symbol("204001.SH")

    # Stock sell pays 0.05% stamp duty (50 yuan on 100k)
    stock_sell = model.fee_for(Side.SELL, 100_000.0, symbol="600519.SH")
    etf_sell = model.fee_for(Side.SELL, 100_000.0, symbol="510500.SH")
    assert abs((stock_sell - etf_sell) - 50.0) < 1e-6
    # Default symbol=None preserves legacy stock behavior
    assert model.fee_for(Side.SELL, 100_000.0) == stock_sell
    # 1-day repo pays 0.001% (1 yuan on 100k)
    assert model.fee_for(Side.SELL, 100_000.0, symbol="204001.SH") == 1.0


def test_disabled_overlay_is_identical_to_base_v12(tmp_path: Path) -> None:
    base = _DummyBaseStrategy()
    strat = StructuralEtfOverlayStrategy(
        base,  # type: ignore[arg-type]
        route_a=RouteAConfig(enabled=False, etf_parquet=tmp_path / "missing.parquet"),
        repo=RepoConfig(enabled=False),
    )
    ctx = _FakeCtx(date(2026, 11, 27))
    strat.on_init(ctx)
    strat.on_auction(ctx)
    strat.on_checkpoint(ctx, ROUTE_A_AT)
    assert base.events == ["init", "auction", "cp:14:50"]
    assert ctx.submitted == []
    assert REPO_AT not in ctx.schedule.checkpoints


def test_dual_route_a_entry_priority_liquidation_and_layer3_repo(tmp_path: Path) -> None:
    pq = tmp_path / "etf.parquet"
    _write_etf_parquet(pq)
    base = _DummyBaseStrategy()
    strat = StructuralEtfOverlayStrategy(
        base,  # type: ignore[arg-type]
        route_a=RouteAConfig(enabled=True, symbols=("510500.SH", "510300.SH"), max_cap=0.80, hold_days=5, etf_parquet=pq),
        repo=RepoConfig(enabled=True),
        etf_store=EtfDailyStore(pq),
    )

    # Day 1 (2026-11-27): both 510500 and 510300 surge +4% with 1.5x volume -> buy 40% each
    ctx = _FakeCtx(date(2026, 11, 27), cash=100_000.0, total_value=100_000.0)
    strat.on_init(ctx)
    assert REPO_AT in ctx.schedule.checkpoints
    ctx.quotes = {
        "510500.SH": _Quote(price=5.20, volume=10_000, amount=1_500_000_000.0),
        "510300.SH": _Quote(price=5.20, volume=10_000, amount=1_500_000_000.0),
    }
    strat.on_checkpoint(ctx, ROUTE_A_AT)
    assert len(ctx.submitted) == 2
    assert {s for s, side, _, _ in ctx.submitted if side is Side.BUY} == {"510500.SH", "510300.SH"}

    # Simulate fills on Day 1
    for sym, _, qty, _ in ctx.submitted:
        strat.on_fill(ctx, Fill(order_id="o", symbol=Symbol.parse(sym), side=Side.BUY, qty=qty, price=5.20, fee=5.0, filled_at=datetime(2026, 11, 27, 14, 50)))
        ctx.portfolio_positions[sym] = qty
    ctx.cash = 20_000.0
    ctx.submitted.clear()

    # Layer 3 at 14:55 parks idle cash (20,000 - 500 reserve -> 19,000)
    strat.on_checkpoint(ctx, REPO_AT)
    assert ctx.state["repo_parked"][-1]["amount"] == 19_000.0

    # Day 2 (2026-11-30) morning 09:25: cash is 20,000 (< 50% equity) -> pre-liquidate unlocked ETF for V1.2
    ctx.now = datetime(2026, 11, 30, 9, 25, 10)
    strat.on_auction(ctx)
    assert len(ctx.submitted) == 2
    assert all(side is Side.SELL for _, side, _, _ in ctx.submitted)


def test_route_a_fails_closed_when_etf_baseline_is_stale(tmp_path: Path):
    from qsys.core.calendar import AShareCalendar

    pq = tmp_path / "etf.parquet"
    _write_etf_parquet(pq)  # latest dt in parquet is 2026-11-26
    base = _DummyBaseStrategy()
    strat = StructuralEtfOverlayStrategy(
        base,  # type: ignore[arg-type]
        route_a=RouteAConfig(enabled=True, symbols=("510500.SH",), max_cap=0.80, hold_days=5, etf_parquet=pq),
        repo=RepoConfig(enabled=False),
        etf_store=EtfDailyStore(pq),
    )
    # On 2026-11-30, expected_prev_session is 2026-11-27, but parquet only has up to 2026-11-26 -> stale!
    ctx = _FakeCtx(date(2026, 11, 30), cash=100_000.0, total_value=100_000.0)
    ctx.calendar = AShareCalendar([date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)])
    strat.on_init(ctx)
    ctx.quotes = {"510500.SH": _Quote(price=5.20, volume=10_000, amount=1_500_000_000.0)}
    strat.on_checkpoint(ctx, ROUTE_A_AT)
    assert ctx.submitted == []
    assert any("基线缺失或过期" in note for note in ctx.notes)


def test_preliquidate_skips_when_v12_has_no_picks_and_runs_when_v12_has_picks(tmp_path: Path):
    pq = tmp_path / "etf.parquet"
    _write_etf_parquet(pq)

    class _SelectableBase(_DummyBaseStrategy):
        def __init__(self, picks):
            super().__init__()
            self._picks = picks
            self.seen_cash = None
            self.select_calls = 0
            outer = self
            self._selection = type(
                "Sel", (),
                {"select": lambda _s, today, prev: (setattr(outer, "select_calls", outer.select_calls + 1), outer._picks)[1]},
            )()

        def _resolve_previous(self, ctx, today):
            return date(2026, 11, 27), None

        def on_auction(self, ctx):
            self.seen_cash = ctx.portfolio.cash
            self._selection.select(ctx.now.date(), date(2026, 11, 27))

    # Case 1: V1.2 has NO picks -> MUST NOT sell unlocked ETF even when cash is only 15% equity!
    base_no_picks = _SelectableBase(picks=[])
    strat1 = StructuralEtfOverlayStrategy(
        base_no_picks,  # type: ignore[arg-type]
        route_a=RouteAConfig(enabled=True, symbols=("510500.SH",), etf_parquet=pq),
        etf_store=EtfDailyStore(pq),
    )
    ctx1 = _FakeCtx(date(2026, 11, 30), cash=15_000.0, total_value=100_000.0)
    ctx1.now = datetime(2026, 11, 30, 9, 25, 10)
    ctx1.state["etf_lots"] = {"510500.SH": {"qty": 16_000, "entry_date": "2026-11-27", "days_held": 0}}
    ctx1.portfolio_positions["510500.SH"] = 16_000
    strat1.on_auction(ctx1)
    assert ctx1.submitted == []
    assert base_no_picks.select_calls == 1  # Cached, not called twice!

    # Case 2: V1.2 HAS picks -> MUST sell unlocked ETF and project proceeds into base's cash!
    base_with_picks = _SelectableBase(picks=[object()])
    strat2 = StructuralEtfOverlayStrategy(
        base_with_picks,  # type: ignore[arg-type]
        route_a=RouteAConfig(enabled=True, symbols=("510500.SH",), etf_parquet=pq),
        etf_store=EtfDailyStore(pq),
    )
    ctx2 = _FakeCtx(date(2026, 11, 30), cash=15_000.0, total_value=100_000.0)
    ctx2.now = datetime(2026, 11, 30, 9, 25, 10)
    ctx2.state["etf_lots"] = {"510500.SH": {"qty": 16_000, "entry_date": "2026-11-27", "days_held": 0}}
    ctx2.portfolio_positions["510500.SH"] = 16_000
    strat2.on_auction(ctx2)
    assert len(ctx2.submitted) == 1
    assert ctx2.submitted[0][0] == "510500.SH" and ctx2.submitted[0][1] is Side.SELL
    assert base_with_picks.seen_cash > 90_000.0  # 15k + ~80k projected ETF proceeds
    assert base_with_picks.select_calls == 1


def test_route_a_skips_dust_order_below_min_order_notional(tmp_path: Path):
    pq = tmp_path / "etf.parquet"
    _write_etf_parquet(pq)
    strat = StructuralEtfOverlayStrategy(
        _DummyBaseStrategy(),  # type: ignore[arg-type]
        route_a=RouteAConfig(enabled=True, symbols=("510500.SH",), min_order_notional=5000.0, etf_parquet=pq),
        etf_store=EtfDailyStore(pq),
    )
    ctx = _FakeCtx(date(2026, 11, 27), cash=1_800.0, total_value=100_000.0)
    strat.on_init(ctx)
    ctx.quotes = {"510500.SH": _Quote(price=5.20, volume=10_000, amount=1_500_000_000.0)}
    strat.on_checkpoint(ctx, ROUTE_A_AT)
    assert ctx.submitted == []
