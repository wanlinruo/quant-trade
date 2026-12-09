"""Unit tests for Stage 1 (#816) strictly PIT 09:25 auction features and entry guards."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import polars as pl
import pyarrow as pa
import pytest

from qsys.backtest.entry_fill import EntryFill, EntryFillMode, MinuteBar
from qsys.backtest.slippage import FixedRateSlippage
from qsys.data import schema
from qsys.data.storage import Warehouse
from qsys.research.limit_up_v2.auction_features import (
    AUCTION_0925_FEATURES,
    attach_auction_0925_features,
    compute_auction_0925_snapshot_features,
)
from qsys.research.limit_up_v2.evaluate import EvaluationConfig, run_walk_forward_ablation
from qsys.research.limit_up_v2.features import FEATURE_COLUMNS
from qsys.research.limit_up_v2.outcomes import (
    OutcomeConfig,
    _decide_auction_gate_entry,
    _entry_minutes,
)


def test_compute_auction_0925_snapshot_features_ex_div_suspension_and_loo_leader():
    day_df = pl.DataFrame({
        "symbol": [
            "600001.SH",  # L2_A: unique leader (height 3), nuclear button -8%
            "600002.SH",  # L2_A: height 2, +5%
            "600003.SH",  # L2_A: non-limit-up yesterday, +2%
            "600004.SH",  # L2_A: suspended today -> must be excluded from all means
            "300001.SZ",  # L2_B: 20cm stock, tied height 3, +10% (ratio = 0.5)
            "300002.SZ",  # L2_B: 20cm stock, tied height 3, +4% (ratio = 0.2)
            "600009.SH",  # L2_C: sole leader (height 2), no other prev-limit-up -> leader gap None
        ],
        "open": [9.2, 10.5, 10.2, 10.0, 22.0, 20.8, 10.3],
        "pre_close": [10.0, 10.0, 10.0, 10.0, 20.0, 20.0, 10.0],
        "limit_up": [11.0, 11.0, 11.0, 11.0, 24.0, 24.0, 11.0],
        "is_suspended": [False, False, False, True, False, False, False],
        "prev_is_limit_up": [True, True, False, True, True, True, True],
        "prev_limit_times": [3, 2, None, 4, 3, 3, 2],
        "l2_code": ["L2_A", "L2_A", "L2_A", "L2_A", "L2_B", "L2_B", "L2_C"],
    })

    out = compute_auction_0925_snapshot_features(day_df)
    by_sym = {r["symbol"]: r for r in out.to_dicts()}

    # Suspended stock gets None individual gap and is excluded from averages
    assert by_sym["600004.SH"]["auction_gap"] is None
    assert by_sym["600004.SH"]["auction_to_limit_up_ratio"] is None

    # 10cm vs 20cm unified scale
    assert by_sym["600002.SH"]["auction_gap"] == pytest.approx(0.05)
    assert by_sym["600002.SH"]["auction_to_limit_up_ratio"] == pytest.approx(0.50)
    assert by_sym["300001.SZ"]["auction_gap"] == pytest.approx(0.10)
    assert by_sym["300001.SZ"]["auction_to_limit_up_ratio"] == pytest.approx(0.50)

    # L2_A active gaps: -0.08, +0.05, +0.02 -> mean = -0.01/3
    assert by_sym["600002.SH"]["l2_auction_gap_mean"] == pytest.approx((-0.08 + 0.05 + 0.02) / 3.0)
    # L2_A prev limit-up active gaps: -0.08, +0.05 -> mean = -0.015
    assert by_sym["600002.SH"]["l2_prev_limitup_auction_gap_mean"] == pytest.approx(-0.015)

    # Leave-one-out leader gap:
    # - 600002.SH & 600003.SH see 600001.SH (-0.08 nuclear button)
    assert by_sym["600002.SH"]["l2_leader_auction_gap"] == pytest.approx(-0.08)
    assert by_sym["600003.SH"]["l2_leader_auction_gap"] == pytest.approx(-0.08)
    # - 600001.SH (unique height 3) sees second-highest 600002.SH (+0.05), never self
    assert by_sym["600001.SH"]["l2_leader_auction_gap"] == pytest.approx(0.05)
    # - Tied leaders in L2_B each see the OTHER tied leader
    assert by_sym["300001.SZ"]["l2_leader_auction_gap"] == pytest.approx(0.04)
    assert by_sym["300002.SZ"]["l2_leader_auction_gap"] == pytest.approx(0.10)
    # - Sole leader in L2_C with no other prev-limit-up stock gets None
    assert by_sym["600009.SH"]["l2_leader_auction_gap"] is None

    # Market-wide active (6 active stocks, 5 positive): advance ratio = 5/6
    assert by_sym["600001.SH"]["market_auction_advance_ratio"] == pytest.approx(5.0 / 6.0)
    # Market-wide prev limit-up active (5 stocks: -0.08, +0.05, +0.10, +0.04, +0.03 -> sum=0.14)
    assert by_sym["600001.SH"]["prior_limitup_auction_gap_mean"] == pytest.approx(0.14 / 5.0)


def test_attach_auction_0925_features_strictly_pit_on_t_plus_1_mutation(tmp_path: Path):
    wh = Warehouse(tmp_path / "wh")
    pday = date(2026, 6, 1)
    tday = date(2026, 6, 2)

    def _write_daily(close_t1: float, high_t1: float, vol_t1: float) -> None:
        wh.write(
            "tushare_daily",
            pa.table(
                {
                    "dt": [pday, pday, tday, tday],
                    "symbol": ["600001.SH", "600002.SH", "600001.SH", "600002.SH"],
                    "name": ["A", "B", "A", "B"],
                    "open": [10.0, 20.0, 10.5, 20.4],
                    "high": [11.0, 22.0, high_t1, 21.0],
                    "low": [9.9, 19.8, 10.1, 19.5],
                    "close": [11.0, 22.0, close_t1, 20.0],
                    "pre_close": [10.0, 20.0, 10.0, 20.0],
                    "change": [1.0, 2.0, 0.5, 0.0],
                    "pct_change": [10.0, 10.0, 5.0, 0.0],
                    "volume": [1000.0, 1000.0, vol_t1, 1200.0],
                    "amount": [1e7, 2e7, 1.5e7, 2.4e7],
                    "factor": [1.0, 1.0, 1.0, 1.0],
                    "turnover_ratio": [5.0, 5.0, 6.0, 6.0],
                    "free_turnover_ratio": [5.0, 5.0, 6.0, 6.0],
                    "volume_ratio": [1.0, 1.0, 1.2, 1.2],
                    "pe": [10.0, 10.0, 10.0, 10.0],
                    "pe_ttm": [10.0, 10.0, 10.0, 10.0],
                    "pb": [2.0, 2.0, 2.0, 2.0],
                    "ps": [1.0, 1.0, 1.0, 1.0],
                    "ps_ttm": [1.0, 1.0, 1.0, 1.0],
                    "dividend_yield": [0.0, 0.0, 0.0, 0.0],
                    "dividend_yield_ttm": [0.0, 0.0, 0.0, 0.0],
                    "total_shares": [1e8, 1e8, 1e8, 1e8],
                    "circulating_shares": [1e8, 1e8, 1e8, 1e8],
                    "free_shares": [1e8, 1e8, 1e8, 1e8],
                    "market_cap": [1e9, 2e9, 1e9, 2e9],
                    "circulating_market_cap": [1e9, 2e9, 1e9, 2e9],
                },
                schema=schema.TUSHARE_DAILY,
            ),
            year=2026,
        )

    _write_daily(close_t1=11.0, high_t1=11.0, vol_t1=5000.0)
    wh.write(
        "price_limits_daily",
        pa.table(
            {
                "symbol": ["600001.SH", "600002.SH"],
                "dt": [tday, tday],
                "pre_close": [10.0, 20.0],  # Ex-dividend pre_close != close_T (11.0 / 22.0)
                "limit_up": [11.0, 22.0],
                "limit_down": [9.0, 18.0],
            },
            schema=schema.PRICE_LIMITS_DAILY,
        ),
        year=2026,
    )
    wh.write(
        "daily_flags",
        pa.table(
            {
                "dt": [pday, pday],
                "symbol": ["600001.SH", "600002.SH"],
                "prev_close": [10.0, 20.0],
                "adj_prev_close": [10.0, 20.0],
                "limit_up": [11.0, 22.0],
                "limit_down": [9.0, 18.0],
                "is_limit_up": [True, True],
                "is_limit_down": [False, False],
                "touched_limit_up": [True, True],
                "is_broken_board": [False, False],
                "is_first_board": [True, False],
                "limit_pct": [0.10, 0.10],
                "is_st": [False, False],
                "st_source": ["none", "none"],
            },
            schema=schema.DAILY_FLAGS,
        ),
        year=2026,
    )
    wh.write(
        "limit_list_daily",
        pa.table(
            {
                "symbol": ["600001.SH", "600002.SH"],
                "dt": [pday, pday],
                "limit_type": ["U", "U"],
                "limit_times": [1, 3],
                "open_times": [0, 0],
                "first_time": ["093500", "093000"],
                "fd_amount": [1e6, 2e6],
                "limit_amount": [None, None],
                "float_mv": [1e9, 2e9],
            },
            schema=schema.LIMIT_LIST_DAILY,
        ),
        year=2026,
    )
    wh.write(
        "industry_membership",
        pa.table(
            {
                "symbol": ["600001.SH", "600002.SH"],
                "l1_code": ["L1_1", "L1_1"],
                "l1_name": ["Tech", "Tech"],
                "l2_code": ["L2_1", "L2_1"],
                "l2_name": ["Semi", "Semi"],
                "l3_code": ["L3_1", "L3_1"],
                "l3_name": ["Chip", "Chip"],
                "in_date": [date(2020, 1, 1), date(2020, 1, 1)],
                "out_date": [None, None],
                "is_new": [True, True],
            },
            schema=schema.INDUSTRY_MEMBERSHIP,
        ),
    )

    base = pl.DataFrame({
        "prediction_date": [pday, pday],
        "target_session": [tday, tday],
        "symbol": ["600001.SH", "600002.SH"],
    })
    out1 = attach_auction_0925_features(wh.root, base, threads=1)
    by_sym = {r["symbol"]: r for r in out1.to_dicts()}
    # Ex-dividend pre_close=10.0 -> (10.5 - 10.0) / 10.0 = +0.05 (NOT (10.5 - 11.0)/11.0)
    assert by_sym["600001.SH"]["auction_gap"] == pytest.approx(0.05)
    assert by_sym["600001.SH"]["l2_leader_auction_gap"] == pytest.approx(0.02)

    # Mutate T+1 intraday high/close/volume drastically -> output must stay byte-identical (PIT)
    _write_daily(close_t1=9.0, high_t1=10.5, vol_t1=999999.0)
    out2 = attach_auction_0925_features(wh.root, base, threads=1)
    assert out1.equals(out2, null_equal=True)
    # Global FEATURE_COLUMNS remains untouched (80 dims, no 09:25 features)
    assert all(c not in FEATURE_COLUMNS for c in AUCTION_0925_FEATURES)


def test_outcomes_entry_minutes_visible_at_parity_and_instant_seal_guard():
    day = date(2025, 6, 3)
    # Match visible_at == 09:31:00 (parity with backtest/runner.py):
    # qmt 09:30-09:31 has (ts=09:31, visible_at=09:31); paid 09:30-09:31 has (ts=09:30, visible_at=09:31).
    qmt_frame = pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "ts": [datetime(2025, 6, 3, 9, 30), datetime(2025, 6, 3, 9, 31)],
        "visible_at": [datetime(2025, 6, 3, 9, 30), datetime(2025, 6, 3, 9, 31)],
        "open": [10.50, 10.60],
        "low": [10.50, 10.55],
        "volume": [100.0, 200.0],
    })
    bars = _entry_minutes(qmt_frame, day, strict=True)
    assert "600001.SH" in bars
    assert bars["600001.SH"].open == pytest.approx(10.60)
    assert bars["600001.SH"].low == pytest.approx(10.55)

    paid_frame = pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "ts": [datetime(2025, 6, 3, 9, 30), datetime(2025, 6, 3, 9, 31)],
        "visible_at": [datetime(2025, 6, 3, 9, 31), datetime(2025, 6, 3, 9, 32)],
        "open": [10.55, 10.70],
        "low": [10.50, 10.65],
        "volume": [150.0, 200.0],
    })
    paid_bars = _entry_minutes(paid_frame, day, strict=True)
    assert paid_bars["600001.SH"].open == pytest.approx(10.55)

    # Validate OutcomeConfig rejects invalid max_gap_to_limit_ratio
    for bad in (0.0, -0.1, 1.05, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="max_gap_to_limit_ratio"):
            OutcomeConfig(entry_mode="auction_limit_gate", max_gap_to_limit_ratio=bad)

    # Instant limit-up seal at 09:31 (low == limit_up) must be rejected as sealed_at_entry_bar
    cfg = OutcomeConfig(
        entry_mode="auction_limit_gate",
        gap_min=-0.02,
        gap_max=0.195,
        max_gap_to_limit_ratio=0.98,
        require_minute_entry=True,
    )
    px, qty, reason = _decide_auction_gate_entry(
        0, "600001.SH", day,
        {"open": 10.90, "pre_close": 10.0},
        11.00,
        MinuteBar(open=11.00, low=11.00),
        config=cfg,
        slippage=FixedRateSlippage(0.0005),
        entry_rule=EntryFill(EntryFillMode.CONTINUOUS),
    )
    assert px is None and qty == 0 and reason == "sealed_at_entry_bar"

    # Relative gap-to-limit ratio guard rejects +9.9% gap when max_gap_to_limit_ratio=0.98
    px2, qty2, reason2 = _decide_auction_gate_entry(
        1, "600001.SH", day,
        {"open": 10.99, "pre_close": 10.0},
        11.00,
        MinuteBar(open=10.95, low=10.90),
        config=cfg,
        slippage=FixedRateSlippage(0.0005),
        entry_rule=EntryFill(EntryFillMode.CONTINUOUS),
    )
    assert px2 is None and qty2 == 0 and reason2 == "auction_gap_ratio_above_limit"

    # strict_completeness=True + require_minute_entry=False must preserve max_gap_to_limit_ratio
    from dataclasses import replace
    strict_cfg = OutcomeConfig(
        entry_mode="auction_limit_gate",
        gap_min=-0.02,
        gap_max=0.195,
        max_gap_to_limit_ratio=0.98,
        require_minute_entry=False,
        strict_completeness=True,
    )
    eff = replace(strict_cfg, require_minute_entry=True, strict_completeness=True)
    assert eff.max_gap_to_limit_ratio == pytest.approx(0.98)


def test_evaluate_and_cli_fail_closed_when_auction_0925_used_with_overnight_mode(tmp_path: Path):
    import importlib.util

    dummy = pl.DataFrame({
        "prediction_date": [date(2026, 6, 1)],
        "target_session": [date(2026, 6, 2)],
        "split": ["VALID"],
        "symbol": ["600001.SH"],
    })
    cfg = EvaluationConfig(include_auction_0925=True)
    with pytest.raises(ValueError, match="auction_limit_gate"):
        run_walk_forward_ablation(dummy, cfg, entry_mode="overnight_limit_queue")
    with pytest.raises(ValueError, match="auction_limit_gate"):
        run_walk_forward_ablation(dummy, cfg)
    with pytest.raises(ValueError, match="missing 09:25 auction feature"):
        run_walk_forward_ablation(dummy, cfg, entry_mode="auction_limit_gate")

    cli_path = Path(__file__).resolve().parents[2] / "scripts" / "research_limit_up_v2.py"
    spec = importlib.util.spec_from_file_location("research_limit_up_v2_816", cli_path)
    assert spec is not None and spec.loader is not None
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)
    with pytest.raises(ValueError, match="auction_limit_gate"):
        cli_mod.main([
            "--warehouse", str(tmp_path),
            "--out", str(tmp_path / "out"),
            "--entry-mode", "overnight_limit_queue",
            "--include-auction-0925",
        ])
