#!/usr/bin/env python3
"""Run Stage 4 (#819) differentiated exit & PIT dynamic sizing orthogonal ablation."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import date, datetime
import json
import math
from pathlib import Path
from typing import Any

import polars as pl

from qsys.research.limit_up_v2.stage4_exit import (
    Stage4ExitConfig,
    VALID_STAGE4_EXIT_POLICIES,
    preload_stage4_inputs,
    resolve_authoritative_sessions,
)
from qsys.research.limit_up_v2.stage4_portfolio import (
    DynamicSizingConfig,
    VALID_SIZING_POLICIES,
    paired_block_bootstrap_comparison,
    simulate_stage4_portfolio,
    validate_stage4_candidates,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--predictions-parquet", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--variant", default="v2_decay_multihead_utility")
    parser.add_argument("--splits", default="TEST,OBS")
    parser.add_argument(
        "--split-bounds-json",
        type=str,
        default=None,
        help="Optional JSON mapping split -> [start_iso, end_iso] authoritative calendar bounds (#819 H-06).",
    )
    parser.add_argument("--initial-capital", type=float, default=100_000.0)
    parser.add_argument("--max-hold-sessions", type=int, default=15)
    parser.add_argument("--nuclear-gap-threshold", type=float, default=0.05)
    parser.add_argument("--bootstrap-samples", type=int, default=2_000)
    parser.add_argument("--seed", type=int, default=260)
    args = parser.parse_args(argv)

    # #819 M5-03: Fail closed on invalid CLI hyperparameters BEFORE reading data or branching.
    if not math.isfinite(args.initial_capital) or args.initial_capital <= 0.0:
        raise ValueError(f"--initial-capital must be finite and > 0 (got {args.initial_capital!r})")
    if args.max_hold_sessions < 1:
        raise ValueError(f"--max-hold-sessions must be >= 1 (got {args.max_hold_sessions!r})")
    if not math.isfinite(args.nuclear_gap_threshold) or not (0.0 < args.nuclear_gap_threshold < 0.25):
        raise ValueError(f"--nuclear-gap-threshold must be in (0, 0.25) (got {args.nuclear_gap_threshold!r})")
    if args.bootstrap_samples < 10:
        raise ValueError(f"--bootstrap-samples must be >= 10 (got {args.bootstrap_samples!r})")

    raw_df = pl.read_parquet(args.predictions_parquet)
    if "split" not in raw_df.columns:
        raise ValueError("predictions parquet must contain required 'split' column (#819 H-07)")
    if raw_df["split"].dtype not in (pl.Utf8, pl.String):
        raise ValueError(f"predictions 'split' column must have string dtype (got {raw_df['split'].dtype})")
    if "variant" in raw_df.columns:
        raw_df = raw_df.filter(pl.col("variant") == args.variant)

    splits = [s.strip() for s in args.splits.split(",") if s.strip()]
    if not splits:
        raise ValueError("--splits must specify at least one non-empty split name")
    explicit_bounds: dict[str, tuple[date, date]] = {}
    if args.split_bounds_json:
        raw_bounds = json.loads(args.split_bounds_json)
        if not isinstance(raw_bounds, dict):
            raise ValueError("--split-bounds-json must decode to a JSON object")
        for sp_name, pair in raw_bounds.items():
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError(f"split bounds for {sp_name!r} must be [start_iso, end_iso]")
            b_start = date.fromisoformat(str(pair[0]))
            b_end = date.fromisoformat(str(pair[1]))
            if b_end < b_start:
                raise ValueError(f"split bounds for {sp_name!r} have end < start")
            explicit_bounds[str(sp_name)] = (b_start, b_end)
    args.out.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "created_at": datetime.now().astimezone().isoformat(),
        "warehouse": str(args.warehouse),
        "predictions_parquet": str(args.predictions_parquet),
        "variant": args.variant,
        "initial_capital": args.initial_capital,
        "max_hold_sessions": args.max_hold_sessions,
        "nuclear_gap_threshold": args.nuclear_gap_threshold,
        "bootstrap_samples": args.bootstrap_samples,
        "seed": args.seed,
        "entry_execution_assumptions": (
            "Reuses upstream frozen entry fills/prices; exit simulations assume full-lot fill at "
            "next-minute open when volume>0 and open>limit_down+0.005 (offline approximation)."
        ),
        "splits": {},
    }

    for split in splits:
        split_all = raw_df.filter(pl.col("split") == split)
        if split_all.is_empty():
            report["splits"][split] = {"empty": True}
            continue
        # #819 B5-01: Upstream apply_regime_gate legitimately sets gate_rank=NULL on unselected
        # rows (selected_for_trade=False). Validate date/selection columns on full split first,
        # then run strict validate_stage4_candidates on the selected subset.
        for dcol in ("prediction_date", "target_session"):
            if dcol not in split_all.columns or split_all[dcol].dtype != pl.Date or split_all[dcol].null_count() > 0:
                raise ValueError(f"split {split!r} missing valid non-null Date column {dcol!r}")
        if "selected_for_trade" in split_all.columns and split_all["selected_for_trade"].dtype != pl.Boolean:
            raise ValueError(
                f"split {split!r} column 'selected_for_trade' must have dtype Boolean (got {split_all['selected_for_trade'].dtype})"
            )
        obs_first = split_all["target_session"].min()
        obs_last = split_all["target_session"].max()
        if split in explicit_bounds:
            split_first, split_last = explicit_bounds[split]
            if obs_first < split_first or obs_last > split_last:
                raise ValueError(
                    f"split {split!r} candidates [{obs_first}, {obs_last}] exceed explicit bounds [{split_first}, {split_last}]"
                )
        else:
            split_first, split_last = obs_first, obs_last
        split_sessions = resolve_authoritative_sessions(
            args.warehouse, split_first, split_last,
        )
        if not split_sessions:
            report["splits"][split] = {"empty": True}
            continue
        sub = (
            split_all.filter(pl.col("selected_for_trade").fill_null(False))
            if "selected_for_trade" in split_all.columns
            else split_all
        )
        if sub.is_empty():
            report["splits"][split] = {"empty": True}
            continue
        validate_stage4_candidates(sub)
        # #819 B-01/H5-05: Pass max_session=split_sessions[-1] so out-of-split corrupt rows are never loaded.
        inputs = preload_stage4_inputs(
            args.warehouse,
            sub,
            max_hold_sessions=args.max_hold_sessions,
            calendar_start=split_first,
            calendar_end=split_last,
            max_session=split_sessions[-1],
        )

        arm_results: dict[str, Any] = {}
        arm_returns: dict[str, tuple[float, ...]] = {}
        arm_clean: dict[str, bool] = {}
        for exit_pol in VALID_STAGE4_EXIT_POLICIES:
            exit_cfg = Stage4ExitConfig(
                exit_policy=exit_pol,
                max_hold_sessions=args.max_hold_sessions,
                nuclear_gap_threshold=args.nuclear_gap_threshold,
            )
            for sizing_pol in VALID_SIZING_POLICIES:
                sizing_cfg = DynamicSizingConfig(sizing_policy=sizing_pol)
                key = f"{exit_pol}__{sizing_pol}"
                res = simulate_stage4_portfolio(
                    sub,
                    inputs,
                    split_sessions,
                    exit_config=exit_cfg,
                    sizing_config=sizing_cfg,
                    initial_capital=args.initial_capital,
                )
                arm_returns[key] = res.daily_returns
                arm_clean[key] = bool(res.metrics["data_quality_clean"])
                arm_results[key] = {
                    "exit_config": asdict(exit_cfg),
                    "sizing_config": asdict(sizing_cfg),
                    "sizing_config_hash": sizing_cfg.config_hash(),
                    "metrics": res.metrics,
                    "counters": res.counters,
                }

        baseline_key = "two_stage_limit_hold_next_min__equal_weight_10pct"
        base_rets = arm_returns[baseline_key]
        comparisons: dict[str, Any] = {}
        for key, cand_rets in arm_returns.items():
            if key == baseline_key:
                continue
            if not (arm_clean[key] and arm_clean[baseline_key]):
                comparisons[key] = {
                    "data_quality_contaminated": True,
                    "inference_suppressed": True,
                    "candidate_clean": arm_clean[key],
                    "baseline_clean": arm_clean[baseline_key],
                }
            else:
                comparisons[key] = paired_block_bootstrap_comparison(
                    cand_rets,
                    base_rets,
                    block_sizes=(5, 10, 15),
                    samples=args.bootstrap_samples,
                    seed=args.seed,
                )

        report["splits"][split] = {
            "baseline_key": baseline_key,
            "split_start_date": str(split_first),
            "split_end_date": str(split_last),
            "sessions": len(split_sessions),
            "arms": arm_results,
            "paired_bootstrap_vs_baseline": comparisons,
        }

    out_path = args.out / "report_stage4.json"
    rendered = json.dumps(report, ensure_ascii=False, indent=2, default=str, allow_nan=False)
    out_path.write_text(rendered, encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
