"""AI 涨停查询（设计文档 §8.12）：把影子榜单与研究回测读取器的结果映射为对外契约。

状态与消息取读取器的判断，不另行推断；模型与数据的内部指纹不进入契约。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import structlog

from qsys.webapp.contracts.ailu import (
    Calibration,
    CalibrationBin,
    ResearchBoard,
    ResearchDay,
    ResearchEntry,
    ResearchHistoryDay,
    ResearchMonth,
    ResearchSummary,
    ShadowBoard,
    ShadowDay,
    ShadowEntry,
    ShadowSnapshot,
)

log = structlog.get_logger(__name__)

_REASON = "影子榜单记录尚未提供基线与分桶校准数据（见 #676）"
MISSING = {"baseline": _REASON, "rolling_10d": _REASON, "calibration_curve": _REASON,
           "drift_series": _REASON}
_ENTRY = ("rank", "symbol", "name", "board", "market_state", "p_touch", "p_seal_given_touch",
          "p_close_limit", "actual_touched", "actual_closed_limit", "opened_at_limit",
          "one_price_limit")
# 与读取器的 calibration_error 同一窗口：截至快照日最近 60 个全部出结果的预测日
CALIBRATION_SESSIONS = 60
CALIBRATION_WIDTH = 0.1


def _pick(obj, names) -> dict:
    return {n: getattr(obj, n) for n in names}


def calibration(path: Path | None, up_to: date) -> Calibration | None:
    """榜单条目的预测收盘封板概率 × 实际结果分箱（纯派生）；库或结果表不可读时返回 None。

    只统计全部条目都已回填结果的预测日，避免盘中或未回填的日子把实际比例拉低。
    """
    if path is None or not Path(path).is_file():
        return None
    try:
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)) as con:
            con.execute("PRAGMA query_only=ON")
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                           "AND name='limit_up_shadow_outcomes'").fetchone() is None:
                return None
            rows = con.execute(
                "WITH completed AS ("
                " SELECT e.prediction_date FROM limit_up_shadow_entries e "
                " LEFT JOIN limit_up_shadow_outcomes o ON o.prediction_date=e.prediction_date "
                " AND o.symbol=e.symbol WHERE e.prediction_date<=? "
                " GROUP BY e.prediction_date HAVING COUNT(o.symbol)=COUNT(e.symbol)"
                " ORDER BY e.prediction_date DESC LIMIT ?) "
                "SELECT e.prediction_date, e.p_close_limit, o.actual_closed_limit "
                "FROM completed c JOIN limit_up_shadow_entries e "
                "ON e.prediction_date=c.prediction_date JOIN limit_up_shadow_outcomes o "
                "ON o.prediction_date=e.prediction_date AND o.symbol=e.symbol",
                (up_to.isoformat(), CALIBRATION_SESSIONS),
            ).fetchall()
    except (OSError, sqlite3.Error) as exc:
        log.info("webapp.ailu.calibration_unavailable", error_type=type(exc).__name__)
        return None
    if not rows:
        return None
    buckets: dict[int, list[tuple[float, int]]] = {}
    for _, p, actual in rows:
        k = min(int(p / CALIBRATION_WIDTH), int(round(1 / CALIBRATION_WIDTH)) - 1)
        buckets.setdefault(k, []).append((float(p), int(actual)))
    bins = [CalibrationBin(
        lo=round(k * CALIBRATION_WIDTH, 10), hi=round((k + 1) * CALIBRATION_WIDTH, 10),
        count=len(v), mean_predicted=sum(p for p, _ in v) / len(v),
        actual_rate=sum(a for _, a in v) / len(v)) for k, v in sorted(buckets.items())]
    days = sorted({r[0] for r in rows})
    return Calibration(sessions=len(days), samples=len(rows), first_date=date.fromisoformat(days[0]),
                       last_date=date.fromisoformat(days[-1]), bins=bins)


def shadow_board(reader, day: date | None) -> ShadowBoard:
    if reader is None:
        return ShadowBoard(state="unavailable", message="影子榜单数据源未配置", historical=day is not None,
                           snapshot=None, history=[], calibration=None, missing=MISSING)
    v = reader.view(day)
    s = v.snapshot
    snapshot = None if s is None else ShadowSnapshot(
        **_pick(s, ("prediction_date", "target_session", "generated_at", "status", "model_version",
                    "eligible_count", "rolling_precision_at_20", "calibration_error", "drift_score")),
        entries=[ShadowEntry(**_pick(e, _ENTRY)) for e in s.entries])
    history = [ShadowDay(**_pick(h, ("prediction_date", "target_session", "generated_at", "status",
                                     "model_version", "entry_count", "precision_at_20")))
               for h in v.history]
    curve = calibration(getattr(reader, "path", None), s.prediction_date) if s is not None else None
    missing = {k: v for k, v in MISSING.items() if not (k == "calibration_curve" and curve)}
    return ShadowBoard(state=v.state, message=v.message, historical=v.historical,
                       snapshot=snapshot, history=history, calibration=curve, missing=missing)


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def research_board(reader, day: date | None) -> ResearchBoard:
    if reader is None:
        return ResearchBoard(state="unavailable", message="研究回测数据源未配置", summary=None,
                             selected=None, history=[], monthly=[])
    v = reader.view(day)
    s = v.summary
    summary = None if s is None else ResearchSummary(
        generated_at=_parse_time(s.generated_at),
        **_pick(s, ("source_sha", "data_sha", "first_prediction_date", "last_prediction_date", "sessions",
                    "test_sessions", "obs_sessions", "test_precision_at_20", "obs_precision_at_20",
                    "obs_baseline_precision_at_20", "obs_lift_at_20", "obs_month_win_rate",
                    "promoted_to_shadow")))
    d = v.selected
    selected = None if d is None else ResearchDay(
        **_pick(d, ("prediction_date", "target_session", "split", "precision_at_20", "touch_precision_at_20")),
        entries=[ResearchEntry(**_pick(e, _ENTRY)) for e in d.entries])
    return ResearchBoard(
        state=v.state, message=v.message, summary=summary, selected=selected,
        history=[ResearchHistoryDay(**_pick(h, ("prediction_date", "target_session", "split",
                                                 "precision_at_20", "touch_precision_at_20")))
                 for h in v.history],
        monthly=[ResearchMonth(**_pick(m, ("month", "split", "precision_at_20", "predictions", "hits")))
                 for m in v.monthly])
