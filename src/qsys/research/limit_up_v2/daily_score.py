"""Scheduled Arena scoring and isolated replays of published batches."""

from __future__ import annotations

import time
from datetime import date, datetime
from pathlib import Path

from qsys.ops.services import ServiceRun
from qsys.research.limit_up_v2.arena import (
    SHANGHAI,
    ArenaInputsNotReady,
    _build_arena_snapshots,
    arena_target_session,
    require_arena_limit_list,
    score_arena_day,
    shared_warehouse_lock,
)
from qsys.research.limit_up_v2.arena_store import ArenaReader, ArenaWriter, arena_replay_path


def score_daily(
    warehouse: Path, state: Path, service_runs: Path, warehouse_lock: Path, *, threads: int,
) -> None:
    day = datetime.now(SHANGHAI).date()
    with ServiceRun.open(service_runs, "limit-up-arena") as run:
        run.session = day
        with run.step("解析交易日历", interface="仓库只读", table="trading_calendar"):
            with shared_warehouse_lock(warehouse_lock):
                target = arena_target_session(warehouse, day)
        if target is None:
            run.skip("当日休市")
            return

        reader = ArenaReader(state)
        with run.step("等待当日涨停数据", interface="仓库只读", table="limit_list_daily"):
            deadline = time.monotonic() + 600
            while True:
                try:
                    with shared_warehouse_lock(warehouse_lock, timeout_s=5):
                        require_arena_limit_list(warehouse, day)
                    break
                except (ArenaInputsNotReady, TimeoutError):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(10)

        with run.step("生成前瞻评分", table="arena_snapshots") as step:
            active_ids = {m.model_id for m in reader.list_models() if m.role in {"champion", "challenger"}}
            if not active_ids:
                raise ValueError("赛马场没有已登记的活动模型")
            existing = reader.list_snapshots(start_date=day, end_date=day)
            if existing:
                if {str(s["model_id"]) for s in existing} != active_ids:
                    raise ValueError("当日评分已存在，但活动模型与原批次不一致")
                step.detail = "当日评分已完整发布"
                step.rows = len(existing)
                return
            published = score_arena_day(
                warehouse, ArenaWriter(state), reader, day, target, threads=threads,
                warehouse_lock=warehouse_lock, require_fresh_limit_list=True,
            )
            step.rows = sum(published.values())
            step.detail = f"目标交易日 {target}"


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
