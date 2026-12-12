"""Unit tests for Stage 4 (#819) differentiated exits, PIT dynamic sizing & paired MBB."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import json
from pathlib import Path

import polars as pl
import pytest

from qsys.backtest.fees import (
    ACCOUNT_COMMISSION_RATE,
    ACCOUNT_MIN_COMMISSION,
    AShareFeeModel,
)
from qsys.core.trading import Side
from qsys.research.limit_up_v2.outcomes import ARENA_EXIT_POLICIES
from qsys.research.limit_up_v2.stage4_exit import (
    CONTINUOUS_GRID_TO_1425,
    Stage4ExitConfig,
    VALID_STAGE4_EXIT_POLICIES,
    next_trading_minute,
    preload_stage4_inputs,
    simulate_stage4_lot_exit,
)
from qsys.research.limit_up_v2.stage4_portfolio import (
    DynamicSizingConfig,
    compute_pit_target_weight,
    paired_block_bootstrap_comparison,
    simulate_stage4_portfolio,
)


def _write_yearly(root: Path, table: str, frame: pl.DataFrame) -> None:
    folder = root / table / "year=2025"
    folder.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(folder / "part.parquet")


def _write_minutes(root: Path, day: date, rows: list[dict[str, object]]) -> None:
    folder = root / "bar_minute_1m" / f"year={day.year}" / f"date={day:%Y%m%d}"
    folder.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(folder / "part.parquet")


def _bar(
    sym: str,
    day: date,
    vis_t: time,
    *,
    o: float,
    h: float,
    l: float,
    c: float,
    vol_lots: float = 10.0,
    amount: float | None = None,
    left_label: bool = False,
) -> dict[str, object]:
    vis = datetime.combine(day, vis_t)
    ts = (vis - timedelta(minutes=1)) if left_label else vis
    amt = (c * vol_lots * 100.0) if amount is None else amount
    return {
        "symbol": sym,
        "ts": ts,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": vol_lots,
        "amount": amt,
        "visible_at": vis,
    }


def _build_wh(
    root: Path,
    *,
    sessions: list[date],
    daily_rows: list[dict[str, object]],
    limit_rows: list[dict[str, object]],
    ca_rows: list[dict[str, object]] | None = None,
) -> None:
    _write_yearly(root, "market_regime", pl.DataFrame({"dt": sessions, "limit_up_count": [30] * len(sessions)}))
    _write_yearly(
        root,
        "trading_calendar",
        pl.DataFrame({"exchange": ["SSE"] * len(sessions), "dt": sessions, "is_open": [True] * len(sessions)}),
    )
    _write_yearly(
        root,
        "bar_daily",
        pl.DataFrame(
            daily_rows,
            schema_overrides={
                "dt": pl.Date, "symbol": pl.String,
                "open": pl.Float64, "high": pl.Float64,
                "low": pl.Float64, "close": pl.Float64, "pre_close": pl.Float64,
            },
        ),
    )
    daily_pre = {(r["dt"], r["symbol"]): r.get("pre_close") for r in daily_rows}
    _write_yearly(
        root,
        "price_limit_daily",
        pl.DataFrame([{"pre_close": daily_pre.get((r["dt"], r["symbol"])), **r} for r in limit_rows]),
    )
    _write_yearly(
        root,
        "security_status_daily",
        pl.DataFrame([
            {"dt": r["dt"], "symbol": r["symbol"], "is_suspended": False, "is_delisting": False}
            for r in limit_rows
        ]),
    )
    _write_yearly(
        root,
        "daily_flags",
        pl.DataFrame([{"dt": r["dt"], "symbol": r["symbol"], "is_st": False} for r in limit_rows]),
    )
    ca_dir = root / "corporate_actions"
    ca_dir.mkdir(parents=True, exist_ok=True)
    if ca_rows:
        pl.DataFrame(ca_rows).write_parquet(ca_dir / "part.parquet")
    else:
        pl.DataFrame(
            schema={
                "symbol": pl.String, "ex_date": pl.Date,
                "cash_per_share": pl.Float64, "stock_per_share": pl.Float64,
                "rights_per_share": pl.Float64,
            }
        ).write_parquet(ca_dir / "part.parquet")


def test_case1_b1_same_day_1126_sell_does_not_fund_same_day_0930_entry_or_dd(tmp_path: Path) -> None:
    """Case 1 (B1): Old position sold at 11:26 on Day 2 must NOT release cash/exposure
    or update PIT realized DD before Day 2 09:30 opening entries."""
    d0, d1, d2, d3 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5), date(2025, 3, 6)
    s1, s2 = "600001.SH", "600002.SH"
    _build_wh(
        tmp_path,
        sessions=[d1, d2, d3],
        daily_rows=[
            {"dt": d1, "symbol": s1, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": s1, "open": 10.2, "high": 10.6, "low": 10.1, "close": 10.4, "pre_close": 10.0},
            {"dt": d2, "symbol": s2, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d3, "symbol": s2, "open": 10.3, "high": 10.6, "low": 10.2, "close": 10.5, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": s1, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": s1, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d2, "symbol": s2, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d3, "symbol": s2, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(tmp_path, d1, [_bar(s1, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    _write_minutes(
        tmp_path,
        d2,
        [
            _bar(s1, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            _bar(s1, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4),
            _bar(s2, d2, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0),
        ],
    )
    _write_minutes(
        tmp_path,
        d3,
        [
            _bar(s2, d3, time(11, 25), o=10.4, h=10.5, l=10.3, c=10.4),
            _bar(s2, d3, time(11, 26), o=10.35, h=10.4, l=10.3, c=10.35),
        ],
    )
    cands = pl.DataFrame({
        "prediction_date": [d0, d1],
        "target_session": [d1, d2],
        "symbol": [s1, s2],
        "utility": [0.05, 0.05],
        "sentiment_regime": ["neutral", "neutral"],
        "outcome_filled": [True, True],
        "outcome_entry_price": [10.0, 10.0],
    })
    inputs = preload_stage4_inputs(tmp_path, cands)
    # Initial capital 10,000 and base_weight=1.0: Day 1 invests ~9,000 in s1 (900 shares).
    # On Day 2 09:30, s1 has NOT yet sold (it sells at 11:26), so s2 MUST be rejected for insufficient cash/exposure.
    res = simulate_stage4_portfolio(
        cands,
        inputs,
        [d1, d2, d3],
        exit_config=Stage4ExitConfig(exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0),
        sizing_config=DynamicSizingConfig(
            sizing_policy="equal_weight_10pct",
            base_weight=0.95,
            max_single_weight=0.95,
            min_single_weight=0.20,
            max_total_exposure=1.0,
        ),
        initial_capital=10_000.0,
    )
    assert res.counters["filled_entries"] == 1
    assert res.counters["rejected_capital_or_exposure"] == 1
    assert res.lot_results[0].symbol == s1
    assert res.lot_results[0].fills[0].cash_available_session == d3
    # #819 B-02: Day 1 close NAV must NOT include Day 2 future sell proceeds!
    # Day 1 committed = 900*10 + fee(9000) = 9005.09; close MTM = 900*10 = 9000 -> NAV = 9994.91
    fee_m = AShareFeeModel(commission_rate=ACCOUNT_COMMISSION_RATE, min_commission=ACCOUNT_MIN_COMMISSION)
    expected_d1_nav = 10_000.0 - fee_m.fee_for(Side.BUY, 9000.0)
    assert res.daily_nav[0] == pytest.approx(expected_d1_nav, rel=1e-9)


def test_case2_b2_h1_partial_1126_sell_then_overnight_corporate_action_and_segmented_mae(
    tmp_path: Path,
) -> None:
    """Case 2 (B2/H1): 11:26 sells half (200 of 400 shares), remainder reseals overnight,
    receives ex-dividend + stock split on Day 3 (applied ONLY to remaining 200 shares),
    and exits cleanly with independent fees and accurate segmented MAE."""
    d0, d1, d2, d3 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5), date(2025, 3, 6)
    sym = "600001.SH"
    # Day 2 closes at 11.00 (resealed limit-up). Day 3 ex-div: cash=0.50, stock=0.50 -> pre_close = (11.0 - 0.5)/1.5 = 7.00
    _build_wh(
        tmp_path,
        sessions=[d1, d2, d3],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.4, "high": 11.0, "low": 10.3, "close": 11.0, "pre_close": 10.0},
            {"dt": d3, "symbol": sym, "open": 7.2, "high": 7.5, "low": 7.1, "close": 7.3, "pre_close": 7.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d3, "symbol": sym, "limit_up": 7.70, "limit_down": 6.30},
        ],
        ca_rows=[
            {"symbol": sym, "ex_date": d3, "cash_per_share": 0.50, "stock_per_share": 0.50, "rights_per_share": 0.0},
        ],
    )
    _write_minutes(tmp_path, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    _write_minutes(
        tmp_path,
        d2,
        [
            _bar(sym, d2, time(9, 31), o=10.4, h=10.6, l=10.3, c=10.5),
            # 11:25 breaks limit-up (red: 10.6 > 10.0) -> 11:26 sells 200 shares at 10.50
            _bar(sym, d2, time(11, 25), o=10.6, h=10.7, l=10.5, c=10.6),
            _bar(sym, d2, time(11, 26), o=10.50, h=10.6, l=10.4, c=10.55),
            # Afternoon reseals limit-up at 11.00 -> holds remaining 200 shares overnight
            _bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        ],
    )
    _write_minutes(
        tmp_path,
        d3,
        [
            _bar(sym, d3, time(11, 25), o=7.3, h=7.4, l=7.2, c=7.3),
            _bar(sym, d3, time(11, 26), o=7.20, h=7.3, l=7.1, c=7.2),
        ],
    )
    cands = pl.DataFrame({"prediction_date": [d0], "target_session": [d1], "symbol": [sym]})
    inputs = preload_stage4_inputs(tmp_path, cands)
    fee_m = AShareFeeModel(commission_rate=ACCOUNT_COMMISSION_RATE, min_commission=ACCOUNT_MIN_COMMISSION)
    committed = 400 * 10.0 + fee_m.fee_for(Side.BUY, 4000.0)

    res = simulate_stage4_lot_exit(
        inputs,
        symbol=sym,
        entry_date=d1,
        entry_price=10.0,
        initial_qty=400,
        committed=committed,
        config=Stage4ExitConfig(exit_policy="two_stage_partial_hold_next_min", slippage_rate=0.0),
    )
    assert res.status == "closed"
    assert len(res.fills) == 2
    assert res.fills[0].fill_qty == 200 and res.fills[0].reason == "partial_1125_next_min_exit"
    assert res.fills[0].fill_price == pytest.approx(10.50)
    # Day 3 ex-div applies ONLY to remaining 200 shares -> 300 shares + net dividend 200 * 0.50 * 0.80 = 80.0
    assert res.fills[1].fill_qty == 300 and res.fills[1].fill_price == pytest.approx(7.20)
    assert res.receivable_dividends == pytest.approx(80.0)
    # Both sells independently hit the 5 CNY min commission
    assert res.fills[0].fee >= 5.0 and res.fills[1].fee >= 5.0
    # Segmented MAE must be positive (never falsely -50% after selling half)
    assert res.mae is not None and res.mae > 0.0


@pytest.mark.parametrize("drop_1301", [False, True], ids=["with_1301_bar", "missing_1301_fail_closed"])
def test_case3_h2_h3_vwap_1130_trigger_crosses_lunch_to_1301_with_lot_unit_conversion(
    tmp_path: Path, drop_1301: bool,
) -> None:
    """Case 3 (H2/H3): 11:30 closes red & below VWAP (computed with volume in LOTS * 100),
    executing at 13:01 open; missing 13:01 fails closed without skipping to 13:02."""
    assert next_trading_minute(time(11, 30)) == time(13, 1)
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"
    _build_wh(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.6, "high": 10.8, "low": 10.1, "close": 10.2, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(tmp_path, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])

    d2_bars: list[dict[str, object]] = []
    for t_cur in CONTINUOUS_GRID_TO_1425:
        if drop_1301 and t_cur == time(13, 1):
            continue
        if t_cur < time(11, 30):
            # Stay at 10.80 (above VWAP) all morning until 11:30
            d2_bars.append(_bar(sym, d2, t_cur, o=10.80, h=10.80, l=10.80, c=10.80, vol_lots=10.0, amount=10_800.0))
        elif t_cur == time(11, 30):
            # 11:30 dips to 10.40 (> pre_close 10.0, < limit_up 11.0, and < VWAP ~10.80) -> triggers!
            d2_bars.append(_bar(sym, d2, t_cur, o=10.70, h=10.70, l=10.40, c=10.40, vol_lots=10.0, amount=10_400.0))
        elif t_cur == time(13, 1):
            # 13:01 execution bar opens at 10.35
            d2_bars.append(_bar(sym, d2, t_cur, o=10.35, h=10.40, l=10.20, c=10.25, vol_lots=10.0, amount=10_300.0))
        else:
            d2_bars.append(_bar(sym, d2, t_cur, o=10.25, h=10.30, l=10.20, c=10.25, vol_lots=10.0, amount=10_250.0))
    _write_minutes(tmp_path, d2, d2_bars)

    cands = pl.DataFrame({"prediction_date": [d0], "target_session": [d1], "symbol": [sym]})
    inputs = preload_stage4_inputs(tmp_path, cands)
    res = simulate_stage4_lot_exit(
        inputs,
        symbol=sym,
        entry_date=d1,
        entry_price=10.0,
        initial_qty=1000,
        committed=10_005.10,
        config=Stage4ExitConfig(exit_policy="vwap_trail_stop_next_min", slippage_rate=0.0),
    )
    if drop_1301:
        assert res.status == "missing_data"
        assert res.net_return is None
    else:
        assert res.status == "closed"
        assert len(res.fills) == 1
        assert res.fills[0].decision_at == datetime.combine(d2, time(11, 30))
        assert res.fills[0].exec_visible_at == datetime.combine(d2, time(13, 1))
        assert res.fills[0].fill_price == pytest.approx(10.35)
        assert res.fills[0].reason == "vwap_trail_stop_next_min_exit"


def test_case4_h4_nuclear_open_trigger_vs_0931_exec_separation_and_limit_down_block(tmp_path: Path) -> None:
    """Case 4 (H4): 09:25 auction gap (-6%) triggers nuclear stop, filling at 09:31 open
    (distinct from auction open); if 09:31 opens at limit-down, sell_blocked=True and falls
    through to 11:25/14:25."""
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym_fill, sym_blk = "600001.SH", "600002.SH"
    _build_wh(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym_fill, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d1, "symbol": sym_blk, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            # Both open at 9.40 (-6% <= -5% nuclear threshold, > limit_down 9.00)
            {"dt": d2, "symbol": sym_fill, "open": 9.40, "high": 9.60, "low": 9.10, "close": 9.20, "pre_close": 10.0},
            {"dt": d2, "symbol": sym_blk, "open": 9.40, "high": 9.70, "low": 9.00, "close": 9.50, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym_fill, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d1, "symbol": sym_blk, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym_fill, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d2, "symbol": sym_blk, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        tmp_path,
        d1,
        [
            _bar(sym_fill, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0),
            _bar(sym_blk, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0),
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            # Explicit 09:30 PIT auction bar matching daily open 9.40 (#819 H6-03)
            _bar(sym_fill, d2, time(9, 30), o=9.40, h=9.40, l=9.40, c=9.40),
            _bar(sym_blk, d2, time(9, 30), o=9.40, h=9.40, l=9.40, c=9.40),
            # sym_fill: 09:31 opens at 9.32 (distinct from 09:25 auction open 9.40) -> fills at 9.32
            _bar(sym_fill, d2, time(9, 31), o=9.32, h=9.40, l=9.25, c=9.30),
            # sym_blk: 09:31 opens at limit-down 9.00 -> blocked, then exits at 14:26
            _bar(sym_blk, d2, time(9, 31), o=9.00, h=9.20, l=9.00, c=9.15),
            _bar(sym_blk, d2, time(11, 25), o=9.40, h=9.50, l=9.30, c=9.40),
            _bar(sym_blk, d2, time(14, 25), o=9.50, h=9.60, l=9.40, c=9.50),
            _bar(sym_blk, d2, time(14, 26), o=9.52, h=9.60, l=9.45, c=9.55),
        ],
    )
    cands = pl.DataFrame({
        "prediction_date": [d0, d0],
        "target_session": [d1, d1],
        "symbol": [sym_fill, sym_blk],
    })
    inputs = preload_stage4_inputs(tmp_path, cands)
    cfg = Stage4ExitConfig(exit_policy="nuclear_open_stop_next_min", slippage_rate=0.0)

    r_fill = simulate_stage4_lot_exit(
        inputs, symbol=sym_fill, entry_date=d1, entry_price=10.0, initial_qty=1000, committed=10_005.10, config=cfg,
    )
    assert r_fill.status == "closed"
    assert r_fill.exit_reason == "nuclear_open_stop_0931_exit"
    assert r_fill.fills[0].fill_price == pytest.approx(9.32)

    r_blk = simulate_stage4_lot_exit(
        inputs, symbol=sym_blk, entry_date=d1, entry_price=10.0, initial_qty=1000, committed=10_005.10, config=cfg,
    )
    assert r_blk.status == "closed"
    assert r_blk.sell_blocked is True
    assert r_blk.exit_reason == "two_stage_1425_next_min_exit"
    assert r_blk.fills[0].fill_price == pytest.approx(9.52)


def test_dynamic_sizing_paired_bootstrap_and_arena_isolation(tmp_path: Path) -> None:
    # Arena isolation: Stage 4 offline-only exit policies never enter ARENA_EXIT_POLICIES
    # (two_stage_limit_hold_next_min was promoted under #835).
    for p in VALID_STAGE4_EXIT_POLICIES:
        if p == "two_stage_limit_hold_next_min":
            continue
        assert p not in ARENA_EXIT_POLICIES

    cfg = DynamicSizingConfig(sizing_policy="regime_confidence_dd_sizing")
    # Strong + Top1 high utility + 0% DD -> 0.10 * 1.4 * 1.25 = 0.175
    assert compute_pit_target_weight(
        sentiment_regime="strong", utility=0.04, day_rank=1, pit_realized_dd=0.0, config=cfg,
    ) == pytest.approx(0.175)
    # Freezing -> 0.0
    assert compute_pit_target_weight(
        sentiment_regime="freezing", utility=0.05, day_rank=1, pit_realized_dd=0.0, config=cfg,
    ) == pytest.approx(0.0)
    # Severe DD (>=10%) -> 0.10 * 1.0 * 1.0 * 0.25 = 0.025
    assert compute_pit_target_weight(
        sentiment_regime="neutral", utility=0.02, day_rank=2, pit_realized_dd=0.12, config=cfg,
    ) == pytest.approx(0.025)

    # Paired Moving Block Bootstrap
    base_rets = [0.001, -0.004, 0.002, -0.003, 0.001, -0.002, 0.003, -0.005, 0.002, -0.001] * 3
    cand_rets = [r + 0.003 for r in base_rets]
    mbb = paired_block_bootstrap_comparison(cand_rets, base_rets, block_sizes=(5, 10), samples=300, seed=260)
    assert mbb["insufficient_data"] is False
    assert mbb["candidate_mdd_within_15pct"] is True
    assert mbb["by_block_size"]["5"]["delta_sharpe"]["observed_delta"] > 0.0
    assert mbb["by_block_size"]["5"]["delta_calmar"]["observed_delta"] > 0.0
    assert mbb["by_block_size"]["5"]["delta_sharpe"]["one_sided_p_value"] < 0.05

    # #819 H-08: Short series (n <= block_size) must NOT emit pseudo-significant p=0.001
    short_mbb = paired_block_bootstrap_comparison(
        [0.02, 0.01, 0.03, 0.01], [0.01, 0.00, 0.01, 0.00], block_sizes=(5, 10), samples=200, seed=260,
    )
    assert short_mbb["by_block_size"]["5"]["insufficient_blocks"] is True
    assert short_mbb["by_block_size"]["5"]["delta_sharpe"]["one_sided_p_value"] is None


def test_r1_audit_blocker_and_high_regressions(tmp_path: Path) -> None:
    """Regressions for Round-1 Codex CLI audit findings (B-01, B-03, H-01, H-02)."""
    d0, d1, d2, d3 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5), date(2025, 3, 6)
    sym = "600001.SH"
    _build_wh(
        tmp_path,
        sessions=[d1, d2, d3],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.4, "high": 10.7, "low": 10.2, "close": 10.5, "pre_close": 10.0},
            {"dt": d3, "symbol": sym, "open": 10.5, "high": 10.6, "low": 10.4, "close": 10.5, "pre_close": 10.5},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d3, "symbol": sym, "limit_up": 11.55, "limit_down": 9.45},
        ],
    )
    _write_minutes(tmp_path, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    # Day 2: 11:25 breaks limit-up -> 11:26 sells half (400 of 900); 14:25 triggers remainder -> 14:26 MISSING!
    _write_minutes(
        tmp_path,
        d2,
        [
            _bar(sym, d2, time(9, 31), o=10.4, h=10.5, l=10.3, c=10.4),
            _bar(sym, d2, time(11, 25), o=10.6, h=10.7, l=10.5, c=10.6),
            _bar(sym, d2, time(11, 26), o=10.40, h=10.5, l=10.3, c=10.4),
            _bar(sym, d2, time(14, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            # 14:26 intentionally omitted -> triggers missing_data AFTER partial sell
        ],
    )
    _write_minutes(tmp_path, d3, [_bar(sym, d3, time(9, 31), o=10.5, h=10.6, l=10.4, c=10.5)])

    # B-01: Missing outcome_entry_price when outcome_filled=True MUST raise ValueError
    cands_no_px = pl.DataFrame({
        "prediction_date": [d0], "target_session": [d1], "symbol": [sym],
        "utility": [0.05], "sentiment_regime": ["neutral"], "outcome_filled": [True],
    })
    inputs = preload_stage4_inputs(tmp_path, cands_no_px)
    with pytest.raises(ValueError, match="outcome_entry_price"):
        simulate_stage4_portfolio(cands_no_px, inputs, [d1, d2, d3])

    # H-02: Duplicate (target_session, symbol) & prediction_date >= target_session raise ValueError
    cands_dup = pl.DataFrame({
        "prediction_date": [d0, d0], "target_session": [d1, d1], "symbol": [sym, sym],
        "utility": [0.05, 0.04], "outcome_filled": [True, True], "outcome_entry_price": [10.0, 10.0],
    })
    with pytest.raises(ValueError, match="duplicate"):
        simulate_stage4_portfolio(cands_dup, inputs, [d1, d2, d3])
    cands_bad_dt = pl.DataFrame({
        "prediction_date": [d1], "target_session": [d1], "symbol": [sym],
        "utility": [0.05], "outcome_filled": [True], "outcome_entry_price": [10.0],
    })
    with pytest.raises(ValueError, match="prediction_date < target_session"):
        simulate_stage4_portfolio(cands_bad_dt, inputs, [d1, d2, d3])

    # B-03: Partial sell (400 of 900) followed by missing_data on remainder must NOT double-count sold 400 shares
    cands_ok = pl.DataFrame({
        "prediction_date": [d0], "target_session": [d1], "symbol": [sym],
        "utility": [0.05], "sentiment_regime": ["neutral"],
        "outcome_filled": [True], "outcome_entry_price": [10.0],
    })
    res_b3 = simulate_stage4_portfolio(
        cands_ok,
        inputs,
        [d1, d2, d3],
        exit_config=Stage4ExitConfig(exit_policy="two_stage_partial_hold_next_min", slippage_rate=0.0),
        sizing_config=DynamicSizingConfig(
            sizing_policy="equal_weight_10pct", base_weight=0.95, max_single_weight=0.95, min_single_weight=0.10,
        ),
        initial_capital=10_000.0,
    )
    assert res_b3.counters["missing_data_lots"] == 1
    lot_b3 = res_b3.lot_results[0]
    assert lot_b3.remaining_qty == 500
    assert lot_b3.mtm_terminal_value == pytest.approx(500 * 10.0)
    # Day 2 NAV = leftover cash (994.91) + sold 400 net proceeds (~4152.88) + remaining 500 MTM (5000) ~ 10,147.8
    # (NOT ~14,153 from adding full committed 9005!)
    assert 10_100.0 < res_b3.daily_nav[1] < 10_200.0

    # H-01: VWAP morning fill at 09:36 must NOT be erased by afternoon missing 14:23 bar
    wh_vwap = tmp_path / "wh_vwap_prefix"
    _build_wh(
        wh_vwap,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.6, "high": 10.8, "low": 10.1, "close": 10.2, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(wh_vwap, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    # Only write 09:31..09:36 (omit entire afternoon 13:01..14:25!): 09:35 triggers, 09:36 fills cleanly!
    _write_minutes(
        wh_vwap,
        d2,
        [
            _bar(sym, d2, time(9, 31), o=10.80, h=10.80, l=10.80, c=10.80, vol_lots=10.0, amount=10_800.0),
            _bar(sym, d2, time(9, 32), o=10.80, h=10.80, l=10.80, c=10.80, vol_lots=10.0, amount=10_800.0),
            _bar(sym, d2, time(9, 33), o=10.80, h=10.80, l=10.80, c=10.80, vol_lots=10.0, amount=10_800.0),
            _bar(sym, d2, time(9, 34), o=10.80, h=10.80, l=10.80, c=10.80, vol_lots=10.0, amount=10_800.0),
            _bar(sym, d2, time(9, 35), o=10.50, h=10.60, l=10.40, c=10.40, vol_lots=10.0, amount=10_500.0),
            _bar(sym, d2, time(9, 36), o=10.35, h=10.40, l=10.30, c=10.35, vol_lots=10.0, amount=10_350.0),
        ],
    )
    inp_v = preload_stage4_inputs(wh_vwap, cands_ok)
    r_v = simulate_stage4_lot_exit(
        inp_v, symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=1000, committed=10_005.10,
        config=Stage4ExitConfig(exit_policy="vwap_trail_stop_next_min", slippage_rate=0.0),
    )
    assert r_v.status == "closed"
    assert r_v.fills[0].exec_visible_at == datetime.combine(d2, time(9, 36))
    assert r_v.fills[0].fill_price == pytest.approx(10.35)


def test_r2_audit_blocker_and_high_regressions(tmp_path: Path) -> None:
    """Regressions for Round-2 Codex CLI audit findings (B1, B2, B3, H1, H2)."""
    d0, d1, d2, d3, d4 = (
        date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5), date(2025, 3, 6), date(2025, 3, 7),
    )
    s1, s2 = "600001.SH", "600002.SH"

    # B1: Future Day-4 stock split MUST NOT alter Day-3 pre-open PIT realized DD of a Day-2 partial sell
    def _run_with_d4_split(stock_ps_d4: float) -> float:
        wh = tmp_path / f"wh_b1_{stock_ps_d4}"
        d4_pre = round(11.0 / (1.0 + stock_ps_d4), 2)
        _build_wh(
            wh,
            sessions=[d1, d2, d3, d4],
            daily_rows=[
                {"dt": d1, "symbol": s1, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
                {"dt": d2, "symbol": s1, "open": 10.2, "high": 11.0, "low": 10.1, "close": 11.0, "pre_close": 10.0},
                {"dt": d3, "symbol": s1, "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "pre_close": 11.0},
                {"dt": d4, "symbol": s1, "open": d4_pre, "high": round(d4_pre * 1.05, 2), "low": round(d4_pre * 0.98, 2), "close": round(d4_pre * 1.02, 2), "pre_close": d4_pre},
            ],
            limit_rows=[
                {"dt": d1, "symbol": s1, "limit_up": 10.0, "limit_down": 8.18},
                {"dt": d2, "symbol": s1, "limit_up": 11.0, "limit_down": 9.0},
                {"dt": d3, "symbol": s1, "limit_up": 12.1, "limit_down": 9.9},
                {"dt": d4, "symbol": s1, "limit_up": round(d4_pre * 1.1, 2), "limit_down": round(d4_pre * 0.9, 2)},
            ],
            ca_rows=(
                [{"symbol": s1, "ex_date": d4, "cash_per_share": 0.0, "stock_per_share": stock_ps_d4, "rights_per_share": 0.0}]
                if stock_ps_d4 > 0.0 else None
            ),
        )
        _write_minutes(wh, d1, [_bar(s1, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
        _write_minutes(
            wh, d2,
            [
                _bar(s1, d2, time(11, 25), o=10.2, h=10.3, l=10.1, c=10.2),
                # Partial sell at 9.80 (slight loss -> generates non-zero PIT realized DD on Day 3)
                _bar(s1, d2, time(11, 26), o=9.80, h=9.90, l=9.75, c=9.85),
                _bar(s1, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            ],
        )
        _write_minutes(
            wh, d3,
            [
                _bar(s1, d3, time(11, 25), o=12.1, h=12.1, l=12.1, c=12.1),
                _bar(s1, d3, time(14, 25), o=12.1, h=12.1, l=12.1, c=12.1),
            ],
        )
        _write_minutes(
            wh, d4,
            [
                _bar(s1, d4, time(11, 25), o=round(d4_pre * 1.03, 2), h=round(d4_pre * 1.04, 2), l=d4_pre, c=round(d4_pre * 1.03, 2)),
                _bar(s1, d4, time(11, 26), o=round(d4_pre * 1.02, 2), h=round(d4_pre * 1.03, 2), l=d4_pre, c=round(d4_pre * 1.02, 2)),
            ],
        )
        c = pl.DataFrame({
            "prediction_date": [d0], "target_session": [d1], "symbol": [s1],
            "utility": [0.05], "sentiment_regime": ["neutral"],
            "outcome_filled": [True], "outcome_entry_price": [10.0],
        })
        inp = preload_stage4_inputs(wh, c)
        r = simulate_stage4_portfolio(
            c, inp, [d1, d2, d3, d4],
            exit_config=Stage4ExitConfig(exit_policy="two_stage_partial_hold_next_min", slippage_rate=0.0),
            sizing_config=DynamicSizingConfig(sizing_policy="equal_weight_10pct", base_weight=0.45, max_single_weight=0.50),
            initial_capital=10_000.0,
        )
        return r.pit_realized_dd_series[2]  # Day 3 pre-open PIT realized DD

    dd_no_split = _run_with_d4_split(0.0)
    dd_with_split = _run_with_d4_split(1.0)
    assert dd_no_split > 0.0
    assert dd_no_split == pytest.approx(dd_with_split, rel=1e-12)

    # B2 & H1 & H2: unordered all_sessions, string entry price, and same-batch two-order exposure
    wh_batch = tmp_path / "wh_batch"
    _build_wh(
        wh_batch,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": s1, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d1, "symbol": s2, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": s1, "open": 10.3, "high": 10.5, "low": 10.2, "close": 10.4, "pre_close": 10.0},
            {"dt": d2, "symbol": s2, "open": 10.3, "high": 10.5, "low": 10.2, "close": 10.4, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": s1, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d1, "symbol": s2, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": s1, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d2, "symbol": s2, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(wh_batch, d1, [
        _bar(s1, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0),
        _bar(s2, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0),
    ])
    _write_minutes(wh_batch, d2, [
        _bar(s1, d2, time(11, 25), o=10.4, h=10.5, l=10.3, c=10.4),
        _bar(s1, d2, time(11, 26), o=10.35, h=10.4, l=10.3, c=10.35),
        _bar(s2, d2, time(11, 25), o=10.4, h=10.5, l=10.3, c=10.4),
        _bar(s2, d2, time(11, 26), o=10.35, h=10.4, l=10.3, c=10.35),
    ])
    c_two = pl.DataFrame({
        "prediction_date": [d0, d0], "target_session": [d1, d1], "symbol": [s1, s2],
        "utility": [0.05, 0.04], "sentiment_regime": ["neutral", "neutral"],
        "outcome_filled": [True, True], "outcome_entry_price": [10.0, 10.0],
    })
    inp_b = preload_stage4_inputs(wh_batch, c_two)

    # B2: Unordered all_sessions raises ValueError
    with pytest.raises(ValueError, match="strictly increasing"):
        simulate_stage4_portfolio(c_two, inp_b, [d2, d1])

    # H1: Non-numeric outcome_entry_price raises ValueError (not Polars InvalidOperationError)
    c_str_px = c_two.with_columns(pl.lit("bad_px").alias("outcome_entry_price"))
    with pytest.raises(ValueError, match="must be numeric"):
        simulate_stage4_portfolio(c_str_px, inp_b, [d1, d2])

    # H2: Two 45% orders in same opening batch (total 90% <= 100%) must BOTH fill (no double-deduction)
    r_two = simulate_stage4_portfolio(
        c_two, inp_b, [d1, d2],
        exit_config=Stage4ExitConfig(exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0),
        sizing_config=DynamicSizingConfig(
            sizing_policy="equal_weight_10pct", base_weight=0.45, max_single_weight=0.50, max_total_exposure=1.0,
        ),
        initial_capital=10_000.0,
    )
    assert r_two.counters["filled_entries"] == 2
    assert r_two.counters["rejected_capital_or_exposure"] == 0


def test_r3_audit_blocker_high_medium_regressions(tmp_path: Path) -> None:
    """Regressions for Round-3 Codex CLI audit findings (B-01, H-01..H-06, M-01..M-03)."""
    from dataclasses import replace

    d0, d1, d2, d3 = date(2025, 4, 7), date(2025, 4, 8), date(2025, 4, 9), date(2025, 4, 10)
    sym = "600001.SH"

    # B-01 & M-02: Split-boundary cutoff prevents out-of-window exits/missing-data contamination
    # and computes valid MTM net_return for window_end_unclosed.
    wh_cut = tmp_path / "wh_r3_cutoff"
    _build_wh(
        wh_cut,
        sessions=[d1, d2, d3],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.5, "high": 10.6, "low": 10.3, "close": 10.4, "pre_close": 10.0},
            {"dt": d3, "symbol": sym, "open": 10.4, "high": 10.5, "low": 10.2, "close": 10.3, "pre_close": 10.4},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d3, "symbol": sym, "limit_up": 11.44, "limit_down": 9.36},
        ],
    )
    _write_minutes(wh_cut, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    # Day 2 has exit bar; when all_sessions=[d1], Day 2 MUST NOT be touched!
    _write_minutes(wh_cut, d2, [
        _bar(sym, d2, time(11, 25), o=10.4, h=10.5, l=10.3, c=10.4),
        _bar(sym, d2, time(11, 26), o=10.35, h=10.4, l=10.3, c=10.35),
    ])
    c1 = pl.DataFrame({
        "prediction_date": [d0], "target_session": [d1], "symbol": [sym],
        "utility": [0.05], "sentiment_regime": ["neutral"], "gate_rank": [2],
        "outcome_filled": [True], "outcome_entry_price": [10.0],
    })
    inp_cut = preload_stage4_inputs(wh_cut, c1)
    # Delete Day 2 minute data in a copy; results for all_sessions=[d1] MUST be identical!
    inp_cut_no_d2 = replace(inp_cut, minute_by_day={d1: inp_cut.minute_by_day[d1]}, minute_partition_days={d1})
    r_cut_a = simulate_stage4_portfolio(c1, inp_cut, [d1], initial_capital=20_000.0)
    r_cut_b = simulate_stage4_portfolio(c1, inp_cut_no_d2, [d1], initial_capital=20_000.0)
    assert r_cut_a.counters["closed_lots"] == 0
    assert r_cut_a.counters["window_end_unclosed_lots"] == 1
    assert r_cut_a.counters["missing_data_lots"] == 0
    assert r_cut_a.metrics["data_quality_clean"] is True
    assert r_cut_a.metrics == r_cut_b.metrics
    # M-02: window_end_unclosed valid MTM included in including_forced_mtm_count
    assert r_cut_a.metrics["closed_only_count"] == 0
    assert r_cut_a.metrics["including_forced_mtm_count"] == 1
    # M-03: gate_rank=2 preserved -> no Top-1 confidence boost under dynamic sizing
    r_rank2 = simulate_stage4_portfolio(
        c1, inp_cut, [d1],
        sizing_config=DynamicSizingConfig(sizing_policy="regime_confidence_dd_sizing"),
        initial_capital=100_000.0,
    )
    c1_rank1 = c1.with_columns(pl.lit(1).alias("gate_rank"))
    r_rank1 = simulate_stage4_portfolio(
        c1_rank1, inp_cut, [d1],
        sizing_config=DynamicSizingConfig(sizing_policy="regime_confidence_dd_sizing"),
        initial_capital=100_000.0,
    )
    assert r_rank1.lot_results[0].initial_qty > r_rank2.lot_results[0].initial_qty

    # H-01: ISO string dates, int outcome_filled, out-of-band price even when unaffordable, and direct lot call
    c_str_dt = c1.with_columns(pl.col("prediction_date").cast(pl.String))
    with pytest.raises(ValueError, match="dtype Date"):
        simulate_stage4_portfolio(c_str_dt, inp_cut, [d1])
    c_int_filled = c1.with_columns(pl.lit(1).alias("outcome_filled"))
    with pytest.raises(ValueError, match="dtype Boolean"):
        simulate_stage4_portfolio(c_int_filled, inp_cut, [d1])
    c_oob = c1.with_columns(pl.lit(7.5).alias("outcome_entry_price"))
    with pytest.raises(ValueError, match="outside"):
        simulate_stage4_portfolio(c_oob, inp_cut, [d1], initial_capital=500.0)
    with pytest.raises(ValueError, match="outside"):
        simulate_stage4_lot_exit(
            inp_cut, symbol=sym, entry_date=d1, entry_price=7.5,
            initial_qty=100, committed=755.0, config=Stage4ExitConfig(),
        )

    # H-02: Non-contiguous all_sessions and duplicate inputs.sessions in direct lot call
    with pytest.raises(ValueError, match="contiguous slice"):
        simulate_stage4_portfolio(c1, inp_cut, [d1, d3])
    inp_dup = replace(inp_cut, sessions=[d1, d2, d2])
    with pytest.raises(ValueError, match="strictly increasing"):
        simulate_stage4_lot_exit(
            inp_dup, symbol=sym, entry_date=d1, entry_price=10.0,
            initial_qty=100, committed=1005.0, config=Stage4ExitConfig(),
        )

    # H-05: Missing entry-day status or string "False" status fails closed as missing_data
    inp_no_entry_st = replace(inp_cut, status_by_key={k: v for k, v in inp_cut.status_by_key.items() if k != (d1, sym)})
    r_no_st = simulate_stage4_lot_exit(
        inp_no_entry_st, symbol=sym, entry_date=d1, entry_price=10.0,
        initial_qty=100, committed=1005.0, config=Stage4ExitConfig(),
    )
    assert r_no_st.status == "missing_data"
    bad_st = dict(inp_cut.status_by_key)
    bad_st[(d2, sym)] = {"dt": d2, "symbol": sym, "is_suspended": "False", "is_delisting": False}
    inp_str_st = replace(inp_cut, status_by_key=bad_st)
    r_str_st = simulate_stage4_lot_exit(
        inp_str_st, symbol=sym, entry_date=d1, entry_price=10.0,
        initial_qty=100, committed=1005.0, config=Stage4ExitConfig(),
    )
    assert r_str_st.status == "missing_data"

    # H-06: Missing entry limits propagates to data_quality_clean=False (not rejected_below_one_lot)
    inp_no_lim = replace(inp_cut, limits_by_key={k: v for k, v in inp_cut.limits_by_key.items() if k != (d1, sym)})
    r_no_lim = simulate_stage4_portfolio(c1, inp_no_lim, [d1], initial_capital=10_000.0)
    assert r_no_lim.counters["missing_entry_evidence_lots"] == 1
    assert r_no_lim.counters["rejected_below_one_lot"] == 0
    assert r_no_lim.metrics["data_quality_clean"] is False

    # H-04: Sibling subsecond 15:00:00.001 bar alongside valid 15:00:00 bar fails closed as missing_data
    m_d2_1500 = pl.DataFrame([
        _bar(sym, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        _bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        {
            "symbol": sym, "ts": datetime.combine(d2, time(15, 0)),
            "open": 10.4, "high": 10.5, "low": 10.3, "close": 10.4, "volume": 10.0, "amount": 10400.0,
            "visible_at": datetime.combine(d2, time(15, 0)), "_ts_subsec_nonzero": False,
        },
        {
            "symbol": sym, "ts": datetime.combine(d2, time(14, 59, 59, 1000)),
            "open": 9.0, "high": 9.0, "low": 9.0, "close": 9.0, "volume": 10.0, "amount": 9000.0,
            "visible_at": datetime.combine(d2, time(14, 59, 59, 1000)), "_ts_subsec_nonzero": True,
        },
    ])
    inp_1500 = replace(inp_cut, minute_by_day={**inp_cut.minute_by_day, d2: m_d2_1500})
    r_1500 = simulate_stage4_lot_exit(
        inp_1500, symbol=sym, entry_date=d1, entry_price=10.0,
        initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1, slippage_rate=0.0),
    )
    assert r_1500.status == "missing_data"

    # M-01: 20-day series with block_size=15 has 6 starts but only 1 non-overlapping block -> insufficient_blocks
    mbb = paired_block_bootstrap_comparison(
        [0.01] * 20, [0.005] * 20, block_sizes=(15,), samples=100, seed=42,
    )
    assert mbb["by_block_size"]["15"]["insufficient_blocks"] is True
    assert mbb["by_block_size"]["15"]["non_overlapping_blocks"] == 1
    assert mbb["by_block_size"]["15"]["delta_sharpe"]["one_sided_p_value"] is None

    # H-03: VWAP exec bar with null high / contradictory OHLC or off-grid 09:33:00.001 bar fails closed
    vwap_rows_bad_exec = [
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 31)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 31)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 32)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 32)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 33)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 33)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 34)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 34)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 35)), "open": 10.5, "high": 10.6, "low": 10.4, "close": 10.4, "volume": 10.0, "amount": 10500.0, "visible_at": datetime.combine(d2, time(9, 35)), "_ts_subsec_nonzero": False},
        # Contradictory OHLC on exec bar 09:36: open=10.0 < low=10.3
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 36)), "open": 10.0, "high": 10.5, "low": 10.3, "close": 10.4, "volume": 10.0, "amount": 10400.0, "visible_at": datetime.combine(d2, time(9, 36)), "_ts_subsec_nonzero": False},
    ]
    inp_vw_bad = replace(inp_cut, minute_by_day={**inp_cut.minute_by_day, d2: pl.DataFrame(vwap_rows_bad_exec)})
    r_vw_bad = simulate_stage4_lot_exit(
        inp_vw_bad, symbol=sym, entry_date=d1, entry_price=10.0,
        initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(exit_policy="vwap_trail_stop_next_min", slippage_rate=0.0),
    )
    assert r_vw_bad.status == "missing_data"

    vwap_rows_offgrid = [
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 31)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 31)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 31, 0, 1000)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 31, 0, 1000)), "_ts_subsec_nonzero": True},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 32)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 32)), "_ts_subsec_nonzero": False},
    ]
    inp_vw_og = replace(inp_cut, minute_by_day={**inp_cut.minute_by_day, d2: pl.DataFrame(vwap_rows_offgrid)})
    r_vw_og = simulate_stage4_lot_exit(
        inp_vw_og, symbol=sym, entry_date=d1, entry_price=10.0,
        initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(exit_policy="vwap_trail_stop_next_min", slippage_rate=0.0),
    )
    assert r_vw_og.status == "missing_data"


def test_r4_audit_regressions(tmp_path: Path) -> None:
    """Regressions for Round-4 Codex CLI audit findings (B-01, H-01..H-06, forced_mtm NAV, M-01..M-03)."""
    from dataclasses import replace

    d0, d1, d2, d3 = date(2025, 4, 7), date(2025, 4, 8), date(2025, 4, 9), date(2025, 4, 10)
    sym = "600001.SH"

    # B-01: Out-of-split corrupt status (d2) & CA (d3) must NOT fail preload when max_session=d1
    wh_b1 = tmp_path / "wh_r4_b1"
    _build_wh(
        wh_b1,
        sessions=[d1, d2, d3],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 9.0, "high": 9.0, "low": 9.0, "close": 9.0, "pre_close": 10.0},
            {"dt": d3, "symbol": sym, "open": 8.1, "high": 8.1, "low": 8.1, "close": 8.1, "pre_close": 9.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d3, "symbol": sym, "limit_up": 9.9, "limit_down": 8.1},
        ],
        ca_rows=[
            {"symbol": sym, "ex_date": d3, "cash_per_share": 0.1, "stock_per_share": 0.0, "rights_per_share": 0.0},
            {"symbol": sym, "ex_date": d3, "cash_per_share": 0.2, "stock_per_share": 0.0, "rights_per_share": 0.0},
        ],
    )
    # Inject conflicting status on d2
    st_path = wh_b1 / "security_status_daily" / "year=2025" / "part.parquet"
    st_df = pl.read_parquet(st_path)
    st_conflict = pl.concat([
        st_df,
        pl.DataFrame([{"dt": d2, "symbol": sym, "is_suspended": True, "is_delisting": False}]),
    ])
    st_conflict.write_parquet(st_path)
    _write_minutes(wh_b1, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    c1 = pl.DataFrame({
        "prediction_date": [d0], "target_session": [d1], "symbol": [sym],
        "utility": [0.05], "sentiment_regime": ["neutral"], "gate_rank": [1],
        "outcome_filled": [True], "outcome_entry_price": [10.0],
    })
    inp_cut = preload_stage4_inputs(wh_b1, c1, calendar_start=d1, calendar_end=d1, max_session=d1)
    r_b1 = simulate_stage4_portfolio(c1, inp_cut, [d1], initial_capital=20_000.0)
    assert r_b1.metrics["data_quality_clean"] is True
    assert r_b1.counters["window_end_unclosed_lots"] == 1

    # R4-High (forced_mtm post-maturity continued drawdown): d2 limit-down forced_mtm @ 8.55,
    # d3 drops further to 8.10 -> NAV must reflect 8.10 drop and breach 15% MaxDD gate!
    wh_fm = tmp_path / "wh_r4_fm"
    _build_wh(
        wh_fm,
        sessions=[d1, d2, d3],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 9.0, "high": 9.0, "low": 9.0, "close": 9.0, "pre_close": 10.0},
            {"dt": d3, "symbol": sym, "open": 8.1, "high": 8.1, "low": 8.1, "close": 8.1, "pre_close": 9.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d3, "symbol": sym, "limit_up": 9.9, "limit_down": 8.1},
        ],
    )
    _write_minutes(wh_fm, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    _write_minutes(wh_fm, d2, [
        _bar(sym, d2, time(11, 25), o=9.0, h=9.0, l=9.0, c=9.0),
        _bar(sym, d2, time(14, 25), o=9.0, h=9.0, l=9.0, c=9.0),
        _bar(sym, d2, time(14, 26), o=9.0, h=9.0, l=9.0, c=9.0),
        _bar(sym, d2, time(15, 0), o=9.0, h=9.0, l=9.0, c=9.0),
    ])
    inp_fm = preload_stage4_inputs(wh_fm, c1, max_hold_sessions=1, calendar_start=d1, calendar_end=d3)
    r_fm = simulate_stage4_portfolio(
        c1, inp_fm, [d1, d2, d3],
        exit_config=Stage4ExitConfig(exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1, slippage_rate=0.0),
        sizing_config=DynamicSizingConfig(
            sizing_policy="equal_weight_10pct", base_weight=0.86, max_single_weight=0.90, max_total_exposure=1.0,
        ),
        initial_capital=100_000.0,
    )
    assert r_fm.counters["forced_mtm_lots"] == 1
    assert r_fm.daily_nav[2] < r_fm.daily_nav[1] - 3_500.0
    assert r_fm.metrics["max_drawdown"] > 0.15
    assert r_fm.metrics["max_drawdown_within_15pct"] is False

    # H-01/H-06: outcome_filled=NULL raises ValueError; False+missing_entry_minute -> data_quality_clean=False
    c_null_f = c1.with_columns(pl.lit(None, dtype=pl.Boolean).alias("outcome_filled"))
    with pytest.raises(ValueError, match="null values"):
        simulate_stage4_portfolio(c_null_f, inp_fm, [d1, d2, d3])
    c_miss_e = c1.with_columns(
        pl.lit(False).alias("outcome_filled"),
        pl.lit("missing_entry_minute").alias("outcome_entry_reason"),
    )
    r_miss_e = simulate_stage4_portfolio(c_miss_e, inp_fm, [d1, d2, d3], initial_capital=20_000.0)
    assert r_miss_e.counters["missing_entry_evidence_lots"] == 1
    assert r_miss_e.counters["unfilled_reserved"] == 0
    assert r_miss_e.metrics["data_quality_clean"] is False

    # H-05: Entry-day is_delisting=True contradicts filled entry -> missing_data
    delist_st = dict(inp_fm.status_by_key)
    delist_st[(d1, sym)] = {"dt": d1, "symbol": sym, "is_suspended": False, "is_delisting": True}
    r_delist = simulate_stage4_lot_exit(
        replace(inp_fm, status_by_key=delist_st),
        symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(max_hold_sessions=1),
    )
    assert r_delist.status == "missing_data"

    # H-03 & H-04 (L5-01 fixed): 11:25 & 14:25 both sealed at limit_up (11.0) so control reaches
    # 15:00 maturity check; sibling visible_at=NULL row fails closed, while future 15:00:30 row
    # must NOT retroactively invalidate valid 15:00:00 close (H5-04).
    m_null_vis = pl.DataFrame([
        {"symbol": sym, "ts": datetime.combine(d2, time(11, 25)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 10.0, "amount": 11000.0, "visible_at": datetime.combine(d2, time(11, 25)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(14, 25)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 10.0, "amount": 11000.0, "visible_at": datetime.combine(d2, time(14, 25)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(15, 0)), "open": 10.5, "high": 10.5, "low": 10.5, "close": 10.5, "volume": 10.0, "amount": 10500.0, "visible_at": datetime.combine(d2, time(15, 0)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(15, 0)), "open": 10.5, "high": 10.5, "low": 10.5, "close": 10.5, "volume": 10.0, "amount": 10500.0, "visible_at": None, "_ts_subsec_nonzero": False},
    ])
    daily_non_ld = dict(inp_fm.daily_by_key)
    daily_non_ld[(d2, sym)] = {"dt": d2, "symbol": sym, "open": 10.5, "high": 10.5, "low": 10.5, "close": 10.5, "pre_close": 10.0}
    r_nv = simulate_stage4_lot_exit(
        replace(inp_fm, daily_by_key=daily_non_ld, minute_by_day={**inp_fm.minute_by_day, d2: m_null_vis}),
        symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(max_hold_sessions=1),
    )
    assert r_nv.status == "missing_data"
    # H5-04: Future 15:00:30 row must NOT retroactively cancel valid 15:00:00 maturity exit
    m_post_1500 = pl.DataFrame([
        {"symbol": sym, "ts": datetime.combine(d2, time(11, 25)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 10.0, "amount": 11000.0, "visible_at": datetime.combine(d2, time(11, 25)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(14, 25)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 10.0, "amount": 11000.0, "visible_at": datetime.combine(d2, time(14, 25)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(15, 0)), "open": 10.5, "high": 10.5, "low": 10.5, "close": 10.5, "volume": 10.0, "amount": 10500.0, "visible_at": datetime.combine(d2, time(15, 0)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(15, 0, 30)), "open": 10.5, "high": 10.5, "low": 10.5, "close": 10.5, "volume": 10.0, "amount": 10500.0, "visible_at": datetime.combine(d2, time(15, 0, 30)), "_ts_subsec_nonzero": False},
    ])
    r_p15 = simulate_stage4_lot_exit(
        replace(inp_fm, daily_by_key=daily_non_ld, minute_by_day={**inp_fm.minute_by_day, d2: m_post_1500}),
        symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(max_hold_sessions=1, slippage_rate=0.0),
    )
    assert r_p15.status == "closed"
    assert r_p15.exit_reason == "max_hold_close_exit"
    # Non-limit-down day missing 15:00 bar -> missing_data (NOT forced_mtm)
    m_no_1500 = pl.DataFrame([
        _bar(sym, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        _bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
    ])
    r_no15 = simulate_stage4_lot_exit(
        replace(inp_fm, daily_by_key=daily_non_ld, minute_by_day={**inp_fm.minute_by_day, d2: m_no_1500}),
        symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(max_hold_sessions=1),
    )
    assert r_no15.status == "missing_data"

    # M1/M2/M3: invalid session type/empty/out-of-axis, float gate_rank, NaN sizing multiplier -> ValueError
    with pytest.raises(ValueError, match="datetime.date"):
        simulate_stage4_portfolio(c1, inp_fm, ["2025-04-08"])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="non-empty"):
        simulate_stage4_lot_exit(
            replace(inp_fm, sessions=[]),
            symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=100, committed=1005.0,
            config=Stage4ExitConfig(),
        )
    with pytest.raises(ValueError, match="outside all_sessions"):
        simulate_stage4_portfolio(c1, inp_fm, [d2, d3])
    c_float_gr = c1.with_columns(pl.lit(1.9).alias("gate_rank"))
    with pytest.raises(ValueError, match="integer dtype"):
        simulate_stage4_portfolio(c_float_gr, inp_fm, [d1, d2, d3])
    with pytest.raises(ValueError, match="finite number"):
        DynamicSizingConfig(mult_neutral=float("nan"))


def test_r5_audit_regressions(tmp_path: Path) -> None:
    """Regressions for Round-5 Codex CLI audit findings (B5-01, H5-01..H5-05, M5-01..M5-04)."""
    from dataclasses import replace
    from qsys.research.limit_up_v2.stage4_exit import resolve_authoritative_sessions

    d0, d1, d2, d3 = date(2025, 4, 7), date(2025, 4, 8), date(2025, 4, 9), date(2025, 4, 10)
    sym = "600001.SH"

    # H5-01: Weekend endpoints in resolve_authoritative_sessions return all open sessions without truncation
    wh_wk = tmp_path / "wh_r5_wk"
    _build_wh(
        wh_wk,
        sessions=[d0, d1, d2, d3, date(2025, 4, 11)],
        daily_rows=[
            {"dt": dt, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09}
            for dt in (d0, d1, d2, d3, date(2025, 4, 11))
        ],
        limit_rows=[
            {"dt": dt, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18}
            for dt in (d0, d1, d2, d3, date(2025, 4, 11))
        ],
    )
    # Add Sat 04-05, Sun 04-06, Sat 04-12, Sun 04-13 as is_open=False in trading_calendar
    cal_p = wh_wk / "trading_calendar" / "year=2025" / "part.parquet"
    cal_df = pl.read_parquet(cal_p)
    wk_rows = pl.DataFrame([
        {"dt": date(2025, 4, 5), "exchange": "SSE", "is_open": False},
        {"dt": date(2025, 4, 6), "exchange": "SSE", "is_open": False},
        {"dt": date(2025, 4, 12), "exchange": "SSE", "is_open": False},
        {"dt": date(2025, 4, 13), "exchange": "SSE", "is_open": False},
    ])
    pl.concat([cal_df, wk_rows], how="diagonal").sort("dt").write_parquet(cal_p)
    resolved_wk = resolve_authoritative_sessions(wh_wk, date(2025, 4, 5), date(2025, 4, 13))
    assert resolved_wk == [d0, d1, d2, d3, date(2025, 4, 11)]

    # H5-02: Canonical outcome_fill_reason='missing_entry_minute' propagates even under unaffordable capital
    _write_minutes(wh_wk, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])
    c_miss_fill = pl.DataFrame({
        "prediction_date": [d0], "target_session": [d1], "symbol": [sym],
        "utility": [0.05], "sentiment_regime": ["neutral"], "gate_rank": [1],
        "outcome_filled": [False], "outcome_fill_reason": ["missing_entry_minute"],
    })
    inp_wk = preload_stage4_inputs(wh_wk, c_miss_fill, calendar_start=d1, calendar_end=d2)
    r_mf = simulate_stage4_portfolio(c_miss_fill, inp_wk, [d1, d2], initial_capital=500.0)
    assert r_mf.counters["missing_entry_evidence_lots"] == 1
    assert r_mf.counters["unfilled_reserved"] == 0
    assert r_mf.metrics["data_quality_clean"] is False

    # H5-03 & M5-04: forced_mtm followed by 1-for-1 stock split updates qty & valuation consistently
    d2_ld_daily = dict(inp_wk.daily_by_key)
    d2_ld_daily[(d2, sym)] = {"dt": d2, "symbol": sym, "open": 9.0, "high": 9.0, "low": 9.0, "close": 9.0, "pre_close": 10.0}
    d2_ld_daily[(d3, sym)] = {"dt": d3, "symbol": sym, "open": 4.05, "high": 4.05, "low": 4.05, "close": 4.05, "pre_close": 4.50}
    d2_ld_lim = dict(inp_wk.limits_by_key)
    d2_ld_lim[(d2, sym)] = {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0}
    d2_ld_st = dict(inp_wk.status_by_key)
    d2_ld_st[(d3, sym)] = {"dt": d3, "symbol": sym, "is_suspended": False, "is_delisting": False}
    d2_ld_ca = {(d3, sym): {"symbol": sym, "ex_date": d3, "cash_per_share": 0.0, "stock_per_share": 1.0, "rights_per_share": 0.0}}
    m_d2_ld = pl.DataFrame([
        {**_bar(sym, d2, time(11, 25), o=9.0, h=9.0, l=9.0, c=9.0), "visible_at": datetime.combine(d2, time(11, 25)), "_ts_subsec_nonzero": False},
        {**_bar(sym, d2, time(14, 25), o=9.0, h=9.0, l=9.0, c=9.0), "visible_at": datetime.combine(d2, time(14, 25)), "_ts_subsec_nonzero": False},
        {**_bar(sym, d2, time(14, 26), o=9.0, h=9.0, l=9.0, c=9.0), "visible_at": datetime.combine(d2, time(14, 26)), "_ts_subsec_nonzero": False},
        {**_bar(sym, d2, time(15, 0), o=9.0, h=9.0, l=9.0, c=9.0), "visible_at": datetime.combine(d2, time(15, 0)), "_ts_subsec_nonzero": False},
    ])
    inp_split_fm = replace(
        inp_wk,
        sessions=[d1, d2, d3],
        daily_by_key=d2_ld_daily,
        limits_by_key=d2_ld_lim,
        status_by_key=d2_ld_st,
        actions_by_key=d2_ld_ca,
        minute_by_day={**inp_wk.minute_by_day, d2: m_d2_ld},
        minute_partition_days={d1, d2},
    )
    r_sfm = simulate_stage4_lot_exit(
        inp_split_fm, symbol=sym, entry_date=d1, entry_price=10.0,
        initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(max_hold_sessions=1, slippage_rate=0.0),
        max_exit_session=d3,
    )
    assert r_sfm.status == "forced_mtm"
    assert r_sfm.remaining_qty == 200
    assert r_sfm.daily_position_value[d3] == pytest.approx(810.0)
    assert r_sfm.mtm_terminal_value == pytest.approx(810.0)

    # H5-04: Afternoon ts=NULL row at visible_at=14:25 MUST NOT erase valid 09:36 VWAP fill
    vwap_causal_rows = [
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 31)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 31)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 32)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 32)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 33)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 33)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 34)), "open": 10.8, "high": 10.8, "low": 10.8, "close": 10.8, "volume": 10.0, "amount": 10800.0, "visible_at": datetime.combine(d2, time(9, 34)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 35)), "open": 10.5, "high": 10.6, "low": 10.4, "close": 10.4, "volume": 10.0, "amount": 10500.0, "visible_at": datetime.combine(d2, time(9, 35)), "_ts_subsec_nonzero": False},
        {"symbol": sym, "ts": datetime.combine(d2, time(9, 36)), "open": 10.35, "high": 10.4, "low": 10.3, "close": 10.35, "volume": 10.0, "amount": 10350.0, "visible_at": datetime.combine(d2, time(9, 36)), "_ts_subsec_nonzero": False},
        # Future afternoon corrupt row with ts=NULL at visible_at=14:25
        {"symbol": sym, "ts": None, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 10.0, "amount": 10000.0, "visible_at": datetime.combine(d2, time(14, 25)), "_ts_subsec_nonzero": False},
    ]
    r_vw_c = simulate_stage4_lot_exit(
        replace(inp_split_fm, minute_by_day={**inp_split_fm.minute_by_day, d2: pl.DataFrame(vwap_causal_rows)}),
        symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(exit_policy="vwap_trail_stop_next_min", slippage_rate=0.0),
    )
    assert r_vw_c.status == "closed"
    assert r_vw_c.fills[0].exec_visible_at == datetime.combine(d2, time(9, 36))

    # M5-02 & M5-03: Stage4ExitConfig rejects bool/float/NaN max_hold_sessions; CLI rejects bad args
    with pytest.raises(ValueError, match="integer >= 1"):
        Stage4ExitConfig(max_hold_sessions=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="integer >= 1"):
        Stage4ExitConfig(max_hold_sessions=float("inf"))  # type: ignore[arg-type]

    # B5-01: CLI accepts upstream parquet with unselected rows having gate_rank=NULL
    from scripts.research_limit_up_stage4 import main as stage4_cli_main

    preds_p = tmp_path / "preds_r5.parquet"
    pl.DataFrame({
        "split": ["TEST", "TEST"],
        "variant": ["v2", "v2"],
        "prediction_date": [d0, d0],
        "target_session": [d1, d1],
        "symbol": [sym, "600002.SH"],
        "utility": [0.05, 0.01],
        "sentiment_regime": ["neutral", "neutral"],
        "gate_rank": [1, None],
        "selected_for_trade": [True, False],
        "outcome_filled": [True, False],
        "outcome_entry_price": [10.0, None],
    }).write_parquet(preds_p)
    out_dir = tmp_path / "out_r5"
    rc = stage4_cli_main([
        "--warehouse", str(wh_wk),
        "--predictions-parquet", str(preds_p),
        "--out", str(out_dir),
        "--variant", "v2",
        "--splits", "TEST",
        "--bootstrap-samples", "20",
    ])
    assert rc == 0
    with pytest.raises(ValueError, match="--initial-capital"):
        stage4_cli_main([
            "--warehouse", str(wh_wk),
            "--predictions-parquet", str(preds_p),
            "--out", str(out_dir),
            "--initial-capital", "nan",
        ])


def test_paid_source_double_shifted_visible_at_and_intraday_flat_zero_vol_and_vwap_oddlot_tol(
    tmp_path: Path,
) -> None:
    """Regressions from prod read-only Step-0 diagnosis (#820):
    1. Historical 'paid' partitions with right-edge ts (11:30/13:01/15:00) and visible_at=ts+1m
       must normalize visible_at back to ts without corrupting 14:25 exits.
    2. Mid-session flat zero-volume limit-locked bars (vol=0, amt=0, o=h=l=c) must not corrupt 14:25.
    3. Realistic A-share odd-lot rounding (~0.01 CNY implied VWAP above high) must be accepted,
       while 100x unit mismatch still fails closed.
    """
    d0, d1, d2 = date(2025, 7, 4), date(2025, 7, 7), date(2025, 7, 8)
    sym = "603676.SH"
    _build_wh(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.5, "high": 11.0, "low": 10.2, "close": 10.6, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(tmp_path, d1, [_bar(sym, d1, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0)])

    # Write a 'paid'-style doubly-shifted partition on d2 (ts includes 11:30, 13:01, 15:00; visible_at = ts + 1m)
    # including a mid-session flat zero-volume limit-locked bar at 13:58!
    rows_d2 = [
        {"symbol": sym, "ts": datetime.combine(d2, time(11, 25)), "visible_at": datetime.combine(d2, time(11, 26)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 10.0, "amount": 11000.0},
        {"symbol": sym, "ts": datetime.combine(d2, time(11, 30)), "visible_at": datetime.combine(d2, time(11, 31)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 10.0, "amount": 11000.0},
        {"symbol": sym, "ts": datetime.combine(d2, time(13, 1)), "visible_at": datetime.combine(d2, time(13, 2)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 10.0, "amount": 11000.0},
        {"symbol": sym, "ts": datetime.combine(d2, time(13, 58)), "visible_at": datetime.combine(d2, time(13, 59)), "open": 11.0, "high": 11.0, "low": 11.0, "close": 11.0, "volume": 0.0, "amount": 0.0},
        {"symbol": sym, "ts": datetime.combine(d2, time(14, 25)), "visible_at": datetime.combine(d2, time(14, 26)), "open": 10.6, "high": 10.7, "low": 10.5, "close": 10.6, "volume": 10.0, "amount": 10600.0},
        {"symbol": sym, "ts": datetime.combine(d2, time(14, 26)), "visible_at": datetime.combine(d2, time(14, 27)), "open": 10.55, "high": 10.6, "low": 10.5, "close": 10.55, "volume": 10.0, "amount": 10550.0},
        {"symbol": sym, "ts": datetime.combine(d2, time(15, 0)), "visible_at": datetime.combine(d2, time(15, 1)), "open": 10.6, "high": 10.6, "low": 10.6, "close": 10.6, "volume": 10.0, "amount": 10600.0},
    ]
    p_d2 = tmp_path / "bar_minute_1m" / "year=2025" / "date=20250708" / "part.parquet"
    p_d2.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows_d2).write_parquet(p_d2)

    cands = pl.DataFrame({"prediction_date": [d0], "target_session": [d1], "symbol": [sym]})
    inp = preload_stage4_inputs(tmp_path, cands)
    res = simulate_stage4_lot_exit(
        inp, symbol=sym, entry_date=d1, entry_price=10.0, initial_qty=100, committed=1005.0,
        config=Stage4ExitConfig(exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0),
    )
    assert res.status == "closed"
    assert res.exit_reason == "two_stage_1425_next_min_exit"
    assert res.fills[0].fill_price == pytest.approx(10.55)

    # VWAP odd-lot tolerance: implied_px = 10.8104 vs high=10.80 (+0.0104 CNY) passes; 100x fails
    from qsys.research.limit_up_v2.stage4_exit import _validate_single_vwap_minute_bar

    df_odd = pl.DataFrame([{
        "symbol": sym, "ts": datetime.combine(d2, time(9, 31)), "visible_at": datetime.combine(d2, time(9, 31)),
        "open": 10.78, "high": 10.80, "low": 10.75, "close": 10.79,
        "volume": 500.0, "amount": 540_520.0, "_ts_subsec_nonzero": False,
    }])
    bar_ok, _, _, cor_ok = _validate_single_vwap_minute_bar(df_odd, d2, sym, time(9, 31), 9.0, 11.0)
    assert cor_ok is False and bar_ok is not None

    df_100x = df_odd.with_columns((pl.col("amount") * 100.0).alias("amount"))
    _, _, _, cor_bad = _validate_single_vwap_minute_bar(df_100x, d2, sym, time(9, 31), 9.0, 11.0)
    assert cor_bad is True

    # Left-label partition containing ts=13:00 (even with a 15:00 auction row) MUST NOT shift visible_at back
    from qsys.research.limit_up_v2.outcomes import _load_day_minute_bars

    p_left = tmp_path / "bar_minute_1m" / "year=2025" / "date=20250709" / "part.parquet"
    p_left.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame([
        {"symbol": sym, "ts": datetime(2025, 7, 9, 13, 0), "visible_at": datetime(2025, 7, 9, 13, 1), "open": 10.5, "high": 10.6, "low": 10.4, "close": 10.5, "volume": 10.0, "amount": 10500.0, "source": "paid"},
        {"symbol": sym, "ts": datetime(2025, 7, 9, 15, 0), "visible_at": datetime(2025, 7, 9, 15, 1), "open": 10.6, "high": 10.6, "low": 10.6, "close": 10.6, "volume": 10.0, "amount": 10600.0, "source": "paid"},
    ]).write_parquet(p_left)
    df_left, cor_left = _load_day_minute_bars(
        tmp_path, None, date(2025, 7, 9), [sym], time(15, 0),
        ("symbol", "ts", "open", "high", "low", "close", "volume", "amount", "visible_at"),
        read_by_visible_at=True,
    )
    assert cor_left is False
    assert df_left["visible_at"].to_list() == [datetime(2025, 7, 9, 13, 1), datetime(2025, 7, 9, 15, 1)]
