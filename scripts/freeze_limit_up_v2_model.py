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
from qsys.research.limit_up_v2.models import GatePolicy
from qsys.research.limit_up_v2.outcomes import VALID_ENTRY_MODES, VALID_EXIT_POLICIES


def _git_sha() -> str:
    res = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    return res.stdout.strip() if res.returncode == 0 else "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--as-of", required=True, help="Cutoff trading date YYYY-MM-DD")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pool", choices=VALID_POOLS, default="continuation")
    parser.add_argument("--entry-mode", choices=VALID_ENTRY_MODES, default="overnight_limit_queue")
    parser.add_argument("--exit-policy", choices=VALID_EXIT_POLICIES, default="two_stage_limit_hold")
    parser.add_argument("--half-life", type=int, default=120)
    parser.add_argument("--calibration-sessions", type=int, default=60)
    parser.add_argument("--drift-holdout-sessions", type=int, default=30)
    parser.add_argument("--gate-policy-json", default="")
    parser.add_argument("--backend", choices=("lightgbm", "sklearn"), default="lightgbm")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--no-intraday-micro", action="store_true")
    parser.add_argument("--source-sha", default=None)
    args = parser.parse_args(argv)

    gate_policy = (
        _policy_from_metadata({"gate_policy": json.loads(args.gate_policy_json)})
        if args.gate_policy_json
        else GatePolicy(
            min_fill_prob=0.20, min_utility=0.002, max_tail_loss=0.06,
            allow_freezing=True, max_picks_per_day=3,
        )
    )
    cfg = FreezeConfig(
        as_of=date.fromisoformat(args.as_of),
        pool=args.pool,
        entry_mode=args.entry_mode,
        exit_policy=args.exit_policy,
        half_life_days=max(args.half_life, 1),
        calibration_sessions=max(args.calibration_sessions, 5),
        drift_holdout_sessions=max(args.drift_holdout_sessions, 0),
        backend=args.backend,
        threads=max(args.threads, 1),
        include_intraday_micro=not args.no_intraday_micro,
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
        "boundaries": manifest["boundaries"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
