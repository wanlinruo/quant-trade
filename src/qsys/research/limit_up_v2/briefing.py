"""Overnight decision briefing and weekly error-analysis ledger (strictly read-only & PIT)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from qsys.research.limit_up_v2.arena import (
    _policy_from_metadata,
    simulate_slot_equity_curve,
)
from qsys.research.limit_up_v2.arena_store import ArenaReader


_REGIME_POSITION_SCALE = {
    "freezing": 0.0,
    "weak": 0.5,
    "neutral": 1.0,
    "strong": 1.0,
}

_POST_CLOSE_CHECKLIST = (
    "复核晚间公告：记录是否存在减持、问询函、立案调查、业绩预亏或异常波动停牌事件",
    "复核 T+1 盘前 ST/退市风险与涨跌停板价位，记录是否临时停牌",
    "复核影子仿真缩放假设：记录当日仿真仓位缩放系数与炸板假设差异（仅研究复盘，非账户仓位指令）",
)

_CHECKLIST_BY_POOL: dict[str, tuple[str, ...]] = {
    "continuation": (
        "复核盘后龙虎榜：记录是否存在机构大额净卖出或短线砸盘席位主导",
        "复核晚间公告：记录减持预披露、监管问询函、立案调查与异常波动停牌风险",
        "复核晚间板块舆情：记录核心催化逻辑是否被证伪或澄清",
        "复盘次日 09:15–09:25 竞价特征：记录主线高标强弱与情绪分化表现（仅研究观察）",
    ),
    "first_board": (
        "复核 K 线压力位：记录距离前期密集成交套牢区或跳空缺口的空间特征",
        "复核首板催化逻辑：记录是否属于当日新发酵主线或核心强反包",
        "复核晚间公告：记录减持预披露、业绩预告暴雷、监管问询与立案风险",
        "复盘次日 09:20–09:25 竞价特征：记录竞价高开幅度与量比是否落在研究门控区间（仅研究观察）",
    ),
}


def _slot_key(pool: str, entry_mode: str, exit_policy: str) -> str:
    return f"{pool}:{entry_mode}:{exit_policy}"


def _recent_champion_drawdown_pit(
    reader: ArenaReader,
    model_id: str,
    *,
    as_of: date,
    lookback_days: int = 20,
    con: Any | None = None,
) -> float | None:
    """Compute strictly PIT 20-day drawdown using the shared slot-constrained simulation."""
    sim = simulate_slot_equity_curve(
        reader, model_id, position_weight=0.10, observed_before=as_of, con=con,
    )
    pts = sim["points"][-lookback_days:]
    if not pts:
        return None
    # Re-anchor peak within the 20-day lookback window using cumulative returns.
    peak = 1.0 + float(pts[0]["cum_return"])
    max_dd = 0.0
    for pt in pts:
        eq = 1.0 + float(pt["cum_return"])
        if eq > peak:
            peak = eq
        if peak > 0.0:
            dd = 1.0 - (eq / peak)
            if dd > max_dd:
                max_dd = dd
    return max_dd


def build_overnight_briefing(
    reader: ArenaReader,
    prediction_date: date,
    *,
    con: Any | None = None,
    history_reader: ArenaReader | None = None,
    history_con: Any | None = None,
    entry_mode: str | None = None,
    model_id: str | None = None,
) -> dict[str, Any]:
    """Assemble a point-in-time read-only briefing using champion snapshots or a specific registered model (#835, #839)."""
    models_by_id = {m.model_id: m for m in reader.list_models(con=con)}
    if model_id is not None:
        day_champ_snaps = reader.list_snapshots(
            model_id=model_id, start_date=prediction_date, end_date=prediction_date, con=con,
        )
    else:
        day_champ_snaps = reader.list_snapshots(
            model_role="champion", start_date=prediction_date, end_date=prediction_date, con=con,
        )
    if entry_mode is not None:
        day_champ_snaps = [
            s for s in day_champ_snaps
            if (m := models_by_id.get(str(s["model_id"]))) is not None and m.entry_mode == entry_mode
        ]
    # Prefer currently active (non-retired) champions first when multiple slots coexist (#835 H-4).
    day_champ_snaps = sorted(
        day_champ_snaps,
        key=lambda s: (
            0 if (m := models_by_id.get(str(s["model_id"]))) is not None and m.role == "champion" else 1,
            str(s["model_id"]),
        ),
    )
    pools: list[dict[str, Any]] = []
    overall_action: str | None = None
    regimes_seen: list[str] = []
    sector_slots: dict[str, set[str]] = {}
    sector_symbols: dict[str, list[str]] = {}

    for snap_meta in day_champ_snaps:
        model_id = str(snap_meta["model_id"])
        model_rec = models_by_id.get(model_id)
        snap = reader.get_snapshot(prediction_date, model_id, con=con)
        if snap is None or model_rec is None:
            continue
        slot_key = _slot_key(model_rec.pool, model_rec.entry_mode, model_rec.exit_policy)
        policy = _policy_from_metadata(model_rec.metadata)
        regimes_seen.append(snap.sentiment_regime)
        base_scale = _REGIME_POSITION_SCALE.get(snap.sentiment_regime, 0.5)
        recent_dd = _recent_champion_drawdown_pit(
            history_reader or reader, model_id, as_of=prediction_date,
            con=history_con if history_reader is not None else con,
        )
        dd_scale = 0.5 if (recent_dd is None or recent_dd > 0.10) else 1.0

        effective_action = (
            "NO_TRADE"
            if (snap.sentiment_regime == "freezing" or snap.action == "NO_TRADE")
            else "TRADE"
        )
        position_scale = 0.0 if effective_action == "NO_TRADE" else round(base_scale * dd_scale, 2)
        attr_scope = "primary_expert" if len(snap.expert_weights) > 1 else "single_expert"

        selected_cards = (
            []
            if effective_action == "NO_TRADE"
            else [
                {
                    "rank": p.rank,
                    "symbol": p.symbol,
                    "sw_l1_name": p.sw_l1_name,
                    "pool_tier": p.pool_tier,
                    "p_fill": round(p.p_fill, 4),
                    "expected_net_return": round(p.expected_net_return, 5),
                    "q10_return": round(p.q10_return, 5),
                    "p_close": round(p.p_close, 4),
                    "utility": round(p.utility, 5),
                    "disagreement_std": round(p.disagreement_std, 5),
                    "uncertainty_level": p.uncertainty_level,
                    "attribution_method": p.attribution_method or "unknown",
                    "attribution_scope": attr_scope,
                    "positive_drivers": p.attribution.get("positive", []),
                    "negative_drivers": p.attribution.get("negative", []),
                }
                for p in snap.picks
                if p.selected_for_trade
            ]
        )
        candidate_points = [
            {
                "symbol": p.symbol,
                "p_fill": round(p.p_fill, 4),
                "expected_net_return": round(p.expected_net_return, 5),
                "q10_return": round(p.q10_return, 5),
                "utility": round(p.utility, 5),
                "selected": bool(effective_action == "TRADE" and p.selected_for_trade),
                "gate_passed": bool(p.gate_passed),
                "filter_reason": (
                    "regime_freezing"
                    if effective_action == "NO_TRADE" and not p.filter_reason
                    else p.filter_reason
                ),
            }
            for p in snap.picks[:80]
        ]
        if effective_action == "TRADE" and selected_cards and position_scale > 0:
            overall_action = "TRADE"
            for card in selected_cards:
                sec = str(card.get("sw_l1_name", "")).strip()
                if sec:
                    sector_slots.setdefault(sec, set()).add(slot_key)
                    sector_symbols.setdefault(sec, []).append(str(card["symbol"]))
        elif overall_action is None:
            overall_action = "NO_TRADE"

        pools.append({
            "slot_key": slot_key,
            "model_id": model_rec.model_id,
            "model_role": model_rec.role,
            "pool": model_rec.pool,
            "entry_mode": model_rec.entry_mode,
            "exit_policy": model_rec.exit_policy,
            "target_session": snap.target_session.isoformat(),
            "sentiment_regime": snap.sentiment_regime,
            "action": effective_action,
            "suggested_position_scale": position_scale,
            "recent_20d_drawdown": round(recent_dd, 4) if recent_dd is not None else None,
            "eligible_count": snap.eligible_count,
            "frontier_count": len(candidate_points),
            "drift_psi": snap.drift_psi,
            "gate_thresholds": {
                "min_fill_prob": float(policy.min_fill_prob),
                "min_utility": float(policy.min_utility),
                "max_tail_loss": float(policy.max_tail_loss),
                "max_picks_per_day": int(policy.max_picks_per_day),
            },
            "selected_cards": selected_cards,
            "candidate_points": candidate_points,
            "checklist": list(_CHECKLIST_BY_POOL.get(model_rec.pool, _POST_CLOSE_CHECKLIST)),
        })

    sector_overlaps = [
        {
            "sw_l1_name": sec,
            "slots": sorted(slots),
            "symbols": sorted(set(sector_symbols[sec])),
        }
        for sec, slots in sorted(sector_slots.items())
        if len(slots) >= 2
    ]

    return {
        "prediction_date": prediction_date.isoformat(),
        "overall_action": overall_action,
        "sentiment_regime": regimes_seen[0] if regimes_seen else None,
        "champion_pools": pools,
        "sector_overlaps": sector_overlaps,
        "post_close_checklist": list(_POST_CLOSE_CHECKLIST),
    }


def render_briefing_markdown(briefing: dict[str, Any]) -> str:
    """Render an overnight decision briefing into concise Chinese Markdown."""
    lines = [
        f"# 隔夜影子仿真研究简报（预测日：{briefing['prediction_date']}）",
        "",
        f"- **综合仿真状态**：`{briefing['overall_action']}`（仅研究仿真，不进入实盘决策）",
        f"- **当日市场情绪周期**：`{briefing['sentiment_regime']}`",
        "",
    ]
    pools = briefing.get("champion_pools", [])
    if not pools:
        lines.append("> 当前预测日无当时活跃的 Champion 快照。")
    for pool in pools:
        dd_str = (
            f"{pool['recent_20d_drawdown']:.2%}"
            if pool["recent_20d_drawdown"] is not None
            else "待累计（冷启动 0.50×）"
        )
        lines.extend([
            f"## 专家池：`{pool['pool']}` / `{pool['entry_mode']}` / `{pool['exit_policy']}`",
            f"- 模型：`{pool['model_id']}` | 仿真状态：`{pool['action']}` | 仿真仓位缩放系数：`{pool['suggested_position_scale']:.2f}×`（非账户绝对仓位） | 近 20 日回撤：`{dd_str}`",
            "",
        ])
        cards = pool.get("selected_cards", [])
        if not cards:
            lines.append("- **影子仿真未入选（NO_TRADE）**：当前无满足可成交/期望收益/左尾风险与情绪门控的候选标的（仅研究仿真，非实盘空仓指令）。\n")
            continue
        lines.append("| 排名 | 标的 | 分层 | 可成交概率 | 预期净收益 | Q10 左尾 | 封板概率 | 不确定性 | 核心正向支撑 | 核心风险警示 |")
        lines.append("|---:|---|---|---:|---:|---:|---:|---|---|---|")
        for c in cards:
            pos = ", ".join(f"{d['feature']}({d['contribution']:+.4f})" for d in c["positive_drivers"]) or "-"
            neg = ", ".join(f"{d['feature']}({d['contribution']:+.4f})" for d in c["negative_drivers"]) or "-"
            lines.append(
                f"| {c['rank']} | {c['symbol']} | {c['pool_tier']} | "
                f"{c['p_fill']:.1%} | {c['expected_net_return']:+.2%} | {c['q10_return']:+.2%} | "
                f"{c['p_close']:.1%} | {c['uncertainty_level']} | {pos} | {neg} |"
            )
        lines.append("")

    lines.append("## 盘后人工硬核查清单")
    for item in briefing.get("post_close_checklist", []):
        lines.append(f"- [ ] {item}")
    lines.append("")
    return "\n".join(lines)


def build_weekly_error_ledger(
    reader: ArenaReader,
    end_date: date,
    *,
    lookback_days: int = 20,
    model_id: str | None = None,
    slot_key: str | None = None,
    con: Any | None = None,
) -> dict[str, Any]:
    """Summarise worst losses, missed Top-K winners, and TRADE vs NO_TRADE conditional returns."""
    start_date = date.fromordinal(max(1, end_date.toordinal() - lookback_days * 2))
    rows = reader.fetch_joined_records(
        model_id=model_id,
        start_date=start_date,
        end_date=end_date,
        include_attribution=False,
        con=con,
    )
    rows = [r for r in rows if int(r["rank"]) <= 20 or bool(r["selected_for_trade"])]
    if slot_key is not None:
        models_by_id = {m.model_id: m for m in reader.list_models(con=con)}
        allowed_ids = {
            mid
            for mid, m in models_by_id.items()
            if _slot_key(m.pool, m.entry_mode, m.exit_policy) == slot_key
        }
        rows = [r for r in rows if r["model_id"] in allowed_ids]
    if model_id is None:
        rows = [r for r in rows if r["model_role"] == "champion"]

    by_snap: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in rows:
        by_snap.setdefault((r["prediction_date"], r["model_id"]), []).append(r)

    fully_settled_rows: list[dict[str, Any]] = []
    for snap_rows in by_snap.values():
        if snap_rows and all(r["outcome_filled"] is not None for r in snap_rows):
            fully_settled_rows.extend(snap_rows)

    unique_days = sorted({r["prediction_date"] for r in fully_settled_rows})[-lookback_days:]
    day_set = set(unique_days)
    window_rows = [r for r in fully_settled_rows if r["prediction_date"] in day_set]

    selected_losses = [
        r for r in window_rows
        if r["selected_for_trade"]
        and r["outcome_filled"]
        and r["outcome_net_return"] is not None
        and float(r["outcome_net_return"]) < 0.0
    ]
    worst_losses = sorted(selected_losses, key=lambda r: float(r["outcome_net_return"]))[:5]

    unselected_winners = [
        r for r in window_rows
        if (not r["selected_for_trade"])
        and r["outcome_filled"]
        and r["outcome_net_return"] is not None
        and float(r["outcome_net_return"]) > 0.0
    ]
    missed_winners = sorted(
        unselected_winners, key=lambda r: float(r["outcome_net_return"]), reverse=True,
    )[:5]

    trade_filled_rows = [
        r for r in window_rows
        if r["action"] == "TRADE"
        and r["selected_for_trade"]
        and r["outcome_filled"]
        and r["outcome_net_return"] is not None
    ]
    trade_rets = [float(r["outcome_net_return"]) for r in trade_filled_rows]
    avg_trade = (sum(trade_rets) / len(trade_rets)) if trade_rets else None

    no_trade_rows = [
        r for r in window_rows
        if r["action"] == "NO_TRADE"
        and int(r["rank"]) <= 3
        and r["outcome_filled"]
        and r["outcome_net_return"] is not None
    ]
    no_trade_days = sorted({r["prediction_date"] for r in window_rows if r["action"] == "NO_TRADE"})
    hypothetical_rets = [float(r["outcome_net_return"]) for r in no_trade_rows]
    avg_hypothetical = (
        sum(hypothetical_rets) / len(hypothetical_rets) if hypothetical_rets else None
    )

    def _compact(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "prediction_date": item["prediction_date"],
            "model_id": item["model_id"],
            "symbol": item["symbol"],
            "sw_l1_name": str(item.get("sw_l1_name") or ""),
            "rank": item["rank"],
            "pool_tier": item["pool_tier"],
            "sentiment_regime": item["sentiment_regime"],
            "p_fill": round(float(item["p_fill"]), 4),
            "expected_net_return": round(float(item["expected_net_return"]), 5),
            "utility": round(float(item["utility"]), 5),
            "filter_reason": str(item.get("filter_reason") or ""),
            "outcome_net_return": round(float(item["outcome_net_return"]), 5),
            "outcome_exit_reason": item["outcome_exit_reason"],
            "attribution": item["attribution"],
        }

    return {
        "scope": model_id or slot_key or "historical_champions_only",
        "window_start": unique_days[0] if unique_days else None,
        "window_end": unique_days[-1] if unique_days else None,
        "sessions_covered": len(unique_days),
        "worst_selected_losses_top5": [_compact(r) for r in worst_losses],
        "missed_topk_winners_top5": [_compact(r) for r in missed_winners],
        "no_trade_audit": {
            "trade_day_filled_count": len(trade_rets),
            "trade_day_mean_return": round(avg_trade, 5) if avg_trade is not None else None,
            "no_trade_sessions": len(no_trade_days),
            "hypothetical_top3_filled_count": len(hypothetical_rets),
            "hypothetical_top3_mean_return": (
                round(avg_hypothetical, 5) if avg_hypothetical is not None else None
            ),
            "hypothetical_mean_negative": (
                (avg_hypothetical < 0.0) if avg_hypothetical is not None else None
            ),
        },
    }
