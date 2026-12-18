"""Scheduled Arena scoring and isolated replays of published batches."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable
from datetime import date, datetime, time as dt_time
from pathlib import Path

from qsys.ops.services import ServiceRun
from qsys.research.limit_up_v2.arena import (
    SHANGHAI,
    ArenaInputsNotReady,
    BackfillSummary,
    _build_arena_snapshots,
    arena_prev_prediction_date,
    arena_target_session,
    backfill_arena_outcomes_detailed,
    require_arena_limit_list,
    score_arena_day,
    shared_warehouse_lock,
)
from qsys.research.limit_up_v2.arena_route_b import (
    DEFAULT_MIN_MARKET_COVERAGE,
    ROUTE_B_ENTRY_MODE,
    build_route_b_snapshot_batch,
    count_a_share_auction_symbols,
    extract_board_raw_0925_quotes,
    load_verified_premarket_88d_cache,
    load_warehouse_premarket_limits,
    prepare_premarket_88d_cache,
    publish_route_b_snapshots_with_deadline,
    verify_auction_0925_timing,
    write_verified_quotes_snapshot,
)
from qsys.research.limit_up_v2.arena_store import ArenaReader, ArenaWriter, arena_replay_path


_CURSOR_ACTION_LABELS = {
    "initialized": "游标初始化",
    "advanced": "游标推进",
    "wrapped": "游标回卷",
    "corrupt_reset": "损坏游标已重置",
    "preserved_on_budget": "游标保持",
    "cas_skipped": "游标并发跳过",
}


def _format_backfill_detail(summary: BackfillSummary) -> str:
    parts = [
        f"写入 {summary.recorded}",
        f"未平仓 {summary.pending_unclosed}",
        f"待补数 {summary.pending_incomplete}",
        f"剩余待结算 {summary.pending_remaining}",
    ]
    detail = "，".join(parts)
    if summary.oldest_pending_date is not None:
        detail += f"（最老待处理 {summary.oldest_pending_date.isoformat()}）"
    if summary.stopped_by_budget:
        detail += "；达到时间预算已提前收口"
    cursor_label = _CURSOR_ACTION_LABELS.get(summary.cursor_action)
    if cursor_label:
        detail += f"；{cursor_label}"
    return detail


def score_daily(
    warehouse: Path,
    state: Path,
    service_runs: Path,
    warehouse_lock: Path,
    *,
    threads: int,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    backfill_max_days: int = 20,
    backfill_batch_days: int = 5,
    backfill_max_rows: int = 2000,
    backfill_time_budget_s: float = 120.0,
    limit_list_wait_s: float = 600.0,
    cache_dir: Path | None = None,
) -> None:
    if now is not None and clock is not None:
        raise ValueError("specify at most one of now or clock")
    if now is not None and now.tzinfo is None:
        raise ValueError("now must include timezone")

    def _current_time() -> datetime:
        if clock is not None:
            ts = clock()
            if ts.tzinfo is None:
                raise ValueError("clock must return timezone-aware datetime")
            return ts.astimezone(SHANGHAI)
        if now is not None:
            return now.astimezone(SHANGHAI)
        return datetime.now(SHANGHAI)

    start_time = _current_time()
    day = start_time.date()
    use_live_clock = now is None and clock is None
    with ServiceRun.open(service_runs, "limit-up-arena") as run:
        run.session = day
        with run.step("解析交易日历", interface="仓库只读", table="trading_calendar"):
            with shared_warehouse_lock(warehouse_lock):
                target = arena_target_session(warehouse, day)
        if target is None:
            run.skip("当日休市")
            return

        reader = ArenaReader(state)
        with run.step("回填历史已结算结果", interface="仓库只读", table="arena_outcomes") as step:
            summary = backfill_arena_outcomes_detailed(
                warehouse,
                None,
                reader,
                observed_at=None if use_live_clock else _current_time(),
                warehouse_lock=warehouse_lock,
                lock_timeout_s=15.0,
                max_prediction_days=backfill_max_days,
                batch_prediction_days=backfill_batch_days,
                max_rows=backfill_max_rows,
                time_budget_s=backfill_time_budget_s,
                use_cursor=True,
            )
            step.rows = summary.recorded
            step.detail = _format_backfill_detail(summary)

        with run.step("等待当日涨停数据", interface="仓库只读", table="limit_list_daily"):
            deadline = time.monotonic() + max(0.0, limit_list_wait_s)
            while True:
                try:
                    with shared_warehouse_lock(warehouse_lock, timeout_s=5):
                        require_arena_limit_list(warehouse, day)
                    break
                except (ArenaInputsNotReady, TimeoutError):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(10)

        active_models = [
            m for m in reader.list_models()
            if m.role in {"champion", "challenger"}
        ]
        if not active_models:
            raise ValueError("赛马场没有已登记的活动模型")
        overnight_models = [m for m in active_models if m.entry_mode != ROUTE_B_ENTRY_MODE]
        route_b_models = [m for m in active_models if m.entry_mode == ROUTE_B_ENTRY_MODE]

        with run.step("生成前瞻评分", table="arena_snapshots") as step:
            if not overnight_models:
                step.detail = "无活动隔夜模型，跳过隔夜评分"
                step.rows = 0
            else:
                overnight_ids = {m.model_id for m in overnight_models}
                existing_overnight = [
                    s for s in reader.list_snapshots(start_date=day, end_date=day)
                    if str(s["model_id"]) in overnight_ids
                ]
                if existing_overnight:
                    if {str(s["model_id"]) for s in existing_overnight} != overnight_ids:
                        raise ValueError("当日评分已存在，但活动隔夜模型与原批次不一致")
                    step.detail = "当日评分已完整发布"
                    step.rows = len(existing_overnight)
                else:
                    published = score_arena_day(
                        warehouse, ArenaWriter(state), reader, day, target, threads=threads,
                        warehouse_lock=warehouse_lock, require_fresh_limit_list=True,
                        generated_at=now if now is not None else None,
                        clock=_current_time if clock is not None else None,
                    )
                    step.rows = sum(published.values())
                    step.detail = f"目标交易日 {target}"

        if route_b_models:
            resolved_cache_dir = cache_dir if cache_dir is not None else (state.parent / "cache")
            route_b_pools = sorted({m.pool for m in route_b_models})
            with run.step("预计算次日 88 维盘前缓存", interface="仓库只读", table="premarket_88d_cache") as step:
                total_cand_rows = 0
                reused_pools: list[str] = []
                built_pools: list[str] = []
                for pool in route_b_pools:
                    try:
                        cached_cand, _, _ = load_verified_premarket_88d_cache(
                            resolved_cache_dir, day, target, pool=pool,
                        )
                        total_cand_rows += cached_cand.height
                        reused_pools.append(pool)
                    except (FileNotFoundError, ValueError):
                        meta = prepare_premarket_88d_cache(
                            warehouse,
                            day,
                            target,
                            resolved_cache_dir,
                            pool=pool,
                            threads=threads,
                            warehouse_lock=warehouse_lock,
                            lock_timeout_s=30.0,
                        )
                        total_cand_rows += int(meta["candidate_rows"])
                        built_pools.append(pool)
                step.rows = total_cand_rows
                step.detail = (
                    f"目标交易日 {target}；新构建={built_pools or '无'}，复用={reused_pools or '无'}"
                )


def score_auction_daily(
    warehouse: Path,
    state: Path,
    service_runs: Path,
    warehouse_lock: Path,
    board_state_root: Path,
    *,
    cache_dir: Path | None = None,
    min_market_coverage: float = DEFAULT_MIN_MARKET_COVERAGE,
    poll_interval_s: float = 2.0,
    wait_deadline: dt_time = dt_time(9, 29, 15),
    infer_deadline: dt_time = dt_time(9, 29, 35),
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, bool]:
    """Scheduled 09:25 Route B auction scoring with strict PIT & deadline budgets (#835 PR 1B)."""
    if now is not None and clock is not None:
        raise ValueError("specify at most one of now or clock")
    if now is not None and now.tzinfo is None:
        raise ValueError("now must include timezone")

    def _current_time() -> datetime:
        if clock is not None:
            ts = clock()
            if ts.tzinfo is None:
                raise ValueError("clock must return timezone-aware datetime")
            return ts.astimezone(SHANGHAI)
        if now is not None:
            return now.astimezone(SHANGHAI)
        return datetime.now(SHANGHAI)

    start_time = _current_time()
    target_day = start_time.date()
    wait_cutoff = datetime.combine(target_day, wait_deadline, tzinfo=SHANGHAI)
    infer_cutoff = datetime.combine(target_day, infer_deadline, tzinfo=SHANGHAI)
    resolved_cache_dir = cache_dir if cache_dir is not None else (state.parent / "cache")

    def _remaining_wait_s() -> float:
        return (wait_cutoff - _current_time()).total_seconds()

    with ServiceRun.open(service_runs, "limit-up-arena-auction") as run:
        run.session = target_day
        with run.step("解析交易日历", interface="仓库只读", table="trading_calendar") as step:
            rem = _remaining_wait_s()
            if rem <= 0:
                raise TimeoutError(
                    f"超过 09:25 竞价评分等待截止 {wait_cutoff.isoformat()}，放弃评分"
                )
            with shared_warehouse_lock(warehouse_lock, timeout_s=max(0.5, min(5.0, rem))):
                pred_day = arena_prev_prediction_date(warehouse, target_day)
            step.detail = f"前序预测日 {pred_day}" if pred_day is not None else "当日休市"
        if pred_day is None:
            run.skip("当日休市")
            return {}

        reader = ArenaReader(state)
        route_b_models = [
            m for m in reader.list_models()
            if m.role in {"champion", "challenger"} and m.entry_mode == ROUTE_B_ENTRY_MODE
        ]
        if not route_b_models:
            run.skip("无活动 09:25 路线 B 模型")
            return {}

        route_b_ids = {m.model_id for m in route_b_models}
        existing_rb = [
            s for s in reader.list_snapshots(start_date=pred_day, end_date=pred_day)
            if str(s["model_id"]) in route_b_ids
        ]
        if existing_rb:
            if {str(s["model_id"]) for s in existing_rb} != route_b_ids:
                raise ValueError("当日 09:25 路线 B 评分已存在，但活动模型与原批次不一致")
            run.skip("当日 09:25 路线 B 评分已完整发布")
            return {mid: False for mid in sorted(route_b_ids)}

        route_b_pools = sorted({m.pool for m in route_b_models})
        cached_by_pool: dict[str, tuple[object, object]] = {}
        max_t1_a_share_universe = 0
        with run.step("校验盘前 88 维缓存", interface="缓存只读", table="premarket_88d_cache") as step:
            total_cands = 0
            for pool in route_b_pools:
                cand_df, ctx_df, _ = load_verified_premarket_88d_cache(
                    resolved_cache_dir, pred_day, target_day, pool=pool,
                )
                cached_by_pool[pool] = (cand_df, ctx_df)
                total_cands += cand_df.height
                max_t1_a_share_universe = max(
                    max_t1_a_share_universe,
                    count_a_share_auction_symbols(ctx_df, label=f"premarket_market_ctx({pool})"),
                )
            if max_t1_a_share_universe == 0:
                raise ValueError("premarket_market_ctx contains no active A-share symbols")
            step.rows = total_cands
            step.detail = f"预测日 {pred_day} -> 目标日 {target_day}，池={route_b_pools}"

        min_frame_symbols = max(1, math.ceil(max_t1_a_share_universe * min_market_coverage))
        limits_df = None
        quotes_df = None
        quote_published_at = None

        with run.step("等待当日限价与 09:25 全市场快照", interface="board/仓库只读", table="raw_quotes_0925") as step:
            while True:
                rem = _remaining_wait_s()
                if rem <= 0:
                    raise TimeoutError(
                        f"在截止 {wait_cutoff.isoformat()} 前未就绪当日涨跌停或 09:25 完整快照 "
                        f"(limits_ready={limits_df is not None}, quotes_ready={quotes_df is not None})"
                    )
                if quotes_df is None:
                    extracted = extract_board_raw_0925_quotes(
                        board_state_root,
                        target_day,
                        min_frame_symbols=min_frame_symbols,
                        window_end=wait_deadline,
                    )
                    if extracted is not None:
                        quotes_df, quote_published_at = extracted
                        # 原始库盘后会压缩；限价未到也应保留首个合格帧，供隔离复盘。
                        run_id = f"{target_day:%Y%m%d}-{os.getpid()}"
                        write_verified_quotes_snapshot(
                            resolved_cache_dir,
                            target_day,
                            quotes_df,
                            quote_published_at,
                            source="limit_up_board_raw_sqlite",
                            run_id=run_id,
                        )
                rem = _remaining_wait_s()
                if rem <= 0:
                    continue
                if limits_df is None:
                    try:
                        with shared_warehouse_lock(warehouse_lock, timeout_s=max(0.5, min(5.0, rem))):
                            if _remaining_wait_s() <= 0:
                                continue
                            limits_df = load_warehouse_premarket_limits(
                                warehouse,
                                target_day,
                                min_pre_close_coverage=min_market_coverage,
                            )
                    except (ArenaInputsNotReady, TimeoutError):
                        limits_df = None
                if _remaining_wait_s() <= 0:
                    continue
                if limits_df is not None and quotes_df is not None and quote_published_at is not None:
                    break
                sleep_s = min(max(poll_interval_s, 0.05), max(0.0, _remaining_wait_s()))
                if sleep_s <= 0:
                    continue
                time.sleep(sleep_s)

            step.rows = quotes_df.height
            step.detail = f"快照时刻 {quote_published_at.isoformat()}，限价行数 {limits_df.height}"

        with run.step("发布 09:25 路线 B 评分", table="arena_snapshots") as step:
            cur = _current_time()
            if cur >= infer_cutoff:
                raise TimeoutError(
                    f"进入推理前已越过计算预算截止 {infer_cutoff.isoformat()} (当前 {cur.isoformat()})"
                )
            verify_auction_0925_timing(target_day, quote_published_at, cur, is_replay=False)
            combined_batch = []
            for pool in route_b_pools:
                cand_df, ctx_df = cached_by_pool[pool]
                combined_batch.extend(
                    build_route_b_snapshot_batch(
                        reader,
                        pred_day,
                        target_day,
                        premarket_88d_df=cand_df,
                        market_ctx_df=ctx_df,
                        market_quotes_df=quotes_df,
                        premarket_limits_df=limits_df,
                        quote_published_at=quote_published_at,
                        generated_at=cur,
                        archive_dir=resolved_cache_dir,
                        pool=pool,
                        min_market_coverage=min_market_coverage,
                        is_replay=False,
                    )
                )
            writer = ArenaWriter(state)
            all_published = publish_route_b_snapshots_with_deadline(
                writer,
                combined_batch,
                target_day,
                clock=_current_time,
                is_replay=False,
            )
            step.rows = sum(all_published.values())
            step.detail = f"预测日 {pred_day} -> 目标日 {target_day}，发布 {step.rows} 个模型"
        return all_published


def replay_arena_day(
    warehouse: Path, state: Path, day: date, warehouse_lock: Path, *, threads: int,
) -> int:
    reader = ArenaReader(state)
    with reader.read_session() as con:
        originals = reader.list_snapshots(start_date=day, end_date=day, con=con)
        models = {m.model_id: m for m in reader.list_models(con=con)}
    targets = {date.fromisoformat(s["target_session"]) for s in originals}
    if len(targets) != 1:
        raise ValueError("重评需要一批已发布且目标交易日一致的原始评分")
    target = targets.pop()
    with shared_warehouse_lock(warehouse_lock):
        if arena_target_session(warehouse, day) != target:
            raise ValueError("当前交易日历与原始评分的目标交易日不一致")

    replay_path = arena_replay_path(state, day)
    if replay_path.exists():
        existing = ArenaReader(replay_path).list_snapshots(start_date=day, end_date=day)
        if existing:
            if {(s["model_id"], s["target_session"]) for s in existing} != {
                (s["model_id"], s["target_session"]) for s in originals
            }:
                raise ValueError("重评账本与原始评分批次不一致")
            return 0

    original_models = [models[s["model_id"]].model_copy(update={"role": s["model_role"]}) for s in originals]
    batch = _build_arena_snapshots(
        warehouse, reader, day, target, original_models, datetime.now(SHANGHAI),
        threads=threads, warehouse_lock=warehouse_lock, require_fresh_limit_list=True,
    )
    writer = ArenaWriter(replay_path)
    for model in original_models:
        writer.register_model(model)
    return sum(writer.publish_snapshots_batch(batch).values())
