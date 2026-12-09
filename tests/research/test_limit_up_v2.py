from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from qsys.research.limit_up_v2.evaluate import (
    EvaluationConfig,
    VARIANT_LEGACY,
    VARIANT_LEGACY_GATED,
    VARIANT_V2_SEAL,
    VARIANT_V2_UTILITY,
    build_verdict,
    purge_before_cutoff,
    run_walk_forward_ablation,
    summarise_ablation,
    tier_breakdown,
)
from qsys.research.limit_up_v2.features import (
    FEATURE_COLUMNS,
    INTRADAY_MICRO_FEATURES,
    TIER_COLUMN,
    V2DatasetConfig,
    materialise_dataset,
    parse_first_seal_minutes,
)
from qsys.research.limit_up_v2.models import (
    GatePolicy,
    MultiHeadLimitUpExpert,
    apply_regime_gate,
    classify_regime_series,
    compute_time_decay_weights,
)
from qsys.research.limit_up_v2.outcomes import (
    OutcomeConfig,
    label_counterfactual_outcomes,
)


def _sessions(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _write_partitioned(root: Path, dataset: str, frame: pl.DataFrame, year: int = 2023) -> None:
    folder = root / dataset / f"year={year}"
    folder.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(folder / "part.parquet")


def _write_minute_two_level(root: Path, frame: pl.DataFrame) -> None:
    """Write canonical two-level ``bar_minute_1m/year=YYYY/date=YYYYMMDD/part.parquet``."""
    if frame.is_empty():
        return
    with_day = frame.with_columns(pl.col("ts").dt.date().alias("_day"))
    for (day,), group in with_day.partition_by("_day", as_dict=True).items():
        folder = root / "bar_minute_1m" / f"year={day.year}" / f"date={day:%Y%m%d}"
        folder.mkdir(parents=True, exist_ok=True)
        group.drop("_day").write_parquet(folder / "part.parquet")


def _build_synthetic_warehouse(root: Path, *, mutate_t_plus_1: bool = False) -> list[date]:
    """Create a schema-complete synthetic warehouse with two-level minute partitions."""
    days = _sessions(date(2023, 1, 2), 72)
    symbols = ["600001.SH", "600002.SH", "600003.SH", "300001.SZ"]
    boards = ["main", "main", "main", "gem"]

    bars: list[dict[str, object]] = []
    flags: list[dict[str, object]] = []
    limits: list[dict[str, object]] = []
    statuses: list[dict[str, object]] = []
    limit_list: list[dict[str, object]] = []
    moneyflow: list[dict[str, object]] = []
    regimes: list[dict[str, object]] = []
    minutes: list[dict[str, object]] = []

    for i, day in enumerate(days):
        regimes.append({
            "dt": day,
            "limit_up_count": 30 + (i % 5),
            "limit_down_count": 5,
            "limit_up_down_ratio": 6.0,
            "touched_limit_up_count": 40,
            "broken_board_count": 10,
            "broken_board_rate": 0.25,
            "first_board_count": 20,
            "market_advance_ratio": 0.55,
            "market_median_return_1d": 0.005,
            "market_total_money": 8e11,
            "prior_limitup_nextday_return_mean": 0.015,
            "prior_limitup_nextday_return_median": 0.01,
            "valid_stock_count": 4000,
            "index_ma20_slope_5d": 0.01,
        })
        for s_idx, sym in enumerate(symbols):
            pre_close = 10.0 + s_idx
            limit_up = round(pre_close * 1.10, 2)
            limit_down = round(pre_close * 0.90, 2)
            open_p = round(pre_close * 1.01, 2)
            high_p = round(pre_close * 1.03, 2)
            low_p = round(pre_close * 0.99, 2)
            close_p = round(pre_close * 1.02, 2)
            is_lu = False
            is_fb = False
            touched = False
            is_st = False

            if i == 61 and sym in {"600001.SH", "600002.SH", "600003.SH"}:
                is_lu = True
                touched = True
                close_p = high_p = limit_up
                open_p = round(pre_close * 1.02, 2)
                low_p = round(pre_close * 1.01, 2)
            elif i == 61 and sym == "300001.SZ":
                # Broken board on prediction day (should NOT enter seal_strength_rank)
                touched = True
                is_lu = False
                high_p = limit_up
                close_p = round(pre_close * 1.05, 2)
            elif i == 62:
                if sym == "600001.SH":
                    open_p = high_p = low_p = close_p = limit_up
                    is_lu = touched = True
                elif sym == "600002.SH":
                    open_p = round(pre_close * 1.03, 2)
                    low_p = round(pre_close * 1.01, 2)
                    high_p = close_p = limit_up
                    is_lu = touched = True
                elif sym == "600003.SH":
                    open_p = high_p = limit_up
                    low_p = round(pre_close * 1.04, 2)
                    close_p = round(pre_close * 1.05, 2)
                    touched = True
                    is_lu = False
                elif sym == "300001.SZ":
                    open_p = round(pre_close * 1.02, 2)
                    low_p = round(pre_close * 1.00, 2)
                    high_p = round(pre_close * 1.07, 2)
                    close_p = round(pre_close * 1.06, 2)
            elif i == 63 and sym == "600003.SH":
                open_p = low_p = close_p = limit_down
                high_p = round(pre_close * 0.92, 2)
            elif i == 64 and sym == "600003.SH":
                open_p = round(pre_close * 0.95, 2)
                low_p = round(pre_close * 0.94, 2)
                high_p = round(pre_close * 0.98, 2)
                close_p = round(pre_close * 0.97, 2)

            if mutate_t_plus_1 and i == 62:
                close_p = round(close_p * 1.05, 2)

            amount = 5e8 * (1 + s_idx * 0.2)
            bars.append({
                "dt": day, "symbol": sym,
                "open": open_p, "high": high_p, "low": low_p, "close": close_p,
                "pre_close": pre_close, "volume": 100_000.0, "amount": amount,
                "factor": 1.0, "turnover_ratio": 5.0 + s_idx,
                "free_turnover_ratio": 6.0 + s_idx, "volume_ratio": 1.5,
                "market_cap": 1e10, "circulating_market_cap": 5e9,
            })
            flags.append({
                "dt": day, "symbol": sym,
                "is_limit_up": is_lu, "touched_limit_up": touched,
                "is_broken_board": touched and not is_lu,
                "is_first_board": is_fb, "is_st": is_st,
                "limit_up": limit_up, "limit_down": limit_down,
            })
            limits.append({
                "dt": day, "symbol": sym, "pre_close": pre_close,
                "limit_up": limit_up, "limit_down": limit_down,
            })
            statuses.append({
                "dt": day, "symbol": sym, "is_suspended": False, "is_delisting": False,
            })
            if is_lu or (touched and not is_lu):
                limit_list.append({
                    "symbol": sym, "dt": day,
                    "limit_type": "U" if is_lu else "Z",
                    "limit_times": (s_idx + 1) if is_lu else 0,
                    "open_times": 0 if s_idx == 0 else 2,
                    "first_time": "93500" if s_idx == 0 else ("131500" if s_idx == 1 else "0"),
                    "fd_amount": (2e8 * (s_idx + 1)) if is_lu else 0.0,
                    "limit_amount": 0.0,
                    "float_mv": 5e9,
                })
            mf_mult = 9.0 if (mutate_t_plus_1 and i == 62) else 1.0
            moneyflow.append({
                "symbol": sym, "dt": day,
                "buy_sm_vol": 100.0, "buy_sm_amount": 1e7,
                "sell_sm_vol": 120.0, "sell_sm_amount": 1.2e7,
                "buy_md_vol": 100.0, "buy_md_amount": 2e7,
                "sell_md_vol": 100.0, "sell_md_amount": 2e7,
                "buy_lg_vol": 200.0, "buy_lg_amount": 5e7 * mf_mult,
                "sell_lg_vol": 100.0, "sell_lg_amount": 2e7,
                "buy_elg_vol": 300.0, "buy_elg_amount": 8e7 * mf_mult,
                "sell_elg_vol": 100.0, "sell_elg_amount": 1e7,
                "net_mf_vol": 380.0, "net_mf_amount": 9.8e7 * mf_mult,
            })
            if i == 61:
                for hh, mm, px, amt in (
                    (9, 31, open_p, 1e8),
                    (10, 0, round((open_p + close_p) / 2, 2), 1.5e8),
                    (14, 30, round(close_p * 0.99, 2), 1e8),
                    (15, 0, close_p, 1.5e8),
                ):
                    ts = datetime.combine(day, time(hh, mm))
                    minutes.append({
                        "symbol": sym, "ts": ts, "open": px, "high": px,
                        "low": px, "close": px, "volume": 1000.0,
                        "amount": amt, "source": "qmt", "visible_at": ts,
                    })
            elif i == 62 and sym == "300001.SZ":
                # 09:31 entry minute for auction_limit_gate
                ts = datetime.combine(day, time(9, 31))
                minutes.append({
                    "symbol": sym, "ts": ts, "open": open_p, "high": round(open_p * 1.01, 2),
                    "low": open_p, "close": round(open_p * 1.005, 2),
                    "volume": 1000.0, "amount": 5e7, "source": "qmt", "visible_at": ts,
                })
            elif i == 63 and sym == "600002.SH":
                # 11:25 red and unsealed -> triggers two_stage_1125_exit
                ts_1125 = datetime.combine(day, time(11, 25))
                minutes.append({
                    "symbol": sym, "ts": ts_1125, "open": 11.40, "high": 11.50,
                    "low": 11.35, "close": 11.45,
                    "volume": 1000.0, "amount": 5e7, "source": "qmt", "visible_at": ts_1125,
                })
            elif i == 63 and sym == "300001.SZ":
                # Only morning bar (11:30) present, NO afternoon bar -> 14:25 must NOT reuse 11:30
                ts_1130 = datetime.combine(day, time(11, 30))
                minutes.append({
                    "symbol": sym, "ts": ts_1130, "open": 12.80, "high": 12.80,
                    "low": 12.80, "close": 12.80,
                    "volume": 1000.0, "amount": 5e7, "source": "qmt", "visible_at": ts_1130,
                })

    (root / "instruments").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "name": [f"Stock{i}" for i in range(len(symbols))],
        "board": boards,
        "as_of": [days[-1]] * len(symbols),
    }).write_parquet(root / "instruments" / "part.parquet")

    (root / "industry_membership").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "l1_code": ["801010", "801010", "801010", "801020"],
        "l1_name": ["L1A", "L1A", "L1A", "L1B"],
        "l2_code": ["801011", "801011", "801011", "801021"],
        "l2_name": ["L2A", "L2A", "L2A", "L2B"],
        "l3_code": ["8010111", "8010111", "8010111", "8010211"],
        "l3_name": ["L3A", "L3A", "L3A", "L3B"],
        "in_date": [date(2020, 1, 1)] * len(symbols),
        "out_date": [None] * len(symbols),
        "is_new": [True] * len(symbols),
    }, schema_overrides={"out_date": pl.Date}).write_parquet(
        root / "industry_membership" / "part.parquet"
    )

    (root / "corporate_actions").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": pl.Series([], dtype=pl.String),
        "ex_date": pl.Series([], dtype=pl.Date),
        "cash_per_share": pl.Series([], dtype=pl.Float64),
        "stock_per_share": pl.Series([], dtype=pl.Float64),
        "rights_per_share": pl.Series([], dtype=pl.Float64),
        "rights_price": pl.Series([], dtype=pl.Float64),
    }).write_parquet(root / "corporate_actions" / "part.parquet")

    _write_partitioned(root, "tushare_daily", pl.DataFrame(bars))
    _write_partitioned(root, "bar_daily", pl.DataFrame(bars))
    _write_partitioned(root, "daily_flags", pl.DataFrame(flags))
    _write_partitioned(root, "price_limit_daily", pl.DataFrame(limits))
    _write_partitioned(root, "security_status_daily", pl.DataFrame(statuses))
    _write_partitioned(root, "limit_list_daily", pl.DataFrame(limit_list))
    _write_partitioned(root, "moneyflow_daily", pl.DataFrame(moneyflow))
    _write_partitioned(root, "market_regime", pl.DataFrame(regimes))
    _write_minute_two_level(root, pl.DataFrame(minutes))
    return days


def test_parse_first_seal_minutes_handles_observed_formats():
    assert parse_first_seal_minutes("92500") == 0.0
    assert parse_first_seal_minutes("93500") == 5.0
    assert parse_first_seal_minutes("100000") == 30.0
    assert parse_first_seal_minutes("113000") == 120.0
    assert parse_first_seal_minutes("130000") == 120.0
    assert parse_first_seal_minutes("143000") == 210.0
    assert parse_first_seal_minutes("150003") == 240.0
    assert parse_first_seal_minutes("0") is None
    assert parse_first_seal_minutes("") is None
    assert parse_first_seal_minutes(None) is None


def test_pit_features_two_level_minutes_and_seal_rank_exclusion(tmp_path: Path):
    wh_clean = tmp_path / "wh_clean"
    wh_mutated = tmp_path / "wh_mutated"
    days = _build_synthetic_warehouse(wh_clean, mutate_t_plus_1=False)
    _build_synthetic_warehouse(wh_mutated, mutate_t_plus_1=True)

    pred_day = days[61]
    cfg_cont = V2DatasetConfig(
        pool="continuation",
        history_start=days[0],
        feature_start=pred_day,
        feature_end=pred_day,
        min_observations=60,
        threads=1,
    )
    out_clean = tmp_path / "cont_clean.parquet"
    out_mut = tmp_path / "cont_mut.parquet"
    materialise_dataset(wh_clean, out_clean, cfg_cont)
    materialise_dataset(wh_mutated, out_mut, cfg_cont)

    df_clean = pl.read_parquet(out_clean).sort("symbol")
    df_mut = pl.read_parquet(out_mut).sort("symbol")

    assert df_clean["symbol"].to_list() == ["600001.SH", "600002.SH", "600003.SH"]
    assert set(df_clean[TIER_COLUMN].to_list()) == {"1to2", "2to3", "3plus"}

    # P0-1: two-level bar_minute_1m must populate all 4 intraday microstructure features
    for col in INTRADAY_MICRO_FEATURES:
        assert df_clean[col].null_count() == 0, f"intraday feature {col} unexpectedly NULL"

    # Mutating T+1 prices/moneyflow must leave T-day features bit-for-bit identical
    for col in FEATURE_COLUMNS:
        assert df_clean[col].to_list() == df_mut[col].to_list(), f"PIT leak in {col}"

    # P1-3: 300001.SZ (broken board Z) must NOT enter seal_strength_rank;
    # among the 3 sealed limit-up stocks, lowest fd_to_amount must have rank 0.0.
    rows_by_sym = {r["symbol"]: r for r in df_clean.iter_rows(named=True)}
    assert rows_by_sym["600001.SH"]["seal_strength_rank"] == pytest.approx(0.0)
    assert rows_by_sym["600003.SH"]["seal_strength_rank"] == pytest.approx(1.0)
    assert rows_by_sym["600001.SH"]["first_seal_minutes"] == pytest.approx(5.0)
    assert rows_by_sym["600002.SH"]["first_seal_minutes"] == pytest.approx(135.0)
    assert rows_by_sym["600003.SH"]["first_seal_minutes"] is None
    assert rows_by_sym["600003.SH"]["height_gap_to_sector_leader"] == pytest.approx(0.0)
    assert rows_by_sym["600001.SH"]["height_gap_to_sector_leader"] == pytest.approx(-2.0)

    # First-board pool contains only 300001.SZ and its fd_to_amount / seal_strength_rank are NULL
    cfg_fb = V2DatasetConfig(
        pool="first_board",
        history_start=days[0],
        feature_start=pred_day,
        feature_end=pred_day,
        min_observations=60,
        threads=1,
    )
    out_fb = tmp_path / "fb.parquet"
    materialise_dataset(wh_clean, out_fb, cfg_fb)
    df_fb = pl.read_parquet(out_fb)
    assert df_fb["symbol"].to_list() == ["300001.SZ"]
    assert df_fb["seal_strength_rank"].to_list() == [None]


def test_overnight_queue_outcomes_enforce_conservative_fills_and_sell_blocks(tmp_path: Path):
    wh = tmp_path / "wh"
    days = _build_synthetic_warehouse(wh)
    pred_day, target_day = days[61], days[62]

    candidates = pl.DataFrame({
        "prediction_date": [pred_day, pred_day, pred_day],
        "target_session": [target_day, target_day, target_day],
        "symbol": ["600001.SH", "600002.SH", "600003.SH"],
    })
    labelled = label_counterfactual_outcomes(
        wh,
        candidates,
        OutcomeConfig(
            entry_mode="overnight_limit_queue",
            exit_policy="next_open",
            slippage_rate=0.0,
        ),
    )
    by_sym = {r["symbol"]: r for r in labelled.iter_rows(named=True)}

    assert by_sym["600001.SH"]["outcome_filled"] is False
    assert by_sym["600001.SH"]["outcome_fill_reason"] == "one_price_limit_unfillable"

    assert by_sym["600002.SH"]["outcome_filled"] is True
    assert by_sym["600002.SH"]["outcome_fill_reason"] == "filled_at_auction_open"
    assert by_sym["600002.SH"]["outcome_entry_price"] == pytest.approx(round(11.0 * 1.03, 2))
    assert by_sym["600002.SH"]["outcome_exit_date"] == days[63]

    assert by_sym["600003.SH"]["outcome_filled"] is True
    assert by_sym["600003.SH"]["outcome_fill_reason"] == "filled_at_limit_after_break"
    assert by_sym["600003.SH"]["outcome_entry_price"] == pytest.approx(round(12.0 * 1.10, 2))
    assert by_sym["600003.SH"]["outcome_sell_blocked"] is True
    assert by_sym["600003.SH"]["outcome_exit_date"] == days[64]
    assert by_sym["600003.SH"]["outcome_net_return"] < 0.0
    # Entry-day intraday break low must be captured in MAE (P1-6)
    assert by_sym["600003.SH"]["outcome_mae"] < 0.0


def test_two_stage_auction_gate_afternoon_missing_and_forced_mtm(tmp_path: Path):
    wh = tmp_path / "wh"
    days = _build_synthetic_warehouse(wh)
    pred_day, target_day = days[61], days[62]

    # 1. two_stage_limit_hold: 600002.SH exits at 11:25 via two-level minute bar
    res_ts = label_counterfactual_outcomes(
        wh,
        pl.DataFrame({
            "prediction_date": [pred_day],
            "target_session": [target_day],
            "symbol": ["600002.SH"],
        }),
        OutcomeConfig(
            entry_mode="overnight_limit_queue",
            exit_policy="two_stage_limit_hold",
            slippage_rate=0.0,
        ),
    ).row(0, named=True)
    assert res_ts["outcome_exit_reason"] == "two_stage_1125_exit"
    assert res_ts["outcome_exit_price"] == pytest.approx(11.45)

    # 2. auction_limit_gate + missing afternoon minute bar on T+2 for 300001.SZ:
    # must NOT reuse 11:30 price as 14:25, must fall back explicitly to daily close.
    res_ag = label_counterfactual_outcomes(
        wh,
        pl.DataFrame({
            "prediction_date": [pred_day],
            "target_session": [target_day],
            "symbol": ["300001.SZ"],
        }),
        OutcomeConfig(
            entry_mode="auction_limit_gate",
            exit_policy="two_stage_limit_hold",
            require_minute_entry=True,
            cost_stress=0.0,
            slippage_rate=0.0,
        ),
    ).row(0, named=True)
    assert res_ag["outcome_filled"] is True
    assert res_ag["outcome_exit_reason"] == "two_stage_daily_close_fallback"
    assert res_ag["outcome_exit_price"] != pytest.approx(12.80)

    # 3. Forced mark-to-market when max_hold_sessions=1 is hit while limit-down blocked (P0-3)
    res_mtm = label_counterfactual_outcomes(
        wh,
        pl.DataFrame({
            "prediction_date": [pred_day],
            "target_session": [target_day],
            "symbol": ["600003.SH"],
        }),
        OutcomeConfig(
            entry_mode="overnight_limit_queue",
            exit_policy="next_open",
            max_hold_sessions=1,
            forced_mtm_haircut=0.05,
            slippage_rate=0.0,
        ),
    ).row(0, named=True)
    assert res_mtm["outcome_filled"] is True
    assert res_mtm["outcome_exit_reason"] == "forced_mark_to_market"
    assert res_mtm["outcome_net_return"] is not None
    assert res_mtm["outcome_net_return"] < -0.15


def test_corporate_action_equity_mae_and_short_term_dividend_tax(tmp_path: Path):
    wh = tmp_path / "wh"
    days = _build_synthetic_warehouse(wh)
    pred_day, target_day, ex_day = days[61], days[62], days[63]

    # Inject a 1-for-1 stock split + 1.0 CNY cash dividend on T+2 for 600002.SH
    pl.DataFrame({
        "symbol": ["600002.SH"],
        "ex_date": [ex_day],
        "cash_per_share": [1.0],
        "stock_per_share": [1.0],
        "rights_per_share": [0.0],
        "rights_price": [0.0],
    }).write_parquet(wh / "corporate_actions" / "part.parquet")

    # Halve T+2 bar prices for 600002.SH to reflect 1-for-1 ex-rights split
    bar_path = wh / "bar_daily" / "year=2023" / "part.parquet"
    bars = pl.read_parquet(bar_path).with_columns(
        pl.when((pl.col("symbol") == "600002.SH") & (pl.col("dt") == ex_day))
        .then(pl.col("open") * 0.5).otherwise(pl.col("open")).alias("open"),
        pl.when((pl.col("symbol") == "600002.SH") & (pl.col("dt") == ex_day))
        .then(pl.col("low") * 0.5).otherwise(pl.col("low")).alias("low"),
        pl.when((pl.col("symbol") == "600002.SH") & (pl.col("dt") == ex_day))
        .then(pl.col("close") * 0.5).otherwise(pl.col("close")).alias("close"),
    )
    bars.write_parquet(bar_path)
    lim_path = wh / "price_limit_daily" / "year=2023" / "part.parquet"
    pl.read_parquet(lim_path).with_columns(
        pl.when((pl.col("symbol") == "600002.SH") & (pl.col("dt") == ex_day))
        .then(pl.col("limit_down") * 0.5).otherwise(pl.col("limit_down")).alias("limit_down"),
    ).write_parquet(lim_path)

    res = label_counterfactual_outcomes(
        wh,
        pl.DataFrame({
            "prediction_date": [pred_day],
            "target_session": [target_day],
            "symbol": ["600002.SH"],
        }),
        OutcomeConfig(
            entry_mode="overnight_limit_queue",
            exit_policy="next_open",
            slippage_rate=0.0,
        ),
    ).row(0, named=True)
    # Equity-based MAE must NOT show a bogus ~-50% split crash (P1-5)
    assert res["outcome_mae"] > -0.15


def test_purged_walk_forward_excludes_cross_month_exits():
    frame = pl.DataFrame({
        "prediction_date": [date(2025, 3, 28), date(2025, 3, 31), date(2025, 3, 25)],
        "target_session": [date(2025, 3, 31), date(2025, 4, 1), date(2025, 3, 26)],
        "outcome_exit_date": [date(2025, 4, 3), date(2025, 4, 2), date(2025, 3, 27)],
    })
    purged = purge_before_cutoff(frame, date(2025, 4, 1))
    assert purged["prediction_date"].to_list() == [date(2025, 3, 25)]


def test_time_decay_weights_monotonic_and_exact_half_life():
    days = _sessions(date(2025, 1, 2), 21)
    weights = compute_time_decay_weights(days, half_life_days=10)
    assert len(weights) == 21
    assert weights[-1] == pytest.approx(1.0)
    assert weights[-11] == pytest.approx(0.5)
    assert weights[0] == pytest.approx(0.25)
    assert all(weights[i] < weights[i + 1] for i in range(len(weights) - 1))

    uniform = compute_time_decay_weights(days, half_life_days=None)
    assert np.all(uniform == 1.0)


def _synthetic_walk_forward_dataset() -> pl.DataFrame:
    rng = np.random.default_rng(42)
    all_days = _sessions(date(2024, 9, 2), 240)
    rows: list[dict[str, object]] = []
    for d_idx, day in enumerate(all_days[:-2]):
        target = all_days[d_idx + 1]
        exit_d = all_days[d_idx + 2]
        if day < date(2025, 1, 1):
            split = "TRAIN"
        elif day < date(2025, 3, 1):
            split = "VALID"
        elif day < date(2025, 5, 1):
            split = "TEST"
        else:
            split = "OBS"
        freezing_day = (d_idx % 9 == 0)
        for s in range(5):
            signal = float(rng.normal(0.0, 1.0))
            filled = bool(signal > -0.4)
            net_ret = float(0.025 * signal + rng.normal(0.005, 0.02)) if filled else None
            touched = bool(signal > 0.2)
            closed = bool(touched and signal > 0.5)
            row: dict[str, object] = {
                "prediction_date": day,
                "target_session": target,
                "symbol": f"60000{s}.SH",
                "board": "main",
                "market_state": "weak" if freezing_day else "strong",
                "split": split,
                TIER_COLUMN: "1to2" if s < 3 else "2to3",
                "actual_touch": touched,
                "actual_close": closed,
                "opened_at_limit": False,
                "one_price_limit": False,
                "outcome_filled": filled,
                "outcome_fill_reason": "filled_at_auction_open" if filled else "one_price_limit_unfillable",
                "outcome_net_return": net_ret,
                "outcome_exit_date": exit_d if filled else None,
                "outcome_exit_reason": "next_open_exit" if filled else "",
                "outcome_sell_blocked": False,
                "outcome_holding_days": 1 if filled else None,
                "outcome_mae": -0.02 if filled else None,
            }
            from qsys.research.limit_up_v2.features import BASE_FEATURE_COLUMNS, V2_EXTRA_FEATURES

            for col in (*BASE_FEATURE_COLUMNS, *V2_EXTRA_FEATURES):
                row[col] = float(rng.normal(0.0, 1.0))
            row["fd_to_amount"] = signal * 2.0
            row["market_advance_ratio"] = 0.20 if freezing_day else 0.65
            row["broken_board_rate"] = 0.55 if freezing_day else 0.20
            row["prior_limitup_nextday_return_mean"] = -0.03 if freezing_day else 0.02
            rows.append(row)
    return pl.DataFrame(rows)


def test_multihead_expert_shap_and_regime_gate_end_to_end():
    dataset = _synthetic_walk_forward_dataset()
    regimes = classify_regime_series(dataset)
    assert "freezing" in set(regimes.to_list())

    train_df = dataset.filter(pl.col("split") == "TRAIN")
    cal_df = dataset.filter(pl.col("split") == "VALID").head(50)
    expert = MultiHeadLimitUpExpert(
        half_life_days=60, seed=7, threads=1, n_estimators=12, min_child_samples=10,
        backend="sklearn",
    ).fit(train_df, cal_df)
    preds = expert.predict(cal_df)
    assert np.all((preds["p_fill"] >= 0.0) & (preds["p_fill"] <= 1.0))
    assert np.allclose(
        preds["p_close"], preds["p_touch"] * preds["p_seal_given_touch"], atol=1e-6,
    )
    explanations = expert.explain_rows(cal_df.head(4))
    assert len(explanations) == 4
    assert all(len(e["positive"]) > 0 or len(e["negative"]) > 0 for e in explanations)

    scored_sample = cal_df.select(
        "prediction_date", "market_advance_ratio", "broken_board_rate",
        "prior_limitup_nextday_return_mean",
    ).with_columns(
        pl.lit(0.9).alias("p_fill"),
        pl.lit(0.05).alias("utility"),
        pl.lit(-0.01).alias("q10_return"),
    )
    gated = apply_regime_gate(scored_sample, GatePolicy(allow_freezing=False))
    assert gated.filter(
        (pl.col("sentiment_regime") == "freezing") & pl.col("selected_for_trade")
    ).height == 0

    eval_cfg = EvaluationConfig(
        half_life_days=60,
        calibration_months=1,
        max_picks_per_day=2,
        bootstrap_samples=100,
        threads=1,
        n_estimators=10,
        min_child_samples=10,
        backend="sklearn",
        min_valid_fills=5,
        min_obs_fills=5,
    )
    predictions, frozen_policy, models, last_month = run_walk_forward_ablation(dataset, eval_cfg)
    assert set(models.keys()) == {VARIANT_LEGACY, VARIANT_V2_SEAL, VARIANT_V2_UTILITY}
    assert VARIANT_LEGACY_GATED in set(predictions["variant"].unique().to_list())
    assert isinstance(last_month, date)

    summary = summarise_ablation(predictions, eval_cfg)
    assert "forced_mtm_trades" in summary.columns
    assert "slot_accepted_trades" in summary.columns
    assert not tier_breakdown(predictions).is_empty()

    verdict = build_verdict(summary, frozen_policy, eval_cfg, evaluation_split="OBS")
    assert "test_positive_cum_return" in verdict["checks"]
    assert "gate_policy_not_fallback" in verdict["checks"]

    # P0-3: missing TEST split or fallback_used=True MUST force ready_for_phase3_arena=False
    obs_only = summary.filter(pl.col("split") == "OBS")
    v_no_test = build_verdict(obs_only, frozen_policy, eval_cfg, evaluation_split="OBS")
    assert v_no_test["ready_for_phase3_arena"] is False
    assert v_no_test["checks"]["test_split_present"] is False

    v_fallback = build_verdict(
        summary, GatePolicy(fallback_used=True), eval_cfg, evaluation_split="OBS",
    )
    assert v_fallback["ready_for_phase3_arena"] is False
    assert v_fallback["checks"]["gate_policy_not_fallback"] is False


def test_real_lightgbm_backend_and_native_treeshap_when_runtime_available():
    try:
        import lightgbm  # noqa: F401
    except (ImportError, OSError):
        pytest.skip("LightGBM native OpenMP runtime (libomp) unavailable on this host")

    dataset = _synthetic_walk_forward_dataset()
    train_df = dataset.filter(pl.col("split") == "TRAIN")
    cal_df = dataset.filter(pl.col("split") == "VALID").head(40)
    expert = MultiHeadLimitUpExpert(
        half_life_days=60, seed=7, threads=1, n_estimators=15, min_child_samples=10,
        backend="lightgbm",
    ).fit(train_df, cal_df)
    preds = expert.predict(cal_df.head(5))
    assert np.allclose(
        preds["p_close"], preds["p_touch"] * preds["p_seal_given_touch"], atol=1e-6,
    )
    explanations = expert.explain_rows(cal_df.head(5))
    assert len(explanations) == 5
    assert all(len(e["positive"]) > 0 or len(e["negative"]) > 0 for e in explanations)


def test_outcomes_chunked_streaming_exact_parity(tmp_path: Path):
    """P0-5: chunked streaming outcomes (chunk_sessions=1) must match full-load bit-for-bit."""
    wh = tmp_path / "wh"
    days = _build_synthetic_warehouse(wh)
    pred_day, target_day = days[61], days[62]
    candidates = pl.DataFrame({
        "prediction_date": [pred_day, pred_day, pred_day],
        "target_session": [target_day, target_day, target_day],
        "symbol": ["600001.SH", "600002.SH", "600003.SH"],
    })
    full = label_counterfactual_outcomes(
        wh, candidates, OutcomeConfig(exit_policy="next_open", chunk_sessions=100),
    )
    streamed = label_counterfactual_outcomes(
        wh, candidates, OutcomeConfig(exit_policy="next_open", chunk_sessions=1),
    )
    assert full.equals(streamed, null_equal=True)


def test_freeze_as_of_model_builds_purged_artifact_and_drift_reference(tmp_path: Path):
    """P0-3: independent as-of freeze produces purged artifact + dedicated drift_reference."""
    from qsys.research.limit_up_v2.freeze import FreezeConfig, freeze_as_of_model
    from qsys.research.limit_up_v2.models import GatePolicy

    dataset = _synthetic_walk_forward_dataset()
    as_of = dataset["prediction_date"].max()
    assert isinstance(as_of, date)
    out = tmp_path / "frozen_h120"
    manifest = freeze_as_of_model(
        tmp_path,
        out,
        FreezeConfig(
            as_of=as_of,
            half_life_days=120,
            calibration_sessions=20,
            drift_holdout_sessions=15,
            n_estimators=10,
            min_child_samples=10,
            backend="sklearn",
            gate_policy=GatePolicy(
                min_fill_prob=0.20, min_utility=0.002, max_tail_loss=0.06,
                allow_freezing=True, max_picks_per_day=3,
            ),
        ),
        dataset_override=dataset,
        source_sha="a" * 40,
    )
    assert Path(manifest["artifact_path"]).is_file()
    assert (out / "manifest.json").is_file()
    assert (out / "drift_reference.json").is_file()
    assert manifest["drift_status"] == "ready"
    assert sum(manifest["drift_reference"]["proportions"]) == pytest.approx(1.0)
    assert manifest["boundaries"]["train_cutoff_exclusive"] < manifest["boundaries"]["drift_holdout_start"]


def test_max_hold_day_late_collapse_to_limit_down_and_invalid_price_guard_797(tmp_path: Path):
    """#797: on max_hold_sessions day, 14:25 limit-up hold followed by close at limit-down MUST
    settle as forced_mark_to_market (sell_blocked=True), normal close stays max_hold_close_exit,
    and NaN/non-positive close fails closed to missing_exit_data."""
    from datetime import time as dt_time
    from qsys.research.limit_up_v2.outcomes import simulate_exit_from_entry

    wh = tmp_path / "wh_797"
    d_pred = date(2025, 3, 10)
    d_entry = date(2025, 3, 11)
    d_max = date(2025, 3, 12)  # max_hold_sessions=1 -> held_days=1 triggers max-hold exit
    days = [d_pred, d_entry, d_max]

    def _wp(table: str, df: pl.DataFrame) -> None:
        p = wh / table / "year=2025"
        p.mkdir(parents=True, exist_ok=True)
        df.write_parquet(p / "part.parquet")

    _wp("trading_calendar", pl.DataFrame({
        "market": ["SSE"] * 3, "dt": days, "is_open": [True] * 3,
    }))
    syms = ["600001.SH", "600002.SH", "600003.SH"]
    # 600001.SH: 14:25 sealed at limit_up (11.00), collapses to limit_down (9.00) at close
    # 600002.SH: 14:25 sealed at limit_up (11.00), closes normally at 10.80 -> max_hold_close_exit
    # 600003.SH: NaN close on exit day -> missing_exit_data (never 0.01)
    bar_rows, lim_rows, flg_rows, sts_rows = [], [], [], []
    for d in days:
        for s in syms:
            if d == d_max:
                close_px = 9.00 if s == "600001.SH" else (10.80 if s == "600002.SH" else float("nan"))
            else:
                close_px = 10.00
            bar_rows.append({
                "dt": d, "symbol": s, "open": 10.00, "high": 11.00, "low": 9.00,
                "close": close_px, "pre_close": 10.00, "amount": 1e8,
            })
            lim_rows.append({"dt": d, "symbol": s, "pre_close": 10.00, "limit_up": 11.00, "limit_down": 9.00})
            flg_rows.append({"dt": d, "symbol": s, "is_limit_up": False, "is_st": False})
            sts_rows.append({"dt": d, "symbol": s, "is_suspended": False, "is_delisting": False})
    _wp("bar_daily", pl.DataFrame(bar_rows))
    _wp("price_limit_daily", pl.DataFrame(lim_rows))
    _wp("daily_flags", pl.DataFrame(flg_rows))
    _wp("security_status_daily", pl.DataFrame(sts_rows))
    ca_dir = wh / "corporate_actions"
    ca_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(schema={
        "symbol": pl.String,
        "ex_date": pl.Date,
        "cash_per_share": pl.Float64,
        "stock_per_share": pl.Float64,
    }).write_parquet(ca_dir / "part.parquet")

    # Strict-mode minute bars on d_max: 11:25 sealed at 11.00 (no exit), 14:25 sealed at 11.00 (no exit)
    m_dir = wh / "bar_minute_1m" / "year=2025" / f"date={d_max:%Y%m%d}"
    m_dir.mkdir(parents=True, exist_ok=True)
    m_rows = []
    for s in syms:
        for t in (dt_time(11, 25), dt_time(14, 25)):
            ts_dt = datetime.combine(d_max, t)
            m_rows.append({
                "symbol": s, "ts": ts_dt, "open": 11.00, "high": 11.00, "low": 11.00,
                "close": 11.00, "volume": 1000, "amount": 1.1e6, "visible_at": ts_dt,
            })
    pl.DataFrame(m_rows).write_parquet(m_dir / "part.parquet")

    entries = pl.DataFrame({
        "prediction_date": [d_pred] * 3,
        "target_session": [d_entry] * 3,
        "symbol": syms,
        "outcome_fill_reason": ["filled"] * 3,
        "outcome_entry_price": [10.00] * 3,
        "outcome_entry_qty": [1000] * 3,
    })
    out = simulate_exit_from_entry(
        wh,
        entries,
        exit_policy="two_stage_limit_hold",
        max_hold_sessions=1,
        forced_mtm_haircut=0.10,
        strict_completeness=True,
    )
    by_sym = {r["symbol"]: r for r in out.to_dicts()}

    # 600001.SH: late-day collapse to limit_down -> forced_mark_to_market with 10% haircut (9.00 * 0.9 = 8.10)
    assert by_sym["600001.SH"]["outcome_exit_reason"] == "forced_mark_to_market"
    assert by_sym["600001.SH"]["outcome_sell_blocked"] is True
    assert by_sym["600001.SH"]["outcome_exit_price"] == pytest.approx(8.10, abs=1e-6)

    # 600002.SH: tradeable close -> max_hold_close_exit
    assert by_sym["600002.SH"]["outcome_exit_reason"] == "max_hold_close_exit"
    assert by_sym["600002.SH"]["outcome_sell_blocked"] is False

    # 600003.SH: NaN close -> missing_exit_data (never 0.01)
    assert by_sym["600003.SH"]["outcome_exit_reason"] == "missing_exit_data"
    assert by_sym["600003.SH"]["outcome_exit_price"] is None


def test_feature_columns_exclude_valid_stock_count_while_preserving_legacy_baseline_814(tmp_path: Path):
    """#814: valid_stock_count is excluded from v2 FEATURE_COLUMNS while kept in legacy 56-dim & dataset SQL."""
    from qsys.research.limit_up_v2.features import (
        BASE_FEATURE_COLUMNS,
        FEATURE_COLUMNS,
        NON_STATIONARY_EXCLUDED_FEATURES,
        V2DatasetConfig,
        dataset_sql,
    )

    assert "valid_stock_count" in NON_STATIONARY_EXCLUDED_FEATURES
    assert "valid_stock_count" not in FEATURE_COLUMNS
    assert "valid_stock_count" in BASE_FEATURE_COLUMNS
    assert len(BASE_FEATURE_COLUMNS) == 56
    assert len(FEATURE_COLUMNS) == 80
    _build_synthetic_warehouse(tmp_path)
    sql = dataset_sql(tmp_path, V2DatasetConfig(pool="continuation", include_intraday_micro=False))
    assert "valid_stock_count" in sql


def test_freeze_as_of_model_oos_gate_selection_and_explicit_override_814(tmp_path: Path):
    """#814: default gate_policy=None selects strictly OOS before drift_holdout with zero holdout leakage."""
    from qsys.research.limit_up_v2.freeze import FreezeConfig, freeze_as_of_model
    from qsys.research.limit_up_v2.models import GatePolicy

    # Build a compact dataset (45 sessions) with positive fills so OOS selection runs quickly
    # and genuinely chooses a non-fallback policy.
    full_ds = _synthetic_walk_forward_dataset()
    keep_days = sorted(full_ds["prediction_date"].unique().to_list())[-45:]
    dataset = full_ds.filter(pl.col("prediction_date").is_in(keep_days)).with_columns(
        pl.when(pl.col("outcome_filled"))
        .then(pl.lit(0.04))
        .otherwise(pl.col("outcome_net_return"))
        .alias("outcome_net_return"),
    )
    as_of = dataset["prediction_date"].max()
    assert isinstance(as_of, date)

    m1 = freeze_as_of_model(
        tmp_path,
        tmp_path / "auto_oos_1",
        FreezeConfig(
            as_of=as_of,
            half_life_days=120,
            calibration_sessions=10,
            drift_holdout_sessions=5,
            gate_valid_sessions=15,
            n_estimators=5,
            min_child_samples=5,
            backend="sklearn",
            gate_policy=None,
        ),
        dataset_override=dataset,
        source_sha="a" * 40,
    )
    assert m1["boundaries"]["gate_policy_source"] == "oos_selected"
    assert m1["gate_policy"]["fallback_used"] is False
    assert m1["boundaries"]["gate_valid_oos_rows"] > 0
    assert m1["boundaries"]["gate_valid_end"] < m1["boundaries"]["drift_holdout_start"]
    assert m1["gate_policy"] == m1["config"]["gate_policy"]
    assert "valid_stock_count" not in m1["feature_columns"]

    # Poison outcome_net_return inside drift_holdout: OOS gate selection must remain byte-identical.
    drift_start = date.fromisoformat(m1["boundaries"]["drift_holdout_start"])
    poisoned = dataset.with_columns(
        pl.when(pl.col("prediction_date") >= drift_start)
        .then(pl.lit(-0.99))
        .otherwise(pl.col("outcome_net_return"))
        .alias("outcome_net_return")
    )
    m2 = freeze_as_of_model(
        tmp_path,
        tmp_path / "auto_oos_2",
        FreezeConfig(
            as_of=as_of,
            half_life_days=120,
            calibration_sessions=10,
            drift_holdout_sessions=5,
            gate_valid_sessions=15,
            n_estimators=5,
            min_child_samples=5,
            backend="sklearn",
            gate_policy=None,
        ),
        dataset_override=poisoned,
        source_sha="a" * 40,
    )
    assert m2["boundaries"]["gate_policy_source"] == "oos_selected"
    assert m2["gate_policy"] == m1["gate_policy"]

    # drift_holdout_sessions=0 + gate_valid_sessions=0 triggers oos_fallback cleanly without crashing.
    m_fb = freeze_as_of_model(
        tmp_path,
        tmp_path / "fallback_zero_holdout",
        FreezeConfig(
            as_of=as_of,
            half_life_days=120,
            calibration_sessions=10,
            drift_holdout_sessions=0,
            gate_valid_sessions=0,
            n_estimators=5,
            min_child_samples=5,
            backend="sklearn",
            gate_policy=None,
        ),
        dataset_override=dataset,
        source_sha="a" * 40,
    )
    assert m_fb["boundaries"]["gate_policy_source"] == "oos_fallback"
    assert m_fb["gate_policy"]["fallback_used"] is True
    assert m_fb["drift_status"] == "prospective_pending"

    # Explicit GatePolicy override stays supported and recorded.
    explicit_pol = GatePolicy(min_fill_prob=0.35, min_utility=0.005, max_tail_loss=0.10, allow_freezing=False)
    m3 = freeze_as_of_model(
        tmp_path,
        tmp_path / "explicit",
        FreezeConfig(
            as_of=as_of,
            half_life_days=120,
            calibration_sessions=10,
            drift_holdout_sessions=5,
            n_estimators=5,
            min_child_samples=5,
            backend="sklearn",
            gate_policy=explicit_pol,
        ),
        dataset_override=dataset,
        source_sha="a" * 40,
    )
    assert m3["boundaries"]["gate_policy_source"] == "explicit"
    assert m3["gate_policy"] == explicit_pol.as_dict()
