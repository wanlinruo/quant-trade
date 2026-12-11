#!/usr/bin/env python3
"""CLI for the limit-up v2 Shadow Arena, promotion gate, and overnight briefing."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from qsys.research.limit_up_v2.common import file_sha256
from qsys.research.limit_up_v2.arena import (
    PromotionGateConfig,
    _policy_from_metadata,
    backfill_arena_outcomes,
    evaluate_challenger_promotion,
    score_arena_day,
)
from qsys.research.limit_up_v2.arena_store import (
    ArenaModelRecord,
    ArenaReader,
    ArenaWriter,
)
from qsys.research.limit_up_v2.briefing import (
    build_overnight_briefing,
    build_weekly_error_ledger,
    render_briefing_markdown,
)
from qsys.research.limit_up_v2.daily_score import replay_arena_day, score_daily
from qsys.research.limit_up_v2.features import VALID_POOLS
from qsys.research.limit_up_v2.outcomes import ARENA_EXIT_POLICIES, VALID_ENTRY_MODES


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _dump(obj: object) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state", type=Path, required=True,
        help="Path to isolated arena SQLite file (e.g. var/limit-up-arena.sqlite3)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_reg = sub.add_parser("register", help="Register a champion or challenger model artifact")
    p_reg.add_argument("--model-id", required=True)
    p_reg.add_argument("--role", choices=("champion", "challenger"), required=True)
    p_reg.add_argument("--pool", choices=VALID_POOLS, required=True)
    p_reg.add_argument("--entry-mode", choices=VALID_ENTRY_MODES, required=True)
    p_reg.add_argument("--exit-policy", choices=ARENA_EXIT_POLICIES, required=True)
    p_reg.add_argument("--artifact", type=Path, required=True)
    p_reg.add_argument("--gate-policy-json", default="")
    p_reg.add_argument("--drift-reference-json", default="")

    p_score = sub.add_parser("score", help="Score all active arena models for a prediction day")
    p_score.add_argument("--warehouse", type=Path, required=True)
    p_score.add_argument("--prediction-date", required=True)
    p_score.add_argument("--target-session", required=True)
    p_score.add_argument("--top-k", type=int, default=20)
    p_score.add_argument("--threads", type=int, default=2)
    p_score.add_argument("--warehouse-lock", type=Path, default=None)
    p_score.add_argument("--lock-timeout-s", type=float, default=60.0)

    p_daily = sub.add_parser("score-daily", help="Score today's session and write a service run")
    p_replay = sub.add_parser("replay-score", help="Re-score an original batch in a separate ledger")
    for task in (p_daily, p_replay):
        task.add_argument("--warehouse", type=Path, required=True)
        task.add_argument("--warehouse-lock", type=Path, required=True)
        task.add_argument("--threads", type=int, default=1)
    p_daily.add_argument("--service-runs", type=Path, required=True)
    p_replay.add_argument("--prediction-date", type=date.fromisoformat, required=True)

    p_obs = sub.add_parser("observe", help="Backfill immutable outcomes for settled arena picks")
    p_obs.add_argument("--warehouse", type=Path, required=True)
    p_obs.add_argument("--warehouse-lock", type=Path, default=None)
    p_obs.add_argument("--lock-timeout-s", type=float, default=60.0)

    p_chk = sub.add_parser("check-promotion", help="Evaluate challenger against champion (propose only)")
    p_chk.add_argument("--challenger-id", required=True)
    p_chk.add_argument("--min-sessions", type=int, default=60,
                       help="Minimum settled prospective sessions (hard floor: 60)")
    p_chk.add_argument("--min-fills", type=int, default=30,
                       help="Minimum closed fills (hard floor: 30)")

    p_pro = sub.add_parser("promote", help="Explicitly approve a promotion proposal")
    p_pro.add_argument("--proposal-id", required=True)
    p_pro.add_argument("--approved-by", required=True)

    p_ret = sub.add_parser("retire-model", help="Explicitly retire a defective champion or challenger")
    p_ret.add_argument("--model-id", required=True)
    p_ret.add_argument("--reason", required=True)
    p_ret.add_argument("--actor", required=True)

    p_br = sub.add_parser("briefing", help="Generate read-only overnight decision briefing")
    p_br.add_argument("--prediction-date", required=True)
    p_br.add_argument("--format", choices=("markdown", "json"), default="markdown")
    p_br.add_argument("--out", type=Path, default=None, help="Optional atomic output file path")

    p_err = sub.add_parser("error-ledger", help="Generate weekly error-analysis ledger")
    p_err.add_argument("--end-date", required=True)
    p_err.add_argument("--lookback-days", type=int, default=20)
    p_err.add_argument("--model-id", default=None)

    args = parser.parse_args(argv)

    if args.command == "register":
        writer = ArenaWriter(args.state)
        metadata = {}
        if args.gate_policy_json:
            metadata["gate_policy"] = json.loads(args.gate_policy_json)
            _policy_from_metadata(metadata)  # fail-fast on unknown fields like 'min_fill'
        if args.drift_reference_json:
            metadata["drift_reference"] = json.loads(args.drift_reference_json)
        rec = ArenaModelRecord(
            model_id=args.model_id,
            role=args.role,
            pool=args.pool,
            entry_mode=args.entry_mode,
            exit_policy=args.exit_policy,
            artifact_path=str(args.artifact.resolve()),
            artifact_sha=file_sha256(args.artifact),
            registered_at=datetime.now(SHANGHAI),
            metadata=metadata,
        )
        writer.register_model(rec)
        _dump({"registered": rec.model_id, "role": rec.role, "artifact_sha": rec.artifact_sha})
        return 0

    if args.command == "score":
        writer = ArenaWriter(args.state)
        reader = ArenaReader(args.state)
        res = score_arena_day(
            args.warehouse, writer, reader,
            date.fromisoformat(args.prediction_date),
            date.fromisoformat(args.target_session),
            top_k=args.top_k, threads=args.threads,
            warehouse_lock=args.warehouse_lock,
            lock_timeout_s=args.lock_timeout_s,
        )
        _dump({"published": res})
        return 0

    if args.command == "score-daily":
        score_daily(args.warehouse, args.state, args.service_runs, args.warehouse_lock, threads=args.threads)
        return 0

    if args.command == "replay-score":
        published = replay_arena_day(
            args.warehouse, args.state, args.prediction_date, args.warehouse_lock, threads=args.threads,
        )
        _dump({"replayed_models": published})
        return 0

    if args.command == "observe":
        reader = ArenaReader(args.state)
        count = backfill_arena_outcomes(
            args.warehouse, None, reader,
            warehouse_lock=args.warehouse_lock,
            lock_timeout_s=args.lock_timeout_s,
        )
        _dump({"recorded_outcomes": count})
        return 0

    if args.command == "check-promotion":
        writer = ArenaWriter(args.state)
        reader = ArenaReader(args.state)
        cfg = PromotionGateConfig(
            min_sessions=args.min_sessions, min_fills=args.min_fills,
        )
        verdict = evaluate_challenger_promotion(writer, reader, args.challenger_id, config=cfg)
        _dump(verdict)
        return 0

    if args.command == "promote":
        writer = ArenaWriter(args.state)
        updated = writer.approve_promotion(
            args.proposal_id,
            approved_by=args.approved_by,
            decided_at=datetime.now(SHANGHAI),
        )
        _dump(updated.model_dump(mode="json"))
        return 0

    if args.command == "retire-model":
        writer = ArenaWriter(args.state)
        res = writer.retire_model(
            args.model_id,
            reason=args.reason,
            retired_by=args.actor,
            retired_at=datetime.now(SHANGHAI),
        )
        _dump(res)
        return 0

    if args.command == "briefing":
        reader = ArenaReader(args.state)
        data = build_overnight_briefing(reader, date.fromisoformat(args.prediction_date))
        rendered = (
            render_briefing_markdown(data)
            if args.format == "markdown"
            else json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n"
        )
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            tmp = args.out.with_suffix(args.out.suffix + ".tmp")
            tmp.write_text(rendered, encoding="utf-8")
            tmp.replace(args.out)
        else:
            print(rendered, end="" if rendered.endswith("\n") else "\n")
        return 0

    if args.command == "error-ledger":
        reader = ArenaReader(args.state)
        ledger = build_weekly_error_ledger(
            reader, date.fromisoformat(args.end_date),
            lookback_days=args.lookback_days, model_id=args.model_id,
        )
        _dump(ledger)
        return 0

    raise ValueError(f"unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
