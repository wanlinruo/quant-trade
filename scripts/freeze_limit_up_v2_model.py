#!/usr/bin/env python3
"""Freeze an as-of limit_up_v2 expert artifact and its dedicated PSI drift reference."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import date
from pathlib import Path

from qsys.research.limit_up_v2.arena import _policy_from_metadata
from qsys.research.limit_up_v2.features import VALID_POOLS
from qsys.research.limit_up_v2.freeze import FreezeConfig, freeze_as_of_model
from qsys.research.limit_up_v2.models import VALID_GATE_SELECTION_MODES
from qsys.research.limit_up_v2.outcomes import ARENA_ENTRY_MODES, ARENA_EXIT_POLICIES


def _git_sha() -> str:
    res = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    return res.stdout.strip() if res.returncode == 0 else "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--as-of", required=True, help="Cutoff trading date YYYY-MM-DD")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pool", choices=VALID_POOLS, default="continuation")
    parser.add_argument("--entry-mode", choices=ARENA_ENTRY_MODES, default="overnight_limit_queue")
    parser.add_argument("--exit-policy", choices=ARENA_EXIT_POLICIES, default="two_stage_limit_hold")
    parser.add_argument("--half-life", type=int, default=120)
    parser.add_argument("--calibration-sessions", type=int, default=60)
    parser.add_argument("--drift-holdout-sessions", type=int, default=30)
    parser.add_argument("--gate-valid-sessions", type=int, default=120)
    parser.add_argument("--gate-policy-json", default="")
    parser.add_argument("--gate-selection-mode", choices=VALID_GATE_SELECTION_MODES, default="legacy_sharpe")
    parser.add_argument("--min-utility-floor", type=float, default=0.005)
    parser.add_argument("--include-auction-0925", action="store_true")
    parser.add_argument("--include-theme-echelon", action="store_true")
    parser.add_argument("--top-k-selection", type=int, default=None)
    parser.add_argument(
        "--ranking-label-mode",
        choices=("same_as_entry", "auction_limit_gate_proxy"),
        default="same_as_entry",
        help="Explicit ranking label contract (required='auction_limit_gate_proxy' for intraday_broken_reseal_0925)",
    )
    parser.add_argument("--require-minute-entry", action="store_true")
    parser.add_argument("--backend", choices=("lightgbm", "sklearn"), default="lightgbm")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--no-intraday-micro", action="store_true")
    parser.add_argument("--source-sha", default=None)
    args = parser.parse_args(argv)

    gate_policy = (
        _policy_from_metadata({"gate_policy": json.loads(args.gate_policy_json)})
        if args.gate_policy_json
        else None
    )
    cfg = FreezeConfig(
        as_of=date.fromisoformat(args.as_of),
        pool=args.pool,
        entry_mode=args.entry_mode,
        exit_policy=args.exit_policy,
        half_life_days=max(args.half_life, 1),
        calibration_sessions=max(args.calibration_sessions, 5),
        drift_holdout_sessions=max(args.drift_holdout_sessions, 0),
        gate_valid_sessions=max(args.gate_valid_sessions, 0),
        backend=args.backend,
        threads=max(args.threads, 1),
        include_intraday_micro=not args.no_intraday_micro,
        include_auction_0925=args.include_auction_0925,
        include_theme_echelon=args.include_theme_echelon,
        top_k_selection=args.top_k_selection,
        ranking_label_mode=args.ranking_label_mode,
        gate_selection_mode=args.gate_selection_mode,
        min_utility_floor=args.min_utility_floor,
        require_minute_entry=args.require_minute_entry,
        gate_policy=gate_policy,
    )
    manifest = freeze_as_of_model(
        args.warehouse,
        args.out,
        cfg,
        source_sha=args.source_sha or _git_sha(),
    )
    print(json.dumps({
        "artifact_path": manifest["artifact_path"],
        "artifact_sha": manifest["artifact_sha"],
        "drift_status": manifest["drift_status"],
        "gate_policy": manifest["gate_policy"],
        "boundaries": manifest["boundaries"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
