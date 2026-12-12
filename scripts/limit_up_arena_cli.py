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
from qsys.research.limit_up_v2.daily_score import (
    arena_replay_path,
    replay_arena_day,
    score_auction_daily,
    score_daily,
)
from qsys.research.limit_up_v2.arena_route_b import (
    ROUTE_B_ENTRY_MODE,
    load_verified_premarket_88d_cache,
    prepare_premarket_88d_cache,
    score_arena_auction_day,
    validate_feature_columns_sha256,
    verify_quotes_provenance,
)
from qsys.research.limit_up_v2.features import VALID_POOLS
from qsys.research.limit_up_v2.outcomes import ARENA_ENTRY_MODES, ARENA_EXIT_POLICIES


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
    p_reg.add_argument("--entry-mode", choices=ARENA_ENTRY_MODES, required=True)
    p_reg.add_argument("--exit-policy", choices=ARENA_EXIT_POLICIES, required=True)
    p_reg.add_argument("--artifact", type=Path, required=True)
    p_reg.add_argument("--gate-policy-json", default="")
    p_reg.add_argument("--drift-reference-json", default="")
    p_reg.add_argument("--top-k-selection", type=int, default=None)
    p_reg.add_argument("--feature-columns-sha256", default="")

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
    p_daily.add_argument("--cache-dir", type=Path, default=None)
    p_replay.add_argument("--prediction-date", type=date.fromisoformat, required=True)

    p_auc_daily = sub.add_parser(
        "score-auction-daily",
        help="Scheduled 09:25 Route B auction scoring from board raw sqlite & warehouse",
    )
    p_auc_daily.add_argument("--warehouse", type=Path, required=True)
    p_auc_daily.add_argument("--warehouse-lock", type=Path, required=True)
    p_auc_daily.add_argument("--service-runs", type=Path, required=True)
    p_auc_daily.add_argument("--board-state-root", type=Path, required=True)
    p_auc_daily.add_argument("--cache-dir", type=Path, default=None)
    p_auc_daily.add_argument("--min-market-coverage", type=float, default=0.98)

    p_prep = sub.add_parser("prepare-premarket", help="Pre-compute T-1 static 88-dim cache for 09:25 auction models")
    p_prep.add_argument("--warehouse", type=Path, required=True)
    p_prep.add_argument("--prediction-date", required=True)
    p_prep.add_argument("--target-session", required=True)
    p_prep.add_argument("--cache-dir", type=Path, required=True)
    p_prep.add_argument("--pool", choices=VALID_POOLS, default="continuation")
    p_prep.add_argument("--threads", type=int, default=2)
    p_prep.add_argument("--warehouse-lock", type=Path, default=None)
    p_prep.add_argument("--lock-timeout-s", type=float, default=60.0)

    p_auc = sub.add_parser("score-auction", help="Score active 09:25 Route B models from live quotes & premarket limits")
    p_auc.add_argument("--prediction-date", required=True)
    p_auc.add_argument("--target-session", required=True)
    p_auc.add_argument("--cache-dir", type=Path, required=True)
    p_auc.add_argument("--quotes-parquet", type=Path, required=True)
    p_auc.add_argument("--limits-parquet", type=Path, required=True)
    p_auc.add_argument("--quote-published-at", required=True, help="ISO-8601 timestamp with timezone")
    p_auc.add_argument("--pool", choices=VALID_POOLS, default="continuation")
    p_auc.add_argument("--min-market-coverage", type=float, default=0.98)
    p_auc.add_argument("--replay", action="store_true")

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
        if args.top_k_selection is not None:
            if args.top_k_selection < 1:
                raise ValueError("--top-k-selection must be >= 1")
            metadata["top_k_selection"] = int(args.top_k_selection)
        if args.feature_columns_sha256:
            metadata["feature_columns_sha256"] = validate_feature_columns_sha256(
                args.feature_columns_sha256
            )
        if args.entry_mode == ROUTE_B_ENTRY_MODE:
            if "top_k_selection" not in metadata:
                raise ValueError(f"{ROUTE_B_ENTRY_MODE} registration requires --top-k-selection")
            if args.exit_policy != "two_stage_limit_hold_next_min":
                raise ValueError(
                    f"{ROUTE_B_ENTRY_MODE} registration requires --exit-policy two_stage_limit_hold_next_min"
                )
            if "feature_columns_sha256" not in metadata:
                raise ValueError(
                    f"{ROUTE_B_ENTRY_MODE} registration requires --feature-columns-sha256"
                )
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
        score_daily(
            args.warehouse,
            args.state,
            args.service_runs,
            args.warehouse_lock,
            threads=args.threads,
            cache_dir=args.cache_dir,
        )
        return 0

    if args.command == "score-auction-daily":
        published = score_auction_daily(
            args.warehouse,
            args.state,
            args.service_runs,
            args.warehouse_lock,
            args.board_state_root,
            cache_dir=args.cache_dir,
            min_market_coverage=args.min_market_coverage,
        )
        _dump({"published": published})
        return 0

    if args.command == "replay-score":
        published = replay_arena_day(
            args.warehouse, args.state, args.prediction_date, args.warehouse_lock, threads=args.threads,
        )
        _dump({"replayed_models": published})
        return 0

    if args.command == "prepare-premarket":
        meta = prepare_premarket_88d_cache(
            args.warehouse,
            date.fromisoformat(args.prediction_date),
            date.fromisoformat(args.target_session),
            args.cache_dir,
            pool=args.pool,
            threads=args.threads,
            warehouse_lock=args.warehouse_lock,
            lock_timeout_s=args.lock_timeout_s,
        )
        _dump(meta)
        return 0

    if args.command == "score-auction":
        import polars as pl

        p_day = date.fromisoformat(args.prediction_date)
        t_day = date.fromisoformat(args.target_session)
        quote_ts = datetime.fromisoformat(args.quote_published_at)
        cand_df, ctx_df, _ = load_verified_premarket_88d_cache(
            args.cache_dir, p_day, t_day, pool=args.pool,
        )
        quotes_df = pl.read_parquet(args.quotes_parquet)
        verify_quotes_provenance(args.quotes_parquet, quotes_df, t_day, quote_ts)
        limits_df = pl.read_parquet(args.limits_parquet)

        reader = ArenaReader(args.state)
        if args.replay:
            ledger_path = arena_replay_path(args.state, p_day)
            writer = ArenaWriter(ledger_path)
            for model in reader.list_models():
                if (
                    model.role in {"champion", "challenger"}
                    and model.entry_mode == ROUTE_B_ENTRY_MODE
                    and model.pool == args.pool
                ):
                    writer.register_model(model)
        else:
            ledger_path = args.state
            writer = ArenaWriter(ledger_path)

        published = score_arena_auction_day(
            reader,
            writer,
            p_day,
            t_day,
            premarket_88d_df=cand_df,
            market_ctx_df=ctx_df,
            market_quotes_df=quotes_df,
            premarket_limits_df=limits_df,
            quote_published_at=quote_ts,
            archive_dir=args.cache_dir,
            pool=args.pool,
            min_market_coverage=args.min_market_coverage,
            is_replay=bool(args.replay),
        )
        _dump({
            "published": published,
            "is_replay": bool(args.replay),
            "ledger_path": str(ledger_path),
        })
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
