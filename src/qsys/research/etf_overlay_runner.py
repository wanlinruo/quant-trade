"""Packaged runner for Route A & B ETF overlay study (usable inside Research Runner wheel, #770)."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from qsys.research.etf_overlay_study import (
    CostConfig,
    PerformanceSummary,
    build_route_a_dual_targets,
    build_route_a_targets,
    build_route_b_rotation_targets,
    build_route_b_single_trend_targets,
    prepare_etf_features,
    simulate_etf_standalone,
    simulate_portfolio_overlay,
)

IS_START = date(2020, 1, 2)
IS_END = date(2024, 12, 31)
OOS_START = date(2025, 1, 1)
OOS_END = date(2026, 11, 30)
EXCLUDE_924 = (date(2024, 9, 24), date(2024, 10, 10))

BROAD_EQUITY_ETFS = [
    "510300.SH",
    "510500.SH",
    "512100.SH",
    "159915.SZ",
    "588000.SH",
]


def _load_market_regime(warehouse: Path) -> pl.DataFrame:
    files = sorted(warehouse.glob("market_regime/year=*/part.parquet"))
    if not files:
        return pl.DataFrame()
    return pl.concat([pl.read_parquet(f) for f in files], how="diagonal").sort("dt")


def load_etf_daily_frame(warehouse: Path, etf_parquet: Path | None = None) -> pl.DataFrame:
    """Load ETF daily OHLCV from an explicit parquet or managed warehouse `etf_daily`."""
    if etf_parquet is not None:
        df = pl.read_parquet(etf_parquet)
    else:
        files = sorted((warehouse / "etf_daily").glob("year=*/part.parquet"))
        if not files:
            raise FileNotFoundError(f"Managed etf_daily dataset not found under {warehouse / 'etf_daily'}")
        df = pl.concat([pl.read_parquet(f) for f in files], how="diagonal")

    df = df.sort(["symbol", "dt"])
    if "adj_close" not in df.columns:
        if "adj_factor" in df.columns:
            # Forward-adjust prices per symbol anchored to latest non-null adj_factor
            anchor = (
                df.filter(pl.col("adj_factor").is_not_null())
                .group_by("symbol")
                .agg(pl.col("adj_factor").sort_by("dt").last().alias("_anchor_adj"))
            )
            df = (
                df.join(anchor, on="symbol", how="left")
                .with_columns(
                    (pl.col("adj_factor") / pl.col("_anchor_adj")).fill_null(1.0).alias("_adj_ratio")
                )
                .with_columns(
                    (pl.col("open") * pl.col("_adj_ratio")).alias("adj_open"),
                    (pl.col("high") * pl.col("_adj_ratio")).alias("adj_high"),
                    (pl.col("low") * pl.col("_adj_ratio")).alias("adj_low"),
                    (pl.col("close") * pl.col("_adj_ratio")).alias("adj_close"),
                )
                .drop(["_anchor_adj", "_adj_ratio"])
            )
        else:
            df = df.with_columns(
                pl.col("open").alias("adj_open"),
                pl.col("high").alias("adj_high"),
                pl.col("low").alias("adj_low"),
                pl.col("close").alias("adj_close"),
            )
    return df


def _fmt_summary(s: PerformanceSummary) -> dict[str, Any]:
    d = asdict(s)
    for k in ("total_return", "cagr", "annual_vol", "max_drawdown", "avg_utilization", "empty_days_pct"):
        d[k] = round(float(d[k]), 4)
    for k in ("sharpe", "calmar"):
        d[k] = round(float(d[k]), 3)
    if d["win_rate"] is not None:
        d["win_rate"] = round(float(d["win_rate"]), 4)
    if d["avg_trade_return"] is not None:
        d["avg_trade_return"] = round(float(d["avg_trade_return"]), 4)
    return d


def run_study(
    *,
    warehouse: Path,
    v12_run_dir: Path,
    out_dir: Path,
    etf_parquet: Path | None = None,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    etf_df = load_etf_daily_frame(warehouse, etf_parquet=etf_parquet)
    mr_df = _load_market_regime(warehouse)
    features = prepare_etf_features(etf_df, mr_df)

    v12_equity = pl.read_csv(v12_run_dir / "equity.csv")
    v12_fills = pl.read_csv(v12_run_dir / "fills.csv")

    strategy_targets: dict[str, dict[date, dict[str, float]]] = {
        "A1_510300_3pct_5d": build_route_a_targets(
            features, symbol="510300.SH", ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=5
        ),
        "A1_510300_3pct_3d": build_route_a_targets(
            features, symbol="510300.SH", ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=3
        ),
        "A1_510300_3pct_5d_stop": build_route_a_targets(
            features, symbol="510300.SH", ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=5, stop_mid_bar=True
        ),
        "A2_510300_3pct_broad85_5d": build_route_a_targets(
            features, symbol="510300.SH", ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, breadth_min=0.85, hold_days=5
        ),
        "A1_510500_3pct_5d": build_route_a_targets(
            features, symbol="510500.SH", ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=5
        ),
        "A1_DUAL_500_300_3pct_5d": build_route_a_dual_targets(
            features, symbols=("510500.SH", "510300.SH"), ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=5
        ),
        "A1_512100_3pct_5d": build_route_a_targets(
            features, symbol="512100.SH", ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=5
        ),
        "A1_159915_3pct_5d": build_route_a_targets(
            features, symbol="159915.SZ", ret_min=0.03, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=5
        ),
        "A3_510300_2pct_ctrl_5d": build_route_a_targets(
            features, symbol="510300.SH", ret_min=0.02, amt_ratio_min=1.2, prev_ret_max=0.02, hold_days=5
        ),
        "B1_510300_ma20_trend": build_route_b_single_trend_targets(
            features, symbol="510300.SH", require_ma5_above_ma20=True
        ),
        "B1_510500_ma20_trend": build_route_b_single_trend_targets(
            features, symbol="510500.SH", require_ma5_above_ma20=True
        ),
        "B1_159915_ma20_trend": build_route_b_single_trend_targets(
            features, symbol="159915.SZ", require_ma5_above_ma20=True
        ),
        "B2_rot_5etf_cash_5d": build_route_b_rotation_targets(
            features, equity_symbols=BROAD_EQUITY_ETFS, rebalance_every=5
        ),
        "B2_rot_5etf_defensive_5d": build_route_b_rotation_targets(
            features,
            equity_symbols=BROAD_EQUITY_ETFS,
            rebalance_every=5,
            defensive_gold="518880.SH",
            defensive_bond="511010.SH",
        ),
        "B3_rot_5etf_vol15_5d": build_route_b_rotation_targets(
            features,
            equity_symbols=BROAD_EQUITY_ETFS,
            rebalance_every=5,
            vol_target=0.15,
        ),
        "B3_rot_5etf_def_vol15_5d": build_route_b_rotation_targets(
            features,
            equity_symbols=BROAD_EQUITY_ETFS,
            rebalance_every=5,
            defensive_gold="518880.SH",
            defensive_bond="511010.SH",
            vol_target=0.15,
        ),
    }

    base_cost = CostConfig(slippage_bps=5.0)
    standalone_results: dict[str, dict[str, Any]] = {}
    for sname, tmap in strategy_targets.items():
        is_full, _ = simulate_etf_standalone(
            f"{sname}|IS", features, tmap, start=IS_START, end=IS_END, cost=base_cost
        )
        is_ex924, _ = simulate_etf_standalone(
            f"{sname}|IS_ex924", features, tmap, start=IS_START, end=IS_END, cost=base_cost, exclude_window=EXCLUDE_924
        )
        oos_5bp, _ = simulate_etf_standalone(
            f"{sname}|OOS_5bp", features, tmap, start=OOS_START, end=OOS_END, cost=base_cost
        )
        oos_10bp, _ = simulate_etf_standalone(
            f"{sname}|OOS_10bp", features, tmap, start=OOS_START, end=OOS_END, cost=CostConfig(slippage_bps=10.0)
        )
        standalone_results[sname] = {
            "is_full": _fmt_summary(is_full),
            "is_ex924": _fmt_summary(is_ex924),
            "oos_5bp": _fmt_summary(oos_5bp),
            "oos_10bp": _fmt_summary(oos_10bp),
        }

    v12_base_sum, v12_base_diag = simulate_portfolio_overlay(
        "V12_ONLY_BASELINE", v12_equity, v12_fills, features, {}, mode="v12_only", cost=base_cost
    )
    curves_2026: dict[str, Any] = {
        "v12_only": v12_base_diag.pop("curve", {}),
    }
    overlay_candidates = [
        "A1_DUAL_500_300_3pct_5d",
        "A1_510500_3pct_5d",
        "A1_510300_3pct_5d",
        "A1_159915_3pct_5d",
        "B1_510300_ma20_trend",
        "B2_rot_5etf_cash_5d",
        "B2_rot_5etf_defensive_5d",
        "B3_rot_5etf_vol15_5d",
        "B3_rot_5etf_def_vol15_5d",
    ]
    overlay_results: list[dict[str, Any]] = [
        {"strategy": "V12_ONLY", "summary": _fmt_summary(v12_base_sum), "diagnostics": v12_base_diag}
    ]

    t3_sum, t3_diag = simulate_portfolio_overlay(
        "3TIER_V12_DUAL_REPO|shared_v12_priority|cap=0.8",
        v12_equity, v12_fills, features, strategy_targets["A1_DUAL_500_300_3pct_5d"],
        mode="shared_v12_priority", etf_max_cap=0.80, repo_annual_rate=0.0175, cost=base_cost,
    )
    curves_2026["v12_3tier"] = t3_diag.pop("curve", {})
    overlay_results.append(
        {
            "strategy": "3TIER_V12_DUAL_REPO",
            "label": "3TIER_V12_DUAL_REPO|shared_v12_priority|cap=0.8",
            "summary": _fmt_summary(t3_sum),
            "diagnostics": t3_diag,
        }
    )

    for sname in overlay_candidates:
        tmap = strategy_targets[sname]
        for mode, kwargs in [
            ("split_budget", {"split_etf_weight": 0.30}),
            ("shared_hard", {"etf_max_cap": 0.50}),
            ("shared_v12_priority", {"etf_max_cap": 0.50}),
            ("shared_v12_priority", {"etf_max_cap": 0.80}),
        ]:
            label = f"{sname}|{mode}|" + (
                f"w={kwargs['split_etf_weight']}" if "split_etf_weight" in kwargs else f"cap={kwargs['etf_max_cap']}"
            )
            s_sum, s_diag = simulate_portfolio_overlay(
                label, v12_equity, v12_fills, features, tmap, mode=mode, cost=base_cost, **kwargs
            )
            curve = s_diag.pop("curve", None)
            if sname == "A1_DUAL_500_300_3pct_5d" and mode == "shared_v12_priority" and kwargs.get("etf_max_cap") == 0.80:
                curves_2026["v12_dual"] = curve
            elif sname == "A1_510500_3pct_5d" and mode == "shared_v12_priority" and kwargs.get("etf_max_cap") == 0.80:
                curves_2026["v12_a500"] = curve
            elif sname == "B2_rot_5etf_cash_5d" and mode == "shared_v12_priority" and kwargs.get("etf_max_cap") == 0.50:
                curves_2026["v12_b2"] = curve
            overlay_results.append(
                {"strategy": sname, "label": label, "summary": _fmt_summary(s_sum), "diagnostics": s_diag}
            )

    nov_replay: dict[str, dict[str, dict[str, float]]] = {}
    for sname in overlay_candidates:
        nov_replay[sname] = {
            str(d): strategy_targets[sname].get(d, {})
            for d in (date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30))
        }

    report = {
        "windows": {
            "is": [str(IS_START), str(IS_END)],
            "oos": [str(OOS_START), str(OOS_END)],
            "exclude_924": [str(EXCLUDE_924[0]), str(EXCLUDE_924[1])],
        },
        "standalone": standalone_results,
        "overlay_oos": overlay_results,
        "curves_2026": curves_2026,
        "nov_2026_replay": nov_replay,
    }
    (out_dir / "study_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report
