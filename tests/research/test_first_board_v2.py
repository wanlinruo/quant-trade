from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

from qsys.research.first_board_v2.evaluate import ComparisonConfig, evaluate_dual_paths
from qsys.research.first_board_v2.funnel import (
    FunnelConfig,
    audit_warehouse_coverage,
    build_funnel_candidates,
    compute_funnel_lift,
)
from qsys.research.first_board_v2.ignition import (
    IgnitionConfig,
    _in_half_open_limit_frac,
    _validate_board_limit_band,
    simulate_path_a_early_ignition,
    simulate_path_b_intraday_breakout,
)
from qsys.research.first_board_v2.portfolio import EventPortfolioConfig, simulate_event_portfolio
from qsys.research.limit_up_v2.outcomes import (
    OutcomeConfig,
    label_counterfactual_outcomes,
    simulate_exit_from_entry,
)


def _write_part(wh: Path, table: str, df: pl.DataFrame, *, year: int) -> None:
    folder = wh / table / f"year={year}"
    folder.mkdir(parents=True, exist_ok=True)
    df.write_parquet(folder / "part.parquet")


def _write_minute(wh: Path, day: date, df: pl.DataFrame) -> None:
    folder = wh / "bar_minute_1m" / f"year={day.year}" / f"date={day:%Y%m%d}"
    folder.mkdir(parents=True, exist_ok=True)
    df.write_parquet(folder / "part.parquet")


def _build_synthetic_wh(wh: Path, *, mutate_t_plus_1: bool = False, paid_lag: bool = False) -> tuple[date, date, date]:
    """Create a minimal multi-day warehouse with 10% mainboard + 20% GEM + ST/cap guardrails."""
    # 8 consecutive trading days starting 2025-01-03 (VALID split) so LAG(5) is populated on d_pred
    days = [
        date(2025, 1, 3),
        date(2025, 1, 6), date(2025, 1, 7), date(2025, 1, 8),
        date(2025, 1, 9), date(2025, 1, 10),
        date(2025, 1, 13), date(2025, 1, 14),
    ]
    d_pred, d_target, d_exit = days[5], days[6], days[7]

    # Continuous SSE calendar covering weekend 11-12
    cal_days: list[date] = []
    cal_open: list[bool] = []
    cur = days[0]
    while cur <= days[-1]:
        cal_days.append(cur)
        cal_open.append(cur in days)
        cur += timedelta(days=1)
    _write_part(wh, "trading_calendar", pl.DataFrame({
        "dt": cal_days, "market": ["SSE"] * len(cal_days), "is_open": cal_open,
    }), year=2025)
    _write_part(wh, "market_regime", pl.DataFrame({"dt": days}), year=2025)

    # Symbols:
    # 600001.SH: eligible mainboard (10%), passes all 3 funnels
    # 600002.SH: eligible mainboard, leader in L2 (limit-up on d_pred)
    # 600003.SH: eligible mainboard, 2nd leader in L2 (limit-up on d_pred) -> triggers Funnel 1
    # 300001.SZ: eligible ChiNext/GEM (20%) -> MUST be INCLUDED with board_tier='gem_20pct'
    # 688001.SH: STAR (20%) -> MUST be excluded
    # 830001.BJ: BSE (30%) -> MUST be excluded
    # 600004.SH: circulating cap 500亿 -> MUST be excluded by cap guardrail
    # 600005.SH: is_st = None -> MUST be excluded by strict IS FALSE guard
    # 600006.SH: eligible mainboard control stock with weak flow/return -> MUST fail all 3 funnels
    # 600007.SH: eligible mainboard stock with NULL moneyflow -> MUST NOT rank 1.0 in PERCENT_RANK!
    syms = [
        "600001.SH", "600002.SH", "600003.SH", "300001.SZ", "688001.SH", "830001.BJ",
        "600004.SH", "600005.SH", "600006.SH", "600007.SH",
    ]

    bar_rows, lim_rows, flg_rows, sts_rows, val_rows, mf_rows, ll_rows = [], [], [], [], [], [], []
    for i, d in enumerate(days):
        for s in syms:
            is_20 = s.startswith(("300", "688"))
            is_30 = s.endswith(".BJ")
            lim_mult = 1.30 if is_30 else (1.20 if is_20 else 1.10)
            pre_c = 10.0
            close_px = 10.4 if (s == "600001.SH" and d == d_pred) else (11.0 if (s in {"600002.SH", "600003.SH"} and d == d_pred) else 10.0)
            amt = 2e8 if (s == "600001.SH" and d == d_pred) else 8e7
            if d == d_exit and s == "600001.SH":
                open_px, close_px = 11.2, 11.3
                pre_c = 10.4
            elif d == d_target and s == "600001.SH":
                open_px = 10.7
                close_px = 9.1 if mutate_t_plus_1 else 11.0
                pre_c = 10.4
            else:
                open_px = pre_c

            bar_rows.append({
                "dt": d, "symbol": s,
                "open": open_px, "high": max(open_px, close_px) + 0.1,
                "low": min(open_px, close_px) - 0.1, "close": close_px,
                "pre_close": pre_c, "amount": amt,
            })
            lim_rows.append({
                "dt": d, "symbol": s,
                "pre_close": pre_c,
                "limit_up": round(pre_c * lim_mult, 2),
                "limit_down": round(pre_c * (2.0 - lim_mult), 2),
            })
            is_lu = (s in {"600002.SH", "600003.SH"} and d == d_pred)
            is_fb = (s == "600001.SH" and d == d_target)
            flg_rows.append({
                "dt": d, "symbol": s,
                "touched_limit_up": is_lu or is_fb or (s == "600001.SH" and i == 1),
                "is_limit_up": is_lu or is_fb,
                "is_first_board": is_fb,
                "is_st": None if s == "600005.SH" else False,
            })
            sts_rows.append({
                "dt": d, "symbol": s,
                "is_suspended": False, "is_delisting": False,
            })
            val_rows.append({
                "dt": d, "symbol": s,
                "circulating_market_cap": 5e10 if s == "600004.SH" else 5e9,
                "turnover_ratio": 5.0,
            })
            net_mf = 4e7 if (s == "600001.SH" and d <= d_pred) else -1e7
            if mutate_t_plus_1 and d == d_target and s == "600001.SH":
                net_mf = -9e7
            if s != "600007.SH":
                mf_rows.append({
                    "dt": d, "symbol": s,
                    "net_mf_amount": net_mf,
                    "buy_lg_amount": max(net_mf, 0.0) + 1e7, "sell_lg_amount": 1e7,
                    "buy_elg_amount": 1e7, "sell_elg_amount": 0.0,
                    "buy_sm_amount": 1e6, "sell_sm_amount": 5e6,
                })
            if is_lu:
                ll_rows.append({
                    "dt": d, "symbol": s, "limit_type": "U", "limit_times": 2,
                })

    _write_part(wh, "bar_daily", pl.DataFrame(bar_rows), year=2025)
    _write_part(wh, "adjustment_factor_daily", pl.DataFrame([
        {"dt": r["dt"], "symbol": r["symbol"], "price_factor": 1.0}
        for r in bar_rows
    ]), year=2025)
    _write_part(wh, "price_limit_daily", pl.DataFrame(lim_rows), year=2025)
    _write_part(wh, "daily_flags", pl.DataFrame(flg_rows), year=2025)
    _write_part(wh, "security_status_daily", pl.DataFrame(sts_rows), year=2025)
    _write_part(wh, "valuation_daily", pl.DataFrame(val_rows), year=2025)
    _write_part(wh, "moneyflow_daily", pl.DataFrame(mf_rows), year=2025)
    _write_part(wh, "limit_list_daily", pl.DataFrame(ll_rows), year=2025)

    (wh / "industry_membership").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": syms,
        "l1_code": ["L1"] * len(syms), "l1_name": ["Tech"] * len(syms),
        "l2_code": ["L2_AI"] * len(syms), "l2_name": ["AI"] * len(syms),
        "l3_code": ["L3"] * len(syms), "l3_name": ["AI3"] * len(syms),
        "in_date": [date(2024, 1, 1)] * len(syms),
        "out_date": [None] * len(syms),
        "is_new": [True] * len(syms),
    }).write_parquet(wh / "industry_membership" / "part.parquet")

    (wh / "corporate_actions").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": pl.Series([], dtype=pl.String),
        "ex_date": pl.Series([], dtype=pl.Date),
        "cash_per_share": pl.Series([], dtype=pl.Float64),
        "stock_per_share": pl.Series([], dtype=pl.Float64),
        "rights_per_share": pl.Series([], dtype=pl.Float64),
        "rights_price": pl.Series([], dtype=pl.Float64),
    }).write_parquet(wh / "corporate_actions" / "part.parquet")

    # Intraday minutes on d_pred (tail 14:31..15:00), d_target (09:31..09:35), d_exit (11:25, 14:25)
    lag = timedelta(minutes=1) if paid_lag else timedelta(minutes=0)
    _write_minute(wh, d_pred, pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "ts": [datetime.combine(d_pred, time(14, 31)), datetime.combine(d_pred, time(15, 0))],
        "open": [10.2, 10.35], "high": [10.3, 10.45], "low": [10.15, 10.3], "close": [10.3, 10.4],
        "volume": [20000, 25000], "amount": [2.0e7, 2.5e7],
        "visible_at": [datetime.combine(d_pred, time(14, 31)) + lag, datetime.combine(d_pred, time(15, 0)) + lag],
    }))
    # On d_target (pre_close=10.4, limit_up=11.44):
    # 09:31 open=10.70 (+2.88% gap), close=10.80, amount=6e6 (vol_ratio > 7x) -> Path A triggers at visible_at!
    # 09:32 open=10.82 (QMT exec bar), close=10.95 (+5.29% -> 52.9% of limit -> Path B triggers!)
    # 09:33 open=10.98 (paid Path A exec bar / QMT Path B exec bar), close=11.10
    # 09:34 open=11.12 (paid Path B exec bar), close=11.20
    _write_minute(wh, d_target, pl.DataFrame({
        "symbol": ["600001.SH"] * 4,
        "ts": [
            datetime.combine(d_target, time(9, 31)),
            datetime.combine(d_target, time(9, 32)),
            datetime.combine(d_target, time(9, 33)),
            datetime.combine(d_target, time(9, 34)),
        ],
        "open": [10.70, 10.82, 10.98, 11.12],
        "high": [10.85, 11.00, 11.15, 11.25],
        "low": [10.68, 10.80, 10.95, 11.10],
        "close": [10.80, 10.95, 11.10, 11.20],
        "volume": [5000, 6000, 7000, 8000],
        "amount": [6e6, 7e6, 8e6, 9e6],
        "visible_at": [
            datetime.combine(d_target, time(9, 31)) + lag,
            datetime.combine(d_target, time(9, 32)) + lag,
            datetime.combine(d_target, time(9, 33)) + lag,
            datetime.combine(d_target, time(9, 34)) + lag,
        ],
    }))
    _write_minute(wh, d_exit, pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "ts": [datetime.combine(d_exit, time(11, 25)), datetime.combine(d_exit, time(14, 25))],
        "open": [11.20, 11.25], "high": [11.35, 11.35], "low": [11.15, 11.20], "close": [11.30, 11.30],
        "volume": [3000, 3000], "amount": [3.4e6, 3.4e6],
        "visible_at": [datetime.combine(d_exit, time(11, 25)) + lag, datetime.combine(d_exit, time(14, 25)) + lag],
    }))
    return d_pred, d_target, d_exit


def test_stage_a_pit_invariance_guardrails_and_oos_lift_block(tmp_path: Path):
    """PIT invariance: mutating T+1 prices/moneyflow leaves T-day funnel output bit-for-bit identical;
    Mainboard 10% + ChiNext/GEM 20% are included while STAR/BSE, oversized cap, and NULL is_st are excluded;
    compute_funnel_lift rejects TEST/OBS by default and reports board_tier slices."""
    wh_clean = tmp_path / "wh_clean"
    wh_mut = tmp_path / "wh_mut"
    d_pred, _, _ = _build_synthetic_wh(wh_clean, mutate_t_plus_1=False)
    _build_synthetic_wh(wh_mut, mutate_t_plus_1=True)

    cfg = FunnelConfig(start_date=date(2025, 1, 1), threads=1)
    u_clean = build_funnel_candidates(wh_clean, cfg)
    u_mut = build_funnel_candidates(wh_mut, cfg)

    pred_clean = u_clean.filter(pl.col("prediction_date") == d_pred)
    pred_mut = u_mut.filter(pl.col("prediction_date") == d_pred)
    # Mainboard (600001/600006/600007) + ChiNext/GEM (300001.SZ) included; STAR (688001) & BSE (830001) excluded
    assert pred_clean["symbol"].to_list() == ["300001.SZ", "600001.SH", "600006.SH", "600007.SH"]
    assert pred_clean.to_dicts() == pred_mut.to_dicts()
    row_gem = pred_clean.filter(pl.col("symbol") == "300001.SZ")
    assert row_gem["board_tier"][0] == "gem_20pct"
    row_01 = pred_clean.filter(pl.col("symbol") == "600001.SH")
    assert row_01["board_tier"][0] == "main_10pct"
    row_06 = pred_clean.filter(pl.col("symbol") == "600006.SH")
    row_07 = pred_clean.filter(pl.col("symbol") == "600007.SH")
    assert row_01["funnel_sector_sympathy"][0] is True
    assert row_01["funnel_main_force_accumulation"][0] is True
    assert row_01["funnel_limit_gene_rebound"][0] is True
    assert row_01["funnel_score"][0] == 3
    assert row_06["in_funnel"][0] is False
    # H1: NULL moneyflow must NEVER get PERCENT_RANK == 1.0 or enter funnel 2
    assert row_07["mf_3d_pct_rank"][0] is None
    assert row_07["funnel_main_force_accumulation"][0] is False

    # B4: TEST/OBS lift selection prohibited without explicit frozen reporting flag
    with pytest.raises(ValueError, match="prohibited on TEST/OBS"):
        compute_funnel_lift(u_clean, allowed_splits=("TEST",))

    lift = compute_funnel_lift(u_clean, allowed_splits=("VALID",))
    assert not lift.is_empty()
    assert set(lift["board_tier"].to_list()) == {"ALL", "main_10pct", "gem_20pct"}
    assert not audit_warehouse_coverage(wh_clean, start_date=date(2025, 1, 1)).is_empty()


def test_stage_b_causal_timeline_paid_lag_and_sealed_open_rejection(tmp_path: Path):
    """B2/B3: with paid 1-min lag (visible_at=ts+1m), 09:31 signal fills at 09:33 open (never 09:31/09:32);
    sealed open on exec_bar is strictly rejected."""
    wh_qmt = tmp_path / "wh_qmt"
    wh_paid = tmp_path / "wh_paid"
    d_pred, d_target, _ = _build_synthetic_wh(wh_qmt, paid_lag=False)
    _build_synthetic_wh(wh_paid, paid_lag=True)

    cfg_f = FunnelConfig(start_date=date(2025, 1, 1), threads=1)
    cand_qmt = build_funnel_candidates(wh_qmt, cfg_f).filter((pl.col("prediction_date") == d_pred) & pl.col("in_funnel"))
    cand_paid = build_funnel_candidates(wh_paid, cfg_f).filter((pl.col("prediction_date") == d_pred) & pl.col("in_funnel"))

    ig_cfg = IgnitionConfig()
    pa_qmt = simulate_path_a_early_ignition(wh_qmt, cand_qmt, ig_cfg)
    pa_paid = simulate_path_a_early_ignition(wh_paid, cand_paid, ig_cfg)

    # QMT: 09:31 visible at 09:31 -> fills at 09:32 open (10.82 + slippage)
    assert pa_qmt["outcome_filled"][0] is True
    assert pa_qmt["exec_at"][0] == datetime.combine(d_target, time(9, 32))
    assert pa_qmt["outcome_entry_price"][0] == pytest.approx(10.83, abs=0.01)

    # Paid: 09:31 visible at 09:32 -> MUST NOT fill at 09:31 or 09:32; fills at 09:33 open (10.98 + slippage)
    assert pa_paid["outcome_filled"][0] is True
    assert pa_paid["exec_at"][0] == datetime.combine(d_target, time(9, 33))
    assert pa_paid["outcome_entry_price"][0] == pytest.approx(10.99, abs=0.01)

    # Path B: QMT triggers on 09:32 -> fills 09:33 open; Paid triggers on 09:32 (visible 09:33) -> fills 09:34 open
    pb_qmt = simulate_path_b_intraday_breakout(wh_qmt, cand_qmt, ig_cfg)
    pb_paid = simulate_path_b_intraday_breakout(wh_paid, cand_paid, ig_cfg)
    assert pb_qmt["outcome_filled"][0] is True
    assert pb_qmt["exec_at"][0] == datetime.combine(d_target, time(9, 33))
    assert pb_paid["outcome_filled"][0] is True
    assert pb_paid["exec_at"][0] == datetime.combine(d_target, time(9, 34))

    # Sealed open on exec_bar MUST be rejected
    _write_minute(wh_qmt, d_target, pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "ts": [datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32))],
        "open": [10.70, 11.44], "high": [10.85, 11.44], "low": [10.68, 11.10], "close": [10.80, 11.20],
        "volume": [5000, 6000], "amount": [6e6, 7e6],
        "visible_at": [datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32))],
    }))
    pa_sealed = simulate_path_a_early_ignition(wh_qmt, cand_qmt, ig_cfg)
    assert pa_sealed["outcome_filled"][0] is False
    assert pa_sealed["outcome_fill_reason"][0] == "exec_open_sealed_at_limit"

    # H-R2-5: NaN amount on 09:31 bar must be rejected (never bypass vol_ratio < threshold)
    _write_minute(wh_qmt, d_target, pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "ts": [datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32))],
        "open": [10.70, 10.82], "high": [10.85, 10.90], "low": [10.68, 10.80], "close": [10.80, 10.88],
        "volume": [5000, 6000], "amount": [float("nan"), 7e6],
        "visible_at": [datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32))],
    }))
    pa_nan = simulate_path_a_early_ignition(wh_qmt, cand_qmt, ig_cfg)
    assert pa_nan["outcome_filled"][0] is False
    assert pa_nan["outcome_fill_reason"][0] == "invalid_0931_bar"

    # H5: Path B must ignore 09:30 auction bar even if its close/amount meets breakout criteria
    _write_minute(wh_qmt, d_target, pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "ts": [datetime.combine(d_target, time(9, 30)), datetime.combine(d_target, time(9, 31))],
        "open": [10.95, 10.50], "high": [11.00, 10.55], "low": [10.90, 10.45], "close": [10.95, 10.50],
        "volume": [9000, 1000], "amount": [9e6, 1e6],
        "visible_at": [datetime.combine(d_target, time(9, 30)), datetime.combine(d_target, time(9, 31))],
    }))
    pb_0930 = simulate_path_b_intraday_breakout(wh_qmt, cand_qmt, ig_cfg)
    assert pb_0930["signal_triggered"][0] is False


def test_event_portfolio_blocks_same_day_exit_unclosed_mtm_and_cross_split_backbooking():
    """B1/B2/B3/H8: same-day exit never funds same-day entry; unclosed & forced_mtm keep slots locked;
    cross-split exit never back-books returns onto entry day."""
    d1, d2, d3 = date(2025, 1, 6), date(2025, 1, 7), date(2025, 1, 8)
    trades = pl.DataFrame({
        "prediction_date": [date(2025, 1, 3), d1, d2],
        "target_session": [d1, d2, d3],
        "symbol": ["600001.SH", "600002.SH", "600003.SH"],
        "signal_triggered": [True, True, True],
        "exec_bar_start": [
            datetime.combine(d1, time(9, 31)),
            datetime.combine(d2, time(9, 31)),
            datetime.combine(d3, time(9, 31)),
        ],
        "exec_at": [
            datetime.combine(d1, time(9, 32)),
            datetime.combine(d2, time(9, 32)),
            datetime.combine(d3, time(9, 32)),
        ],
        "outcome_filled": [True, True, True],
        "outcome_exit_date": [d2, d3, date(2025, 1, 9)],
        "outcome_exit_time": [time(14, 25), time(11, 25), time(11, 25)],
        "outcome_exit_reason": ["two_stage_1425_exit", "two_stage_1125_exit", "two_stage_1125_exit"],
        "outcome_net_return": [0.05, 0.04, 0.10],
        "funnel_score": [2, 2, 2],
    })
    res = simulate_event_portfolio(
        trades,
        [d1, d2, d3],
        EventPortfolioConfig(position_weight=0.50, max_concurrent_slots=1, max_entries_per_day=1),
    )
    assert res["accepted_trades"] == 2
    assert res["rejected_for_slot"] == 1
    assert res["accepted_keys"] == [(d1.isoformat(), "600001.SH"), (d3.isoformat(), "600003.SH")]
    # B2: 600003.SH exits on 2025-01-09 (outside [d1,d2,d3]) -> carryout, MUST NOT back-book onto d3!
    assert res["carryout_trades"] == 1
    assert res["daily_returns"][d3.isoformat()] == 0.0

    # B1 & B3: forced_mark_to_market and unclosed trades MUST keep occupying slots (blocking next entry)
    locked_trades = pl.DataFrame({
        "prediction_date": [date(2025, 1, 3), d1],
        "target_session": [d1, d3],
        "symbol": ["600001.SH", "600002.SH"],
        "signal_triggered": [True, True],
        "exec_bar_start": [datetime.combine(d1, time(9, 31)), datetime.combine(d3, time(9, 31))],
        "exec_at": [datetime.combine(d1, time(9, 32)), datetime.combine(d3, time(9, 32))],
        "outcome_filled": [True, True],
        "outcome_exit_date": [d2, d3],
        "outcome_exit_time": [time(15, 0), time(11, 25)],
        "outcome_exit_reason": ["forced_mark_to_market", "two_stage_1125_exit"],
        "outcome_net_return": [-0.30, 0.05],
        "funnel_score": [2, 2],
    })
    res_locked = simulate_event_portfolio(
        locked_trades,
        [d1, d2, d3],
        EventPortfolioConfig(position_weight=0.50, max_concurrent_slots=1, max_entries_per_day=1),
    )
    assert res_locked["accepted_trades"] == 1
    assert res_locked["rejected_for_slot"] == 1
    assert res_locked["forced_mtm_trades"] == 1


def test_shared_exit_parity_and_pre_2023_08_28_stamp_duty_with_split(tmp_path: Path):
    """H5 & H7: simulate_exit_from_entry matches label_counterfactual_outcomes post-2023-08-28,
    and charges full 0.1% pre-halving stamp duty on post-split doubled qty."""
    wh = tmp_path / "wh"
    d_pred, d_target, _ = _build_synthetic_wh(wh)
    cand = pl.DataFrame({
        "prediction_date": [d_pred],
        "target_session": [d_target],
        "symbol": ["600001.SH"],
    })
    ref = label_counterfactual_outcomes(
        wh, cand, OutcomeConfig(entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold"),
    )
    shared = simulate_exit_from_entry(
        wh,
        ref.select("prediction_date", "target_session", "symbol", "outcome_entry_price", "outcome_entry_qty"),
        exit_policy="two_stage_limit_hold",
        historical_stamp_duty=True,
    )
    assert shared["outcome_exit_date"][0] == ref["outcome_exit_date"][0]
    assert shared["outcome_exit_reason"][0] == ref["outcome_exit_reason"][0]
    assert shared["outcome_net_return"][0] == pytest.approx(ref["outcome_net_return"][0], abs=1e-9)
    assert shared["outcome_exit_time"][0] == time(11, 25)

    # Pre-2023-08-28 exit with 1:1 stock split: stamp duty delta must apply to doubled post-split qty.
    wh23 = tmp_path / "wh23"
    d23_p, d23_t, d23_e = date(2023, 8, 23), date(2023, 8, 24), date(2023, 8, 25)
    _write_part(wh23, "trading_calendar", pl.DataFrame({
        "dt": [d23_p, d23_t, d23_e], "market": ["SSE"] * 3, "is_open": [True, True, True],
    }), year=2023)
    _write_part(wh23, "market_regime", pl.DataFrame({"dt": [d23_p, d23_t, d23_e]}), year=2023)
    _write_part(wh23, "daily_flags", pl.DataFrame({
        "dt": [d23_t, d23_e], "symbol": ["600001.SH", "600001.SH"],
        "touched_limit_up": [True, False], "is_limit_up": [True, False],
        "is_first_board": [True, False], "is_st": [False, False],
    }), year=2023)
    _write_part(wh23, "security_status_daily", pl.DataFrame({
        "dt": [d23_t, d23_e], "symbol": ["600001.SH", "600001.SH"],
        "is_suspended": [False, False], "is_delisting": [False, False],
    }), year=2023)
    _write_part(wh23, "bar_daily", pl.DataFrame({
        "dt": [d23_t, d23_e], "symbol": ["600001.SH", "600001.SH"],
        "open": [10.0, 5.0], "high": [10.0, 5.1], "low": [9.9, 4.9], "close": [10.0, 5.0],
        "pre_close": [9.5, 5.0],
    }), year=2023)
    _write_part(wh23, "price_limit_daily", pl.DataFrame({
        "dt": [d23_t, d23_e], "symbol": ["600001.SH", "600001.SH"],
        "pre_close": [9.5, 5.0], "limit_up": [10.45, 5.5], "limit_down": [8.55, 4.5],
    }), year=2023)
    (wh23 / "corporate_actions").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["600001.SH"], "ex_date": [d23_e],
        "cash_per_share": [0.0], "stock_per_share": [1.0],
        "rights_per_share": [0.0], "rights_price": [0.0],
    }).write_parquet(wh23 / "corporate_actions" / "part.parquet")

    entry_23 = pl.DataFrame({
        "prediction_date": [d23_p], "target_session": [d23_t], "symbol": ["600001.SH"],
        "outcome_entry_price": [10.0], "outcome_entry_qty": [1000],
    })
    res_hist = simulate_exit_from_entry(wh23, entry_23, exit_policy="next_open", historical_stamp_duty=True)
    res_post = simulate_exit_from_entry(wh23, entry_23, exit_policy="next_open", historical_stamp_duty=False)
    # 1:1 split -> 2000 shares * 5.0 = 10,000 gross; extra 0.05% stamp duty = 5.0 CNY -> ~0.0005 return delta
    assert res_post["outcome_net_return"][0] - res_hist["outcome_net_return"][0] == pytest.approx(0.0005, abs=1e-5)


def test_cli_runs_from_external_cwd_and_persists_all_artifacts(tmp_path: Path):
    """Verify scripts/research_first_board_v2.py executes cleanly from outside repo root."""
    wh = tmp_path / "wh"
    out = tmp_path / "out"
    _build_synthetic_wh(wh)
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src")
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "research_first_board_v2.py"),
            "--warehouse", str(wh),
            "--out", str(out),
            "--start-date", "2025-01-01",
            "--threads", "1",
            "--bootstrap-samples", "100",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"CLI failed: {proc.stderr}"
    for name in (
        "coverage_audit.csv",
        "stage_a_universe.parquet",
        "funnel_lift.csv",
        "path_a_trades.parquet",
        "path_b_trades.parquet",
        "comparison_verdict.json",
        "manifest.json",
    ):
        assert (out / name).is_file(), f"missing artifact {name}"
    verdict = json.loads((out / "comparison_verdict.json").read_text(encoding="utf-8"))
    assert "path_a_early_ignition" in verdict and "path_b_intraday_breakout" in verdict


def test_gem_20pct_normalized_ignition_exact_cent_boundaries_and_band_validation(tmp_path: Path):
    """H-R3-1 / M-R3-1 / M-R3-4: exact Decimal half-open boundary exclusion on 20% GEM,
    strict cents-level limit_up + limit_down band check, and ST GEM rejection."""
    # Exact cent boundary regression: 10.00 -> 11.20 is exactly 0.60 * 20% (excluded upper bound)
    assert _in_half_open_limit_frac(10.30, 10.00, 0.20, 0.15, 0.60) is True
    assert _in_half_open_limit_frac(11.19, 10.00, 0.20, 0.15, 0.60) is True
    assert _in_half_open_limit_frac(11.20, 10.00, 0.20, 0.15, 0.60) is False
    # Path B: 10.00 -> 11.70 is exactly 0.85 * 20% (excluded upper bound)
    assert _in_half_open_limit_frac(11.00, 10.00, 0.20, 0.50, 0.85) is True
    assert _in_half_open_limit_frac(11.69, 10.00, 0.20, 0.50, 0.85) is True
    assert _in_half_open_limit_frac(11.70, 10.00, 0.20, 0.50, 0.85) is False

    # Band validation: exact cents check on both limit_up and limit_down
    assert _validate_board_limit_band("300001.SZ", 10.00, 12.00, 8.00) == (True, 0.20)
    assert _validate_board_limit_band("300001.SZ", 0.12, 0.14, 0.10) == (True, 0.20)
    assert _validate_board_limit_band("300001.SZ", 10.00, 12.19, 8.00) == (False, 0.0)
    assert _validate_board_limit_band("300001.SZ", 10.00, 12.00, 9.00) == (False, 0.0)

    # End-to-end GEM 20% ignition on synthetic warehouse
    wh = tmp_path / "wh_gem"
    d_pred = date(2025, 3, 10)
    d_target = date(2025, 3, 11)
    d_exit = date(2025, 3, 12)
    _write_part(wh, "trading_calendar", pl.DataFrame({
        "market": ["SSE"] * 3,
        "dt": [d_pred, d_target, d_exit],
        "is_open": [True] * 3,
    }), year=2025)
    # 300001.SZ: normal GEM; 300002.SZ: GEM hitting exact 11.20/11.70 upper bounds; 300003.SZ: ST GEM
    syms = ["300001.SZ", "300002.SZ", "300003.SZ"]
    bar_rows, lim_rows, flg_rows, sts_rows = [], [], [], []
    for d in (d_pred, d_target, d_exit):
        for s in syms:
            bar_rows.append({
                "dt": d, "symbol": s, "open": 10.0, "high": 12.0, "low": 9.8,
                "close": 10.0 if d == d_pred else 11.8, "pre_close": 10.0, "amount": 2.4e8,
            })
            lim_rows.append({"dt": d, "symbol": s, "pre_close": 10.0, "limit_up": 12.00, "limit_down": 8.00})
            flg_rows.append({
                "dt": d, "symbol": s, "is_limit_up": False,
                "is_st": (s == "300003.SZ"), "touched_limit_up": False, "is_first_board": False,
            })
            sts_rows.append({"dt": d, "symbol": s, "is_suspended": False, "is_delisting": False})
    _write_part(wh, "bar_daily", pl.DataFrame(bar_rows), year=2025)
    _write_part(wh, "price_limit_daily", pl.DataFrame(lim_rows), year=2025)
    _write_part(wh, "daily_flags", pl.DataFrame(flg_rows), year=2025)
    _write_part(wh, "security_status_daily", pl.DataFrame(sts_rows), year=2025)

    # Minute bars on d_target:
    # 300001.SZ: 09:31 open=10.80 (+8% = 0.40*20%, Path A triggers), 09:32 open=10.85, 09:33 close=11.40 (+14% = 0.70*20%, Path B triggers), 09:34 open=11.45
    # 300002.SZ: 09:31 open=11.20 (exact 0.60*20% -> Path A EXCLUDED), 09:33 close=11.70 (exact 0.85*20% -> Path B EXCLUDED)
    _write_minute(wh, d_target, pl.DataFrame({
        "symbol": [
            "300001.SZ", "300001.SZ", "300001.SZ", "300001.SZ",
            "300002.SZ", "300002.SZ", "300002.SZ", "300002.SZ",
            "300003.SZ", "300003.SZ",
        ],
        "ts": [
            datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32)),
            datetime.combine(d_target, time(9, 33)), datetime.combine(d_target, time(9, 34)),
            datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32)),
            datetime.combine(d_target, time(9, 33)), datetime.combine(d_target, time(9, 34)),
            datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32)),
        ],
        "open": [10.80, 10.85, 11.10, 11.45, 11.20, 11.25, 11.50, 11.72, 10.80, 10.85],
        "high": [10.90, 10.95, 11.45, 11.55, 11.25, 11.30, 11.72, 11.75, 10.90, 10.95],
        "low": [10.75, 10.80, 11.05, 11.40, 11.15, 11.20, 11.45, 11.68, 10.75, 10.80],
        "close": [10.85, 10.90, 11.40, 11.50, 10.90, 10.95, 11.70, 11.74, 10.85, 10.90],
        "volume": [4000] * 10,
        "amount": [4.5e6] * 10,
        "visible_at": [
            datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32)),
            datetime.combine(d_target, time(9, 33)), datetime.combine(d_target, time(9, 34)),
            datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32)),
            datetime.combine(d_target, time(9, 33)), datetime.combine(d_target, time(9, 34)),
            datetime.combine(d_target, time(9, 31)), datetime.combine(d_target, time(9, 32)),
        ],
    }))
    _write_minute(wh, d_exit, pl.DataFrame({
        "symbol": ["300001.SZ", "300001.SZ"],
        "ts": [datetime.combine(d_exit, time(11, 25)), datetime.combine(d_exit, time(14, 25))],
        "open": [11.90, 11.90], "high": [11.95, 11.95], "low": [11.80, 11.80], "close": [11.85, 11.85],
        "volume": [3000, 3000], "amount": [3.6e6, 3.6e6],
        "visible_at": [datetime.combine(d_exit, time(11, 25)), datetime.combine(d_exit, time(14, 25))],
    }))

    cands = pl.DataFrame({
        "prediction_date": [d_pred] * 3,
        "target_session": [d_target] * 3,
        "symbol": syms,
        "board_tier": ["gem_20pct"] * 3,
        "amount": [2.4e8] * 3,
        "in_funnel": [True] * 3,
        "funnel_score": [2, 2, 2],
    })
    res_a = simulate_path_a_early_ignition(wh, cands, IgnitionConfig())
    res_b = simulate_path_b_intraday_breakout(wh, cands, IgnitionConfig())

    a_map = {r["symbol"]: r for r in res_a.to_dicts()}
    b_map = {r["symbol"]: r for r in res_b.to_dicts()}
    assert a_map["300001.SZ"]["signal_triggered"] is True and a_map["300001.SZ"]["outcome_filled"] is True
    assert a_map["300002.SZ"]["signal_triggered"] is False
    assert a_map["300002.SZ"]["outcome_fill_reason"] == "gap_outside_range"
    assert a_map["300003.SZ"]["outcome_fill_reason"] == "ineligible_target_status"

    assert b_map["300001.SZ"]["signal_triggered"] is True and b_map["300001.SZ"]["outcome_filled"] is True
    assert b_map["300002.SZ"]["signal_triggered"] is False
    assert b_map["300003.SZ"]["outcome_fill_reason"] == "ineligible_target_status"


def test_board_tier_split_isolation_shared_calendar_and_missing_col_fail_closed(tmp_path: Path):
    """H-R3-2 / M-R3-3: triggered_signals is split-scoped, by_board_tier shares the full split
    calendar even when one tier appears late, and missing board_tier on non-empty trades fails closed."""
    wh = tmp_path / "wh_tier"
    d_v1, d_v2, d_v3 = date(2025, 3, 10), date(2025, 3, 11), date(2025, 3, 12)
    d_t1, d_t2 = date(2025, 7, 1), date(2025, 7, 2)
    _write_part(wh, "trading_calendar", pl.DataFrame({
        "market": ["SSE"] * 5,
        "dt": [d_v1, d_v2, d_v3, d_t1, d_t2],
        "is_open": [True] * 5,
    }), year=2025)

    # main_10pct appears on all 3 VALID sessions; gem_20pct only appears on the last VALID session d_v3
    universe = pl.DataFrame({
        "prediction_date": [d_v1, d_v2, d_v2, d_t1],
        "target_session": [d_v1, d_v2, d_v3, d_t1],
        "symbol": ["600001.SH", "600001.SH", "300001.SZ", "300001.SZ"],
        "board_tier": ["main_10pct", "main_10pct", "gem_20pct", "gem_20pct"],
        "split": ["VALID", "VALID", "VALID", "TEST"],
    })
    trades = pl.DataFrame({
        "prediction_date": [d_v1, d_v2, d_t1],
        "target_session": [d_v1, d_v3, d_t1],
        "symbol": ["600001.SH", "300001.SZ", "300001.SZ"],
        "board_tier": ["main_10pct", "gem_20pct", "gem_20pct"],
        "signal_triggered": [True, True, True],
        "outcome_filled": [True, True, True],
        "exec_bar_start": [
            datetime.combine(d_v1, time(9, 31)),
            datetime.combine(d_v3, time(9, 31)),
            datetime.combine(d_t1, time(9, 31)),
        ],
        "exec_at": [
            datetime.combine(d_v1, time(9, 32)),
            datetime.combine(d_v3, time(9, 32)),
            datetime.combine(d_t1, time(9, 32)),
        ],
        "outcome_exit_date": [d_v2, d_v3, d_t2],
        "outcome_exit_reason": ["exit_next_open", "exit_next_open", "exit_next_open"],
        "outcome_net_return": [0.05, 0.08, 0.04],
        "funnel_score": [2, 2, 2],
    })

    # Direct portfolio check: VALID split must only count VALID triggered_signals (2, NOT 3)
    valid_res = simulate_event_portfolio(trades, [d_v1, d_v2, d_v3], EventPortfolioConfig())
    assert valid_res["triggered_signals"] == 2

    res = evaluate_dual_paths(
        universe,
        trades,
        trades,
        warehouse=wh,
        comparison_config=ComparisonConfig(bootstrap_samples=50),
    )
    gem_valid = res["by_board_tier"]["gem_20pct"]["path_a_early_ignition"]["VALID"]
    all_valid = res["path_a_early_ignition"]["metrics"]["VALID"]
    # Shared split calendar (3 sessions, NOT shortened to 1) & split-scoped triggered_signals (1, NOT 2)
    assert res["by_board_tier"]["gem_20pct"]["replay_mode"] == "standalone_full_slots"
    assert gem_valid["sessions"] == all_valid["sessions"] == 3
    assert gem_valid["triggered_signals"] == 1

    # Fail-closed when non-empty trades lack board_tier column
    with pytest.raises(ValueError, match="missing required 'board_tier'"):
        evaluate_dual_paths(
            universe,
            trades.drop("board_tier"),
            trades,
            warehouse=wh,
            comparison_config=ComparisonConfig(bootstrap_samples=50),
        )
