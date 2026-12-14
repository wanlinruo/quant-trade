"""AI 预测涨停查询（limit_up_v2 隔夜简报与赛马场，只读；不是交易信号）。"""

from __future__ import annotations

import json
import math
import re
import sqlite3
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
)

log = structlog.get_logger(__name__)


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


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


_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


def _normalize_model_id(value: str | None) -> tuple[str | None, str | None]:
    """Return (clean_model_id, format_error). None/empty -> (None, None); padded whitespace fails closed."""
    if value is None or value == "":
        return None, None
    if value != value.strip() or not _MODEL_ID_RE.fullmatch(value):
        return None, "模型标识格式非法"
    return value, None


def _empty_arena_board(
    state: str,
    message: str,
    *,
    historical: bool,
    selected_model_id: str | None = None,
    selected_model_role: str | None = None,
    selected_model_slot_key: str | None = None,
    selected_model_missing_reason: str | None = None,
) -> ArenaBoard:
    return ArenaBoard(
        state=state,  # type: ignore[arg-type]
        message=message,
        historical=historical,
        prediction_date=None,
        selected_model_id=selected_model_id,
        selected_model_role=selected_model_role,  # type: ignore[arg-type]
        selected_model_slot_key=selected_model_slot_key,
        selected_model_missing_reason=selected_model_missing_reason,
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


def arena_board(
    reader,
    day: date | None,
    *,
    model_id: str | None = None,
    name_lookup=None,
) -> ArenaBoard:
    """Strictly read-only Arena briefing + standings projection in a single SQLite read tx."""
    req_model_id, model_err = _normalize_model_id(model_id)
    if model_err is not None:
        return _empty_arena_board(
            "empty", model_err, historical=day is not None,
            selected_model_missing_reason=model_err,
        )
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
            models_by_id = {m.model_id: m for m in models}
            selected_model = None
            selected_slot_key: str | None = None
            if req_model_id is not None:
                selected_model = models_by_id.get(req_model_id)
                if selected_model is None:
                    msg = f"未找到已登记模型：{req_model_id}"
                    return _empty_arena_board(
                        "empty", msg, historical=day is not None,
                        selected_model_id=req_model_id,
                        selected_model_missing_reason=msg,
                    )
                selected_slot_key = _slot_key(
                    selected_model.pool, selected_model.entry_mode, selected_model.exit_policy,
                )

            champ_snaps = reader.list_snapshots(model_role="champion", con=con)
            if selected_model is None and not champ_snaps:
                # #835 H-4: Graceful fallback if all legacy champions were retired before new slot
                # publishes its first champion snapshot.
                active_challengers = [m for m in models if m.role == "challenger"]
                if not active_challengers:
                    return _empty_arena_board("empty", "影子赛马场尚无历史 Champion 预测快照", historical=day is not None)
                return _empty_arena_board(
                    "empty",
                    f"当前无活跃 Champion 快照（活跃 Challenger：{len(active_challengers)} 个）",
                    historical=day is not None,
                )

            target_snaps = (
                reader.list_snapshots(model_id=selected_model.model_id, con=con)
                if selected_model is not None
                else champ_snaps
            )
            by_day: dict[str, list[dict[str, Any]]] = {}
            for s in target_snaps:
                by_day.setdefault(str(s["prediction_date"]), []).append(s)

            all_days_desc = sorted(by_day.keys(), reverse=True)
            selected_model_missing_reason: str | None = None
            has_day_snapshot = True
            latest_day: date | None
            selected_day: date | None

            if selected_model is None:
                latest_day = date.fromisoformat(all_days_desc[0])
                selected_day = day if day is not None else latest_day
                if selected_day.isoformat() not in by_day:
                    return _empty_arena_board(
                        "empty", f"预测日 {selected_day.isoformat()} 暂无 Champion 快照", historical=day is not None,
                    )
            elif all_days_desc:
                latest_day = date.fromisoformat(all_days_desc[0])
                selected_day = day if day is not None else latest_day
                if selected_day.isoformat() not in by_day:
                    has_day_snapshot = False
                    selected_model_missing_reason = (
                        f"模型 {selected_model.model_id} 在预测日 {selected_day.isoformat()} 暂无快照"
                    )
            else:
                champ_days = sorted({str(s["prediction_date"]) for s in champ_snaps}, reverse=True)
                latest_day = date.fromisoformat(champ_days[0]) if champ_days else None
                selected_day = day if day is not None else latest_day
                has_day_snapshot = False
                selected_model_missing_reason = (
                    f"模型 {selected_model.model_id} 尚未产生首份预测快照"
                )

            if selected_model is not None and all_days_desc:
                history_by_day = by_day
                history_days_desc = all_days_desc
                selected_counts = reader.count_selected_by_day(model_id=selected_model.model_id, con=con)
            else:
                history_by_day = {}
                for s in champ_snaps:
                    history_by_day.setdefault(str(s["prediction_date"]), []).append(s)
                history_days_desc = sorted(history_by_day.keys(), reverse=True)
                selected_counts = reader.count_selected_by_day(model_role="champion", con=con)

            history_rows: list[ArenaHistoryDay] = []
            for d_str in history_days_desc[:60]:
                # #835 H-4: Prefer active non-retired champion snapshots first so multi-slot
                # coexistence never picks a retired slot arbitrarily for day metadata.
                day_snaps = sorted(
                    history_by_day[d_str],
                    key=lambda x: (
                        0 if (m := models_by_id.get(str(x["model_id"]))) is not None and m.role == "champion" else 1,
                        str(x["model_id"]),
                    ),
                )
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
            target_model_id = selected_model.model_id if selected_model is not None else None
            if has_day_snapshot and selected_day is not None:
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
                                replay, selected_day, con=replay_con,
                                history_reader=reader, history_con=con,
                                model_id=target_model_id,
                            )
                if replayed_at is None:
                    raw_brief = build_overnight_briefing(
                        reader, selected_day, con=con, model_id=target_model_id,
                    )
            else:
                raw_brief = {
                    "overall_action": None,
                    "sentiment_regime": None,
                    "champion_pools": [],
                    "sector_overlaps": [],
                }
            # Standings + shared slot-constrained equity curves + independent monitor series.
            # 先计算活跃模型已结算序列与同槽位共同可比区间（截至当前累计，非历史当日 PIT）。
            proposals = reader.list_proposals(con=con)
            latest_prop_by_chall: dict[str, str] = {}
            for prop in proposals:
                if prop.challenger_id not in latest_prop_by_chall:
                    latest_prop_by_chall[prop.challenger_id] = prop.status

            active_models = [m for m in models if m.role in ("champion", "challenger")]
            sim_by_model: dict[str, dict[str, Any]] = {}
            dates_by_model: dict[str, list[date]] = {}
            slot_date_sets: dict[str, list[set[date]]] = {}
            champ_dates_by_slot: dict[str, set[date]] = {}
            for m in active_models:
                skey = _slot_key(m.pool, m.entry_mode, m.exit_policy)
                sim = simulate_slot_equity_curve(reader, m.model_id, con=con)
                sim_by_model[m.model_id] = sim
                pts_dates = sorted({ep["prediction_date"] for ep in sim["points"]})
                dates_by_model[m.model_id] = pts_dates
                dset = set(pts_dates)
                slot_date_sets.setdefault(skey, []).append(dset)
                if m.role == "champion" and skey not in champ_dates_by_slot:
                    champ_dates_by_slot[skey] = dset

            slot_comparable: dict[str, tuple[date | None, date | None, int, int]] = {}
            for skey, sets_list in slot_date_sets.items():
                common = sorted(set.intersection(*sets_list)) if sets_list else []
                slot_comparable[skey] = (
                    common[0] if common else None,
                    common[-1] if common else None,
                    len(common),
                    len(sets_list),
                )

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
                skey = str(pool_dict["slot_key"])
                comp_start, comp_end, comp_cnt, active_cnt = slot_comparable.get(skey, (None, None, 0, 0))
                champion_pools.append(ArenaPoolBriefing(
                    slot_key=skey,
                    model_id=str(pool_dict["model_id"]),
                    model_role=pool_dict.get("model_role", "champion"),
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
                    comparable_window_start=comp_start,
                    comparable_window_end=comp_end,
                    comparable_sessions=comp_cnt,
                    active_model_count=active_cnt,
                ))

            standings: list[ArenaModelStanding] = []
            equity_series: list[ArenaEquityPoint] = []
            for m in active_models:
                skey = _slot_key(m.pool, m.entry_mode, m.exit_policy)
                sim = sim_by_model[m.model_id]
                pts_dates = dates_by_model[m.model_id]
                m_snaps = reader.list_snapshots(model_id=m.model_id, limit=1, descending=True, con=con)
                latest_psi = (
                    float(m_snaps[0]["drift_psi"])
                    if m_snaps and m_snaps[0]["drift_psi"] is not None
                    else None
                )
                champ_dates = champ_dates_by_slot.get(skey)
                comp_vs_champ = (
                    len(set(pts_dates) & champ_dates)
                    if m.role == "challenger" and champ_dates is not None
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
                    settled_start=pts_dates[0] if pts_dates else None,
                    settled_end=pts_dates[-1] if pts_dates else None,
                    comparable_sessions_vs_champion=comp_vs_champ,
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

            if selected_model is not None and selected_model.role == "retired":
                ret_skey = _slot_key(
                    selected_model.pool, selected_model.entry_mode, selected_model.exit_policy,
                )
                ret_sim = simulate_slot_equity_curve(reader, selected_model.model_id, con=con)
                for ep in ret_sim["points"]:
                    equity_series.append(ArenaEquityPoint(
                        prediction_date=ep["prediction_date"],
                        target_session=ep["target_session"],
                        slot_key=ret_skey,
                        model_id=selected_model.model_id,
                        cum_return=float(ep["cum_return"]),
                        drawdown=float(ep["drawdown"]),
                        action=ep["action"],
                    ))

            # Independent monitor series (latest 120 snapshots for selected model or champions, including unsettled).
            monitor_source = target_snaps[-120:] if selected_model is not None else champ_snaps[-120:]
            monitor_series: list[ArenaMonitorPoint] = []
            for snap in monitor_source:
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
                    model_id=mrec.model_id,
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

            msg = (
                selected_model_missing_reason
                if selected_model_missing_reason is not None
                else (
                    f"已加载 {selected_day.isoformat()} 模型 {selected_model.model_id} 简报与赛马场只读视图"
                    if selected_model is not None and selected_day is not None
                    else f"已加载 {selected_day.isoformat()} 隔夜简报与赛马场只读视图"
                )
            )
            return ArenaBoard(
                state="ready",
                message=msg,
                historical=(selected_day != latest_day) if (selected_day is not None and latest_day is not None) else (day is not None),
                prediction_date=selected_day,
                replayed_at=replayed_at,
                selected_model_id=selected_model.model_id if selected_model is not None else None,
                selected_model_role=selected_model.role if selected_model is not None else None,
                selected_model_slot_key=selected_slot_key,
                selected_model_missing_reason=selected_model_missing_reason,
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
    req_model_id, model_err = _normalize_model_id(model_id)
    if model_err is not None:
        return _empty_error_ledger("empty", model_err)
    if reader is None:
        return _empty_error_ledger("unavailable", "影子赛马场未配置")

    try:
        path = getattr(reader, "path", None)
        if path is None or not Path(path).exists():
            return _empty_error_ledger("unavailable", "影子赛马场状态库尚未初始化")

        from qsys.research.limit_up_v2.briefing import build_weekly_error_ledger

        with reader.read_session() as con:
            if req_model_id is not None:
                registered = {m.model_id for m in reader.list_models(con=con)}
                if req_model_id not in registered:
                    return _empty_error_ledger("empty", f"未找到已登记模型：{req_model_id}")
            end_day = day
            if end_day is None:
                latest = (
                    reader.list_snapshots(model_id=req_model_id, limit=1, descending=True, con=con)
                    if req_model_id is not None
                    else reader.list_snapshots(model_role="champion", limit=1, descending=True, con=con)
                )
                if not latest:
                    return _empty_error_ledger("empty", "尚无历史快照")
                end_day = date.fromisoformat(str(latest[0]["prediction_date"]))
            raw = build_weekly_error_ledger(
                reader,
                end_day,
                lookback_days=max(1, min(int(lookback), 120)),
                model_id=req_model_id,
                slot_key=slot_key if req_model_id is None else None,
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
