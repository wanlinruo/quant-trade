#!/usr/bin/env python3
"""Run First-Board v2 financial hard-funnel + dual-path causal ignition comparison (#795)."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import tempfile
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from qsys.research.first_board_v2 import SCHEMA_VERSION
from qsys.research.first_board_v2.evaluate import ComparisonConfig, evaluate_dual_paths
from qsys.research.first_board_v2.funnel import (
    FunnelConfig,
    audit_warehouse_coverage,
    build_funnel_candidates,
    compute_funnel_lift,
)
from qsys.research.first_board_v2.ignition import (
    IgnitionConfig,
    simulate_path_a_early_ignition,
    simulate_path_b_intraday_breakout,
)
from qsys.research.first_board_v2.portfolio import EventPortfolioConfig


def _atomic_write_bytes(path: Path, write_fn: Any) -> None:
    """Write via a unique same-filesystem temp file and atomically replace (cleans up on error)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        write_fn(tmp)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n"
    _atomic_write_bytes(path, lambda p: p.write_text(text, encoding="utf-8"))


def _atomic_write_csv(path: Path, df: pl.DataFrame) -> None:
    _atomic_write_bytes(path, lambda p: df.write_csv(p))


def _atomic_write_parquet(path: Path, df: pl.DataFrame) -> None:
    _atomic_write_bytes(path, lambda p: df.write_parquet(p, compression="zstd"))


def _preflight_signatures() -> None:
    sig_eval = inspect.signature(evaluate_dual_paths)
    if list(sig_eval.parameters.keys())[:3] != ["universe", "path_a_trades", "path_b_trades"]:
        raise RuntimeError(f"unexpected evaluate_dual_paths signature: {sig_eval}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--start-date", type=date.fromisoformat, default=date(2023, 4, 1))
    parser.add_argument("--end-date", type=date.fromisoformat, default=None)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--bootstrap-samples", type=int, default=2_000)
    parser.add_argument("--no-intraday-tail", action="store_true")
    parser.add_argument("--allow-oos-lift-report", action="store_true")
    args = parser.parse_args(argv)

    if args.end_date is not None and args.start_date > args.end_date:
        raise ValueError("start_date must be <= end_date")
    if args.threads < 1:
        raise ValueError("threads must be >= 1")
    if args.bootstrap_samples < 100:
        raise ValueError("bootstrap_samples must be >= 100")

    _preflight_signatures()
    if args.out.exists() and any(args.out.iterdir()):
        raise ValueError(f"output directory must be empty to prevent mixing stale artifacts: {args.out}")
    args.out.mkdir(parents=True, exist_ok=True)

    # 1. Warehouse coverage audit
    coverage = audit_warehouse_coverage(
        args.warehouse, start_date=args.start_date, end_date=args.end_date,
    )
    _atomic_write_csv(args.out / "coverage_audit.csv", coverage)

    # 2. Stage A financial hard-funnel universe
    funnel_cfg = FunnelConfig(
        start_date=args.start_date,
        end_date=args.end_date,
        threads=args.threads,
        include_intraday_tail=not args.no_intraday_tail,
    )
    universe = build_funnel_candidates(args.warehouse, funnel_cfg)
    _atomic_write_parquet(args.out / "stage_a_universe.parquet", universe)

    # 3. Stage A Lift (strictly TRAIN/VALID by default; optional frozen OOS report)
    lift_splits = ("TRAIN", "VALID", "TEST", "OBS") if args.allow_oos_lift_report else ("TRAIN", "VALID")
    lift_df = compute_funnel_lift(
        universe,
        allowed_splits=lift_splits,
        allow_oos_audit=args.allow_oos_lift_report,
    )
    _atomic_write_csv(args.out / "funnel_lift.csv", lift_df)

    # 4. Stage B dual-path causal ignition on Stage A funnel candidates
    funnel_only = universe.filter(pl.col("in_funnel"))
    ignition_cfg = IgnitionConfig()
    path_a = simulate_path_a_early_ignition(args.warehouse, funnel_only, ignition_cfg)
    _atomic_write_parquet(args.out / "path_a_trades.parquet", path_a)

    path_b = simulate_path_b_intraday_breakout(args.warehouse, funnel_only, ignition_cfg)
    _atomic_write_parquet(args.out / "path_b_trades.parquet", path_b)

    # 5. Event-driven slot portfolio & paired comparison verdict
    port_cfg = EventPortfolioConfig()
    comp_cfg = ComparisonConfig(bootstrap_samples=args.bootstrap_samples)
    verdict = evaluate_dual_paths(
        universe, path_a, path_b,
        warehouse=args.warehouse,
        portfolio_config=port_cfg,
        comparison_config=comp_cfg,
    )
    _atomic_write_json(args.out / "comparison_verdict.json", verdict)
    _atomic_write_json(
        args.out / "manifest.json",
        {
            "schema_version": SCHEMA_VERSION,
            "created_at": datetime.now().astimezone().isoformat(),
            "research_clock": "T-day evening (19:35+ CST, trading-day offline study)",
            "allow_oos_lift_report": bool(args.allow_oos_lift_report),
            "funnel_config": asdict(funnel_cfg),
            "ignition_config": asdict(ignition_cfg),
            "portfolio_config": asdict(port_cfg),
            "comparison_config": asdict(comp_cfg),
            "universe_rows": int(universe.height),
            "funnel_rows": int(funnel_only.height),
            "any_path_ready_for_phase2_shadow": verdict["any_path_ready_for_phase2_shadow"],
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
