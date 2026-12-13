"""数据到达（#709 B4a，原型“今日已到达 / 最晚到达”）：由服务登记表与 ServiceRun 纯派生。

- 应到集合：数据总览核心表（非原始层）中，被某个每日执行（``cadence=daily``）服务的 ``writes`` 列出的表。
- 已到达：目标交易日内，写这张表的服务有一次 ``succeeded`` 运行；到达时刻取该次 ``finished_at``，
  多个服务写同一张表时取最晚一次成功。
- 目标交易日：不晚于今天的最近交易日（来自 warehouse 交易日历）；读不到日历时为 None，整体不可用。
- 未到达的表按服务 ``due`` 是否已过分成“未到截止”与“已过截止”，不推算会不会到。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from qsys.ops.services import SERVICES, load_runs, run_session
from qsys.webapp.contracts.data import DataArrival, TableArrival

SHANGHAI = ZoneInfo("Asia/Shanghai")
SUCCEEDED = "succeeded"


def _aware(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=SHANGHAI)


def producers(core_tables: Iterable[str]) -> dict[str, list]:
    """核心表 → 每日写它的服务（按登记顺序）。"""
    core = set(core_tables)
    out: dict[str, list] = {}
    for spec in SERVICES:
        if spec.cadence != "daily":
            continue
        for table in spec.writes:
            if table in core:
                out.setdefault(table, []).append(spec)
    return out


def data_arrival(runs_root: Path, core_tables: Iterable[str],
                 trading_days: Callable[[date, date], dict[date, bool]] | None,
                 now: datetime) -> DataArrival:
    now = now if now.tzinfo else now.replace(tzinfo=SHANGHAI)
    today = now.astimezone(SHANGHAI).date()
    if trading_days is None:
        return DataArrival(available=False, message="交易日历未配置", session=None, expected=0, arrived=0,
                           latest=None, tables=[])
    try:
        days = trading_days(today - timedelta(days=20), today)
    except Exception as exc:  # noqa: BLE001
        return DataArrival(available=False, message=f"交易日历读取失败：{type(exc).__name__}", session=None,
                           expected=0, arrived=0, latest=None, tables=[])
    session = max((d for d, is_open in days.items() if is_open and d <= today), default=None)
    if session is None:
        return DataArrival(available=False, message="近 20 天没有交易日记录", session=None, expected=0,
                           arrived=0, latest=None, tables=[])
    mapping = producers(core_tables)
    runs_root_ok = runs_root.is_dir()
    # 补跑可能在次日凌晨，多读一天
    runs = load_runs(runs_root, session, min(today, session + timedelta(days=1))) if runs_root_ok else []
    session_str = session.isoformat()
    best: dict[str, datetime] = {}
    seen_services: set[str] = set()
    session_run_count = 0
    for run in runs:
        if run_session(run) != session_str:
            continue
        session_run_count += 1
        sid = str(run.get("service", ""))
        if sid:
            seen_services.add(sid)
        if run.get("status") != SUCCEEDED:
            continue
        finished = _aware(run.get("finished_at"))
        if finished is None:
            continue
        if sid not in best or finished > best[sid]:
            best[sid] = finished
    rows: list[TableArrival] = []
    for table in sorted(mapping):
        specs = mapping[table]
        hits = [(best[s.id], s) for s in specs if s.id in best]
        at, by = max(hits, key=lambda x: x[0]) if hits else (None, None)
        dues = [datetime.combine(session, time.fromisoformat(s.due), SHANGHAI) for s in specs if s.due]
        due = min(dues) if dues else None
        if at is not None:
            state, reason = "arrived", "arrived"
        elif due is not None and now >= due:
            state = "overdue"
            if any(s.id in seen_services for s in specs):
                reason = "task_failed"
            elif not runs_root_ok or session_run_count == 0:
                reason = "monitoring_missing"
            else:
                reason = "evidence_missing"
        else:
            state, reason = "pending", "pending"
        rows.append(TableArrival(table=table, services=[s.id for s in specs], arrived_at=at,
                                 by=by.id if by else None, due_at=due, state=state, reason=reason))
    arrived = [r for r in rows if r.arrived_at is not None]
    latest = max(arrived, key=lambda r: r.arrived_at) if arrived else None
    return DataArrival(available=True, message="", session=session, expected=len(rows), arrived=len(arrived),
                       latest=latest, tables=rows)
