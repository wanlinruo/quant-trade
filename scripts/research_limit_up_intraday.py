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
from qsys.research.limit_up_v2.outcomes import VALID_EXIT_POLICIES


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
    parser.add_argument(
        "--exit-policy",
        choices=VALID_EXIT_POLICIES,
        default="two_stage_limit_hold",
    )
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

    exit_caveat = (
        "Strict causal next-minute exit (11:25->11:26, 14:25->14:26; fill uses next-bar open with whole-minute volume>0 confirmation at visible_at; intraday exit state machine does not require EOD close, while strict session watermarks still follow daily table publication; #824)."
        if args.exit_policy == "two_stage_limit_hold_next_min"
        else (
            "Next-open exit policy."
            if args.exit_policy == "next_open"
            else "Legacy two_stage_limit_hold same-bar checkpoint exit (use --exit-policy two_stage_limit_hold_next_min for strict next-minute execution; #824)."
        )
    )

    report: dict[str, object] = {
        "created_at": datetime.now().astimezone().isoformat(),
        "warehouse": str(args.warehouse),
        "exit_policy": args.exit_policy,
        "exit_engine_caveat": exit_caveat,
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
                exit_policy=args.exit_policy,
            )
            trades = run_intraday_signal_backtest(args.warehouse, candidates, bt_cfg)
            trades_name = (
                f"trades_{mode}.parquet"
                if args.exit_policy == "two_stage_limit_hold"
                else f"trades_{mode}_{args.exit_policy}.parquet"
            )
            trades.write_parquet(args.out / trades_name, compression="zstd")
            summary = summarise_intraday_splits(args.warehouse, trades, portfolio_cfg)
            exit_reason_counts: dict[str, int] = {}
            filled_count = (
                int(trades.filter(pl.col("outcome_filled") == True).height)  # noqa: E712
                if (not trades.is_empty() and "outcome_filled" in trades.columns)
                else int(trades.height)
            )
            if not trades.is_empty() and "outcome_exit_reason" in trades.columns:
                for rec in (
                    trades.group_by("outcome_exit_reason")
                    .len()
                    .sort("outcome_exit_reason")
                    .iter_rows(named=True)
                ):
                    key = str(rec["outcome_exit_reason"] or "")
                    exit_reason_counts[key] = exit_reason_counts.get(key, 0) + int(rec["len"])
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
                "trades_file": trades_name,
                "total_rows": int(trades.height),
                "filled_count": filled_count,
                "exit_reason_counts": exit_reason_counts,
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

    report_name = (
        "report.json"
        if args.exit_policy == "two_stage_limit_hold"
        else f"report_{args.exit_policy}.json"
    )
    (args.out / report_name).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
