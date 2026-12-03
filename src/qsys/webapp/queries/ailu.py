"""AI 涨停查询（设计文档 §8.12）：把影子榜单与研究回测读取器的结果映射为对外契约。

状态与消息取读取器的判断，不另行推断；模型与数据的内部指纹不进入契约。
"""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from typing import Any

import structlog
from pydantic import ValidationError

from qsys.webapp.contracts.ailu import (
    ArenaBoard,
    ArenaCandidatePoint,
    ArenaDriver,
    ArenaEquityPoint,
    ArenaErrorItem,
    ArenaErrorLedger,
    ArenaGateThresholds,
    ArenaHistoryDay,
    ArenaModelStanding,
    ArenaMonitorPoint,
    ArenaNoTradeAudit,
    ArenaPickCard,
    ArenaPoolBriefing,
    ArenaSectorOverlap,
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


def _lookup_name_pit(name_lookup: Any | None, symbol: str, day: date) -> tuple[str, bool]:
    """Resolve security name for ``day``; return (name, is_fallback), never raising."""
    if name_lookup is None:
        return "", False
    try:
        ensure = getattr(name_lookup, "_ensure_loaded", None)
        intervals = getattr(name_lookup, "_intervals", None)
        if callable(ensure):
            ensure()
            intervals = getattr(name_lookup, "_intervals", None)
        if isinstance(intervals, dict):
            matches = [
                n for start, end, n in intervals.get(symbol, ())
                if start <= day and (end is None or day <= end)
            ]
            if len(matches) == 1:
                return str(matches[0]), False
            if len(matches) > 1:
                return str(matches[0]), True
            cur = getattr(name_lookup, "_current", {})
            fb = str(cur.get(symbol, "")) if isinstance(cur, dict) else ""
            return fb, bool(fb)
        return str(name_lookup(symbol, day) or ""), False
    except Exception:
        return "", False


def _empty_arena_board(state: str, message: str, *, historical: bool) -> ArenaBoard:
    return ArenaBoard(
        state=state,  # type: ignore[arg-type]
        message=message,
        historical=historical,
        prediction_date=None,
        overall_action=None,
        sentiment_regime=None,
        champion_pools=[],
        standings=[],
        equity_series=[],
        monitor_series=[],
        sector_overlaps=[],
        history=[],
    )


def _finite(val: Any, default: float = 0.0) -> float:
    f = float(val)
    if not math.isfinite(f):
        raise ValueError("non-finite float in arena ledger")
    return f


def _finite_opt(val: Any) -> float | None:
    if val is None:
        return None
    return _finite(val)


def arena_board(reader, day: date | None, *, name_lookup=None) -> ArenaBoard:
    """Strictly read-only Arena briefing + standings projection in a single SQLite read tx."""
    if reader is None:
        return _empty_arena_board("unavailable", "影子赛马场未配置（--limit-up-arena-state 未启用）", historical=day is not None)

    try:
        path = getattr(reader, "path", None)
        if path is None or not Path(path).exists():
            return _empty_arena_board("unavailable", "影子赛马场状态库尚未初始化", historical=day is not None)

        from qsys.research.limit_up_v2.arena import simulate_slot_equity_curve
        from qsys.research.limit_up_v2.arena_store import (
            MIN_PROMOTION_FILLS,
            MIN_PROMOTION_SESSIONS,
            ArenaReader,
            arena_replay_path,
        )
        from qsys.research.limit_up_v2.briefing import (
            _REGIME_POSITION_SCALE,
            _slot_key,
            build_overnight_briefing,
        )

        with reader.read_session() as con:
            models = reader.list_models(con=con)
            champ_snaps = reader.list_snapshots(model_role="champion", con=con)
            if not champ_snaps:
                return _empty_arena_board("empty", "影子赛马场尚无历史 Champion 预测快照", historical=day is not None)

            models_by_id = {m.model_id: m for m in models}
            by_day: dict[str, list[dict[str, Any]]] = {}
            for s in champ_snaps:
                by_day.setdefault(str(s["prediction_date"]), []).append(s)

            all_days_desc = sorted(by_day.keys(), reverse=True)
            latest_day = date.fromisoformat(all_days_desc[0])
            selected_day = day if day is not None else latest_day
            if selected_day.isoformat() not in by_day:
                return _empty_arena_board(
                    "empty", f"预测日 {selected_day.isoformat()} 暂无 Champion 快照", historical=day is not None,
                )

            selected_counts = reader.count_selected_by_day(model_role="champion", con=con)
            history_rows: list[ArenaHistoryDay] = []
            for d_str in all_days_desc[:60]:
                day_snaps = by_day[d_str]
                any_trade = any(
                    str(x["action"]) == "TRADE" and str(x["sentiment_regime"]) != "freezing"
                    for x in day_snaps
                )
                history_rows.append(ArenaHistoryDay(
                    prediction_date=date.fromisoformat(d_str),
                    target_session=date.fromisoformat(str(day_snaps[0]["target_session"])),
                    sentiment_regime=str(day_snaps[0]["sentiment_regime"]),
                    action="TRADE" if any_trade else "NO_TRADE",
                    selected_count=selected_counts.get(d_str, 0),
                ))

            replayed_at = None
            replay_path = arena_replay_path(Path(path), selected_day)
            if replay_path.exists():
                replay = ArenaReader(replay_path)
                with replay.read_session() as replay_con:
                    replay_rows = replay.list_snapshots(
                        start_date=selected_day, end_date=selected_day, con=replay_con,
                    )
                    if replay_rows:
                        original_rows = reader.list_snapshots(
                            start_date=selected_day, end_date=selected_day, con=con,
                        )
                        if {(r["model_id"], r["target_session"], r["model_role"]) for r in replay_rows} != {
                            (r["model_id"], r["target_session"], r["model_role"]) for r in original_rows
                        }:
                            raise ValueError("replay does not match the original Arena cohort")
                        replayed_at = _parse_time(replay_rows[0]["generated_at"])
                        raw_brief = build_overnight_briefing(
                            replay, selected_day, con=replay_con, history_reader=reader, history_con=con,
                        )
            if replayed_at is None:
                raw_brief = build_overnight_briefing(reader, selected_day, con=con)
            champion_pools: list[ArenaPoolBriefing] = []
            for pool_dict in raw_brief["champion_pools"]:
                cards: list[ArenaPickCard] = []
                for c in pool_dict["selected_cards"]:
                    nm, is_fb = _lookup_name_pit(name_lookup, str(c["symbol"]), selected_day)
                    cards.append(ArenaPickCard(
                        rank=int(c["rank"]),
                        symbol=str(c["symbol"]),
                        name=nm,
                        name_is_fallback=is_fb,
                        sw_l1_name=str(c.get("sw_l1_name") or ""),
                        pool_tier=str(c["pool_tier"]),
                        p_fill=_finite(c["p_fill"]),
                        expected_net_return=_finite(c["expected_net_return"]),
                        q10_return=_finite(c["q10_return"]),
                        p_close=_finite(c["p_close"]),
                        utility=_finite(c["utility"]),
                        disagreement_std=_finite(c["disagreement_std"]),
                        uncertainty_level=c["uncertainty_level"],
                        attribution_method=str(c.get("attribution_method") or "unknown"),
                        attribution_scope=str(c.get("attribution_scope") or "single_expert"),
                        positive_drivers=[
                            ArenaDriver(feature=str(d["feature"]), contribution=_finite(d["contribution"]))
                            for d in c.get("positive_drivers", [])
                        ],
                        negative_drivers=[
                            ArenaDriver(feature=str(d["feature"]), contribution=_finite(d["contribution"]))
                            for d in c.get("negative_drivers", [])
                        ],
                    ))
                pts: list[ArenaCandidatePoint] = []
                for pt in pool_dict.get("candidate_points", []):
                    nm, _ = _lookup_name_pit(name_lookup, str(pt["symbol"]), selected_day)
                    pts.append(ArenaCandidatePoint(
                        symbol=str(pt["symbol"]),
                        name=nm,
                        p_fill=_finite(pt["p_fill"]),
                        expected_net_return=_finite(pt["expected_net_return"]),
                        q10_return=_finite(pt["q10_return"]),
                        utility=_finite(pt["utility"]),
                        selected=bool(pt["selected"]),
                        gate_passed=bool(pt["gate_passed"]),
                        filter_reason=str(pt.get("filter_reason") or ""),
                    ))
                gt = pool_dict["gate_thresholds"]
                champion_pools.append(ArenaPoolBriefing(
                    slot_key=str(pool_dict["slot_key"]),
                    model_id=str(pool_dict["model_id"]),
                    pool=pool_dict["pool"],
                    entry_mode=pool_dict["entry_mode"],
                    exit_policy=pool_dict["exit_policy"],
                    target_session=date.fromisoformat(str(pool_dict["target_session"])),
                    sentiment_regime=str(pool_dict["sentiment_regime"]),
                    action=pool_dict["action"],
                    suggested_position_scale=float(pool_dict["suggested_position_scale"]),
                    recent_20d_drawdown=pool_dict["recent_20d_drawdown"],
                    eligible_count=int(pool_dict["eligible_count"]),
                    frontier_count=int(pool_dict.get("frontier_count", len(pts))),
                    drift_psi=_finite_opt(pool_dict["drift_psi"]),
                    gate_thresholds=ArenaGateThresholds(
                        min_fill_prob=float(gt["min_fill_prob"]),
                        min_utility=float(gt["min_utility"]),
                        max_tail_loss=float(gt["max_tail_loss"]),
                        max_picks_per_day=int(gt["max_picks_per_day"]),
                    ),
                    selected_cards=cards,
                    candidate_points=pts,
                    checklist=[str(x) for x in pool_dict.get("checklist", [])],
                ))

            # Standings + shared slot-constrained equity curves + independent monitor series.
            proposals = reader.list_proposals(con=con)
            latest_prop_by_chall: dict[str, str] = {}
            for prop in proposals:
                if prop.challenger_id not in latest_prop_by_chall:
                    latest_prop_by_chall[prop.challenger_id] = prop.status

            standings: list[ArenaModelStanding] = []
            equity_series: list[ArenaEquityPoint] = []
            for m in models:
                if m.role not in ("champion", "challenger"):
                    continue
                skey = _slot_key(m.pool, m.entry_mode, m.exit_policy)
                sim = simulate_slot_equity_curve(reader, m.model_id, con=con)
                m_snaps = reader.list_snapshots(model_id=m.model_id, limit=1, descending=True, con=con)
                latest_psi = (
                    float(m_snaps[0]["drift_psi"])
                    if m_snaps and m_snaps[0]["drift_psi"] is not None
                    else None
                )
                standings.append(ArenaModelStanding(
                    slot_key=skey,
                    model_id=m.model_id,
                    role=m.role,
                    pool=m.pool,
                    entry_mode=m.entry_mode,
                    exit_policy=m.exit_policy,
                    settled_sessions=int(sim["settled_sessions"]),
                    min_sessions_required=MIN_PROMOTION_SESSIONS,
                    settled_fills=int(sim["settled_fills"]),
                    min_fills_required=MIN_PROMOTION_FILLS,
                    cum_return=sim["cum_return"],
                    max_drawdown=sim["max_drawdown"],
                    sharpe=sim["sharpe"],
                    brier_fill=sim["brier_fill"],
                    brier_close=sim["brier_close"],
                    latest_drift_psi=latest_psi,
                    proposal_status=latest_prop_by_chall.get(m.model_id),
                ))
                for ep in sim["points"]:
                    equity_series.append(ArenaEquityPoint(
                        prediction_date=ep["prediction_date"],
                        target_session=ep["target_session"],
                        slot_key=skey,
                        model_id=m.model_id,
                        cum_return=float(ep["cum_return"]),
                        drawdown=float(ep["drawdown"]),
                        action=ep["action"],
                    ))

            # Independent monitor series (latest 60 champion snapshots per slot, including unsettled).
            monitor_series: list[ArenaMonitorPoint] = []
            for snap in champ_snaps[-120:]:
                mrec = models_by_id.get(str(snap["model_id"]))
                if mrec is None:
                    continue
                skey = _slot_key(mrec.pool, mrec.entry_mode, mrec.exit_policy)
                reg = str(snap["sentiment_regime"])
                eff_act = "NO_TRADE" if (reg == "freezing" or str(snap["action"]) == "NO_TRADE") else "TRADE"
                pos_scale = 0.0 if eff_act == "NO_TRADE" else float(_REGIME_POSITION_SCALE.get(reg, 0.5))
                monitor_series.append(ArenaMonitorPoint(
                    prediction_date=date.fromisoformat(str(snap["prediction_date"])),
                    slot_key=skey,
                    sentiment_regime=reg,
                    action=eff_act,  # type: ignore[arg-type]
                    suggested_position_scale=pos_scale,
                    drift_psi=float(snap["drift_psi"]) if snap["drift_psi"] is not None else None,
                ))

            sector_overlaps = [
                ArenaSectorOverlap(
                    sw_l1_name=str(ov["sw_l1_name"]),
                    slots=[str(x) for x in ov["slots"]],
                    symbols=[str(x) for x in ov["symbols"]],
                )
                for ov in raw_brief.get("sector_overlaps", [])
            ]

            return ArenaBoard(
                state="ready",
                message=f"已加载 {selected_day.isoformat()} 隔夜简报与赛马场只读视图",
                historical=selected_day != latest_day,
                prediction_date=selected_day,
                replayed_at=replayed_at,
                overall_action=raw_brief["overall_action"],
                sentiment_regime=raw_brief["sentiment_regime"],
                champion_pools=champion_pools,
                standings=standings,
                equity_series=equity_series,
                monitor_series=monitor_series,
                sector_overlaps=sector_overlaps,
                history=history_rows,
            )
    except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, ValidationError, KeyError, TypeError, OverflowError) as exc:
        log.warning("webapp.ailu.arena_board_failed", error_type=type(exc).__name__)
        return _empty_arena_board("failed", f"影子赛马场只读读取失败：{type(exc).__name__}", historical=day is not None)


def _empty_error_ledger(state: str, message: str) -> ArenaErrorLedger:
    return ArenaErrorLedger(
        state=state,  # type: ignore[arg-type]
        message=message,
        scope="",
        window_start=None,
        window_end=None,
        sessions_covered=0,
        worst_selected_losses_top5=[],
        missed_topk_winners_top5=[],
        no_trade_audit=None,
    )


def arena_error_ledger(
    reader,
    day: date | None,
    *,
    lookback: int = 20,
    slot_key: str | None = None,
    model_id: str | None = None,
    name_lookup=None,
) -> ArenaErrorLedger:
    """Strictly read-only weekly error ledger projection."""
    if reader is None:
        return _empty_error_ledger("unavailable", "影子赛马场未配置")

    try:
        path = getattr(reader, "path", None)
        if path is None or not Path(path).exists():
            return _empty_error_ledger("unavailable", "影子赛马场状态库尚未初始化")

        from qsys.research.limit_up_v2.briefing import build_weekly_error_ledger

        with reader.read_session() as con:
            end_day = day
            if end_day is None:
                latest = reader.list_snapshots(model_role="champion", limit=1, descending=True, con=con)
                if not latest:
                    return _empty_error_ledger("empty", "尚无历史快照")
                end_day = date.fromisoformat(str(latest[0]["prediction_date"]))
            raw = build_weekly_error_ledger(
                reader,
                end_day,
                lookback_days=max(1, min(int(lookback), 120)),
                model_id=model_id,
                slot_key=slot_key,
                con=con,
            )

        def _to_item(x: dict[str, Any]) -> ArenaErrorItem:
            pday = date.fromisoformat(str(x["prediction_date"]))
            nm, _ = _lookup_name_pit(name_lookup, str(x["symbol"]), pday)
            return ArenaErrorItem(
                prediction_date=pday,
                model_id=str(x["model_id"]),
                symbol=str(x["symbol"]),
                name=nm,
                sw_l1_name=str(x.get("sw_l1_name") or ""),
                rank=int(x["rank"]),
                pool_tier=str(x["pool_tier"]),
                sentiment_regime=str(x["sentiment_regime"]),
                p_fill=float(x["p_fill"]),
                expected_net_return=float(x["expected_net_return"]),
                utility=float(x["utility"]),
                filter_reason=str(x.get("filter_reason") or ""),
                outcome_net_return=float(x["outcome_net_return"]),
                outcome_exit_reason=str(x["outcome_exit_reason"]),
            )

        aud = raw["no_trade_audit"]
        return ArenaErrorLedger(
            state="ready" if raw["sessions_covered"] > 0 else "empty",
            message="已加载误差复盘账本" if raw["sessions_covered"] > 0 else "窗口内尚无完整结算交易日",
            scope=str(raw["scope"]),
            window_start=date.fromisoformat(raw["window_start"]) if raw["window_start"] else None,
            window_end=date.fromisoformat(raw["window_end"]) if raw["window_end"] else None,
            sessions_covered=int(raw["sessions_covered"]),
            worst_selected_losses_top5=[_to_item(r) for r in raw["worst_selected_losses_top5"]],
            missed_topk_winners_top5=[_to_item(r) for r in raw["missed_topk_winners_top5"]],
            no_trade_audit=ArenaNoTradeAudit(
                trade_day_filled_count=int(aud["trade_day_filled_count"]),
                trade_day_mean_return=aud["trade_day_mean_return"],
                no_trade_sessions=int(aud["no_trade_sessions"]),
                hypothetical_top3_filled_count=int(aud["hypothetical_top3_filled_count"]),
                hypothetical_top3_mean_return=aud["hypothetical_top3_mean_return"],
                hypothetical_mean_negative=aud["hypothetical_mean_negative"],
            ),
        )
    except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, ValidationError, KeyError, TypeError, OverflowError) as exc:
        log.warning("webapp.ailu.arena_error_ledger_failed", error_type=type(exc).__name__)
        return _empty_error_ledger("failed", f"误差复盘账本读取失败：{type(exc).__name__}")
