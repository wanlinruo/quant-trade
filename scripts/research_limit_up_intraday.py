#!/usr/bin/env python3
"""Run Stage 2 (#817) strictly causal intraday signal ablation and board parity audit."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

import polars as pl

from qsys.research.first_board_v2.portfolio import EventPortfolioConfig
from qsys.research.limit_up_v2.board_replay import audit_board_minute_parity
from qsys.research.limit_up_v2.intraday_backtest import (
    IntradayBacktestConfig,
    run_intraday_signal_backtest,
    summarise_intraday_splits,
)
from qsys.research.limit_up_v2.intraday_signals import (
    IntradaySignalConfig,
    VALID_SIGNAL_MODES,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--mode",
        choices=(*VALID_SIGNAL_MODES, "all"),
        default="continuation_broken_reseal",
    )
    parser.add_argument("--candidates-parquet", type=Path, default=None)
    parser.add_argument("--board-db", type=Path, default=None)
    parser.add_argument("--mainboard-only", action="store_true")
    parser.add_argument("--max-entries-per-day", type=int, default=3)
    parser.add_argument("--position-weight", type=float, default=0.10)
    args = parser.parse_args(argv)

    if args.candidates_parquet is None and args.board_db is None:
        parser.error("at least one of --candidates-parquet or --board-db must be provided")

    modes = VALID_SIGNAL_MODES if args.mode == "all" else (args.mode,)
    portfolio_cfg = EventPortfolioConfig(
        position_weight=args.position_weight,
        max_entries_per_day=args.max_entries_per_day,
    )
    args.out.mkdir(parents=True, exist_ok=True)

    report: dict[str, object] = {
        "created_at": datetime.now().astimezone().isoformat(),
        "warehouse": str(args.warehouse),
        "exit_engine_caveat": "Default two_stage_limit_hold reuses legacy outcomes.py same-bar checkpoint exit (tracked in #824).",
        "portfolio_config": asdict(portfolio_cfg),
        "results": {},
        "board_parity": {},
    }

    if args.candidates_parquet is not None:
        candidates = pl.read_parquet(args.candidates_parquet)
        for mode in modes:
            sig_cfg = IntradaySignalConfig(mode=mode)  # type: ignore[arg-type]
            bt_cfg = IntradayBacktestConfig(
                signal=sig_cfg,
                mainboard_only=args.mainboard_only or (mode == "first_board_resonance_ignition"),
            )
            trades = run_intraday_signal_backtest(args.warehouse, candidates, bt_cfg)
            trades.write_parquet(args.out / f"trades_{mode}.parquet", compression="zstd")
            summary = summarise_intraday_splits(args.warehouse, trades, portfolio_cfg)
            report["results"][mode] = {  # type: ignore[index]
                "config": asdict(sig_cfg),
                "execution_config": {
                    "mainboard_only": bt_cfg.mainboard_only,
                    "cash_per_slot": bt_cfg.cash_per_slot,
                    "slippage_rate": bt_cfg.slippage_rate,
                    "max_volume_participation": bt_cfg.max_volume_participation,
                    "exit_policy": bt_cfg.exit_policy,
                    "max_hold_sessions": bt_cfg.max_hold_sessions,
                },
                "splits": summary,
            }

    if args.board_db is not None:
        for mode in modes:
            sig_cfg = IntradaySignalConfig(mode=mode)  # type: ignore[arg-type]
            report["board_parity"][mode] = audit_board_minute_parity(  # type: ignore[index]
                args.warehouse,
                args.board_db,
                sig_cfg,
                mainboard_only=args.mainboard_only or (mode == "first_board_resonance_ignition"),
            )

    (args.out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
