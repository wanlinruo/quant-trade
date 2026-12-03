"""Overnight decision briefing and weekly error-analysis ledger (strictly read-only & PIT)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from qsys.research.limit_up_v2.arena import _settled_daily_metrics
from qsys.research.limit_up_v2.arena_store import ArenaReader
from qsys.research.limit_up_v2.evaluate import _max_drawdown


_REGIME_POSITION_SCALE = {
    "freezing": 0.0,
    "weak": 0.5,
    "neutral": 1.0,
    "strong": 1.0,
}

_POST_CLOSE_CHECKLIST = (
    "核查晚间公告：是否存在减持、问询函、立案调查、业绩预亏或异常波动停牌风险",
    "核查 T+1 盘前 ST/退市风险与涨跌停板价位，确认未临时停牌",
    "若为夜市涨停价排板，确认单票仓位不超过当日建议仓位上限且接受炸板风险",
)


def _recent_champion_drawdown_pit(
    reader: ArenaReader, model_id: str, *, as_of: date, lookback_days: int = 20,
) -> float | None:
    """Compute strictly PIT 20-day drawdown using only outcomes settled before ``as_of``."""
    metrics = _settled_daily_metrics(
        reader, model_id, position_weight=0.10, observed_before=as_of,
    )
    recent_days = sorted(metrics.keys())[-lookback_days:]
    if not recent_days:
        return None
    return _max_drawdown([metrics[d]["daily_return"] for d in recent_days])


def build_overnight_briefing(
    reader: ArenaReader,
    prediction_date: date,
) -> dict[str, Any]:
    """Assemble a point-in-time read-only overnight briefing using historical champion snapshots."""
    models_by_id = {m.model_id: m for m in reader.list_models()}
    # Use snapshots recorded with model_role='champion' on prediction_date so later
    # promotions never rewrite historical briefings.
    day_champ_snaps = reader.list_snapshots(
        model_role="champion", start_date=prediction_date, end_date=prediction_date,
    )
    pools: list[dict[str, Any]] = []
    overall_action = "NO_TRADE"
    regimes_seen: list[str] = []

    for snap_meta in day_champ_snaps:
        model_id = str(snap_meta["model_id"])
        model_rec = models_by_id.get(model_id)
        snap = reader.get_snapshot(prediction_date, model_id)
        if snap is None or model_rec is None:
            continue
        regimes_seen.append(snap.sentiment_regime)
        base_scale = _REGIME_POSITION_SCALE.get(snap.sentiment_regime, 0.5)
        recent_dd = _recent_champion_drawdown_pit(reader, model_id, as_of=prediction_date)
        # Cold start (no settled history yet) or drawdown > 10% halves position scale.
        dd_scale = 0.5 if (recent_dd is None or recent_dd > 0.10) else 1.0

        # Force NO_TRADE on freezing regime regardless of snapshot flag.
        effective_action = (
            "NO_TRADE"
            if (snap.sentiment_regime == "freezing" or snap.action == "NO_TRADE")
            else "TRADE"
        )
        position_scale = 0.0 if effective_action == "NO_TRADE" else round(base_scale * dd_scale, 2)

        selected_cards = (
            []
            if effective_action == "NO_TRADE"
            else [
                {
                    "rank": p.rank,
                    "symbol": p.symbol,
                    "pool_tier": p.pool_tier,
                    "p_fill": round(p.p_fill, 4),
                    "expected_net_return": round(p.expected_net_return, 5),
                    "q10_return": round(p.q10_return, 5),
                    "p_close": round(p.p_close, 4),
                    "utility": round(p.utility, 5),
                    "disagreement_std": round(p.disagreement_std, 5),
                    "uncertainty_level": p.uncertainty_level,
                    "positive_drivers": p.attribution.get("positive", []),
                    "negative_drivers": p.attribution.get("negative", []),
                }
                for p in snap.picks
                if p.selected_for_trade
            ]
        )
        if effective_action == "TRADE" and selected_cards and position_scale > 0:
            overall_action = "TRADE"

        pools.append({
            "model_id": model_rec.model_id,
            "pool": model_rec.pool,
            "entry_mode": model_rec.entry_mode,
            "exit_policy": model_rec.exit_policy,
            "target_session": snap.target_session.isoformat(),
            "sentiment_regime": snap.sentiment_regime,
            "action": effective_action,
            "suggested_position_scale": position_scale,
            "recent_20d_drawdown": round(recent_dd, 4) if recent_dd is not None else None,
            "eligible_count": snap.eligible_count,
            "drift_psi": snap.drift_psi,
            "selected_cards": selected_cards,
        })

    return {
        "prediction_date": prediction_date.isoformat(),
        "overall_action": overall_action,
        "sentiment_regime": regimes_seen[0] if regimes_seen else "unknown",
        "champion_pools": pools,
        "post_close_checklist": list(_POST_CLOSE_CHECKLIST),
    }


def render_briefing_markdown(briefing: dict[str, Any]) -> str:
    """Render an overnight decision briefing into concise Chinese Markdown."""
    lines = [
        f"# 隔夜挂单决策简报（预测日：{briefing['prediction_date']}）",
        "",
        f"- **综合行动建议**：`{briefing['overall_action']}`",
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
            else "待累计（冷启动 0.5x）"
        )
        lines.extend([
            f"## 专家池：`{pool['pool']}` / `{pool['entry_mode']}` / `{pool['exit_policy']}`",
            f"- 模型：`{pool['model_id']}` | 行动：`{pool['action']}` | 建议仓位系数：`{pool['suggested_position_scale']:.2f}` | 近 20 日回撤：`{dd_str}`",
            "",
        ])
        cards = pool.get("selected_cards", [])
        if not cards:
            lines.append("- **今日建议空仓（NO_TRADE）**：当前无满足可成交/期望收益/左尾风险与情绪门控的标的。\n")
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
) -> dict[str, Any]:
    """Summarise worst losses, missed Top-K winners, and NO_TRADE conditional returns.

    When ``model_id`` is omitted, restricts strictly to historical ``model_role='champion'``
    snapshots so unpromoted challengers never contaminate the ledger. Only fully-settled
    prediction days are included.
    """
    start_date = end_date - timedelta(days=lookback_days * 2)
    rows = reader.fetch_joined_records(
        model_id=model_id, start_date=start_date, end_date=end_date,
    )
    if model_id is None:
        rows = [r for r in rows if r["model_role"] == "champion"]

    # Group by (prediction_date, model_id) and keep only fully settled snapshots.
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
            "rank": item["rank"],
            "pool_tier": item["pool_tier"],
            "sentiment_regime": item["sentiment_regime"],
            "p_fill": round(float(item["p_fill"]), 4),
            "expected_net_return": round(float(item["expected_net_return"]), 5),
            "outcome_net_return": round(float(item["outcome_net_return"]), 5),
            "outcome_exit_reason": item["outcome_exit_reason"],
            "attribution": item["attribution"],
        }

    return {
        "scope": model_id or "historical_champions_only",
        "window_start": unique_days[0] if unique_days else None,
        "window_end": unique_days[-1] if unique_days else None,
        "sessions_covered": len(unique_days),
        "worst_selected_losses_top5": [_compact(r) for r in worst_losses],
        "missed_topk_winners_top5": [_compact(r) for r in missed_winners],
        "no_trade_audit": {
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
