"""Event-driven slot-constrained portfolio ledger for First-Board v2 (#795).

Hardened invariants:
- B1: ALL filled entries enter the event queue and occupy slots (never pre-filter out
  unclosed or missing-exit trades using future exit outcomes).
- B2: Never back-book an exit occurring outside the evaluated split onto the entry day.
- B3: ``forced_mark_to_market`` is a locked valuation, NOT a realized sale, so it never
  releases a slot for subsequent new entries.
- H8: Prevent duplicate concurrent holdings of the same symbol; slots release strictly
  after the exit trading day (``exit_date < entry_day``) so same-day proceeds never fund
  same-day entries.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any

import polars as pl


@dataclass(frozen=True)
class EventPortfolioConfig:
    """Slot-constrained event-driven portfolio parameters."""

    position_weight: float = 0.10
    max_concurrent_slots: int = 10
    max_entries_per_day: int = 3

    def __post_init__(self) -> None:
        if not (0.0 < self.position_weight <= 1.0):
            raise ValueError("position_weight must be in (0, 1]")
        if self.max_concurrent_slots < 1 or self.max_entries_per_day < 1:
            raise ValueError("slot limits must be >= 1")
        if self.position_weight * self.max_concurrent_slots > 1.0 + 1e-9:
            raise ValueError("total slot exposure cannot exceed 100%")


def _max_drawdown(daily_returns: list[float]) -> float:
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in daily_returns:
        equity *= (1.0 + r)
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    return float(max_dd)


def simulate_event_portfolio(
    trades: pl.DataFrame,
    sessions: list[date],
    config: EventPortfolioConfig = EventPortfolioConfig(),
) -> dict[str, Any]:
    """Simulate a strictly causal event-driven slot portfolio over ``sessions``."""
    if not sessions:
        return {
            "sessions": 0,
            "triggered_signals": 0,
            "filled_candidates": 0,
            "accepted_trades": 0,
            "settled_in_split_trades": 0,
            "carryout_trades": 0,
            "unclosed_or_missing_exit": 0,
            "forced_mtm_trades": 0,
            "rejected_for_slot": 0,
            "cum_return": 0.0,
            "mean_daily_return": 0.0,
            "annualised_sharpe": 0.0,
            "max_drawdown": 0.0,
            "win_rate": 0.0,
            "payoff_ratio": 0.0,
            "month_win_rate": 0.0,
            "top5_profit_share": 0.0,
            "raw_metrics": {
                "cum_return": 0.0,
                "annualised_sharpe": 0.0,
                "max_drawdown": 0.0,
                "month_win_rate": 0.0,
                "top5_profit_share": 0.0,
            },
            "daily_returns": {},
            "accepted_keys": [],
        }

    session_set = set(sessions)
    triggered = (
        int(
            trades.filter(
                pl.col("signal_triggered") & pl.col("target_session").is_in(list(session_set))
            ).height
        )
        if not trades.is_empty()
        else 0
    )
    # B1: include ALL filled entries in this split regardless of whether exit succeeded/closed.
    filled = (
        trades.filter(
            pl.col("outcome_filled")
            & pl.col("target_session").is_in(list(session_set))
        )
        if not trades.is_empty()
        else pl.DataFrame()
    )

    entry_events: list[dict[str, Any]] = []
    if not filled.is_empty():
        for r in filled.iter_rows(named=True):
            target: date = r["target_session"]
            exec_at: datetime = r.get("exec_bar_start") or r.get("exec_at") or datetime.combine(target, time(9, 32))
            exit_day: date | None = r.get("outcome_exit_date")
            exit_reason = str(r.get("outcome_exit_reason") or "")
            net_ret = r.get("outcome_net_return")
            finite_ret = float(net_ret) if (net_ret is not None and math.isfinite(float(net_ret))) else None
            # B3: forced_mark_to_market is a locked valuation, NOT a realized cash sale -> never releases slot.
            releases_slot = (
                exit_day is not None
                and finite_ret is not None
                and exit_reason != "forced_mark_to_market"
            )
            entry_events.append({
                "prediction_date": r["prediction_date"],
                "target_session": target,
                "symbol": str(r["symbol"]),
                "exec_at": exec_at,
                "exit_date": exit_day,
                "exit_reason": exit_reason,
                "releases_slot": releases_slot,
                "funnel_score": int(r.get("funnel_score") or 0),
                "net_return": finite_ret,
            })

    entry_events.sort(key=lambda e: (e["exec_at"], -e["funnel_score"], e["symbol"]))

    # Active positions: (symbol, release_after_date | None).
    # None means position never releases its slot (unclosed / missing exit / forced MTM).
    active_positions: list[tuple[str, date | None]] = []
    entries_today: dict[date, int] = {}
    accepted: list[dict[str, Any]] = []
    rejected_for_slot = 0

    for ev in entry_events:
        day: date = ev["target_session"]
        # H8: release only positions whose realized sale completed strictly before ``day``.
        active_positions = [
            (sym, rel_day)
            for sym, rel_day in active_positions
            if rel_day is None or rel_day >= day
        ]
        active_syms = {sym for sym, _ in active_positions}
        day_used = entries_today.get(day, 0)
        if (
            ev["symbol"] in active_syms
            or len(active_positions) >= config.max_concurrent_slots
            or day_used >= config.max_entries_per_day
        ):
            rejected_for_slot += 1
            continue
        active_positions.append((ev["symbol"], ev["exit_date"] if ev["releases_slot"] else None))
        entries_today[day] = day_used + 1
        accepted.append(ev)

    # B2: book realized returns strictly on actual exit_date inside ``sessions`` (NEVER back-book to entry day).
    daily_ret_map: dict[date, float] = {d: 0.0 for d in sessions}
    trade_returns: list[float] = []
    settled_in_split = 0
    carryout_trades = 0
    unclosed_or_missing = 0
    forced_mtm_trades = 0

    for ev in accepted:
        exit_day = ev["exit_date"]
        ret = ev["net_return"]
        is_mtm = ev["exit_reason"] == "forced_mark_to_market"
        if is_mtm:
            forced_mtm_trades += 1
        if exit_day is None or ret is None:
            unclosed_or_missing += 1
            continue
        if exit_day in daily_ret_map:
            daily_ret_map[exit_day] += ret * config.position_weight
            trade_returns.append(ret)
            # H-R2-2: forced_mark_to_market is a locked valuation, never counts toward realized settled trades.
            if not is_mtm:
                settled_in_split += 1
        else:
            carryout_trades += 1

    ordered_rets = [daily_ret_map[d] for d in sessions]
    equity = 1.0
    for r in ordered_rets:
        equity *= (1.0 + r)
    cum_ret = equity - 1.0
    mean_r = sum(ordered_rets) / len(ordered_rets)
    var_r = sum((r - mean_r) ** 2 for r in ordered_rets) / max(len(ordered_rets) - 1, 1)
    std_r = math.sqrt(var_r)
    sharpe = (mean_r / std_r * math.sqrt(252.0)) if std_r > 1e-12 else 0.0
    max_dd = _max_drawdown(ordered_rets)

    wins = [r for r in trade_returns if r > 0]
    losses = [r for r in trade_returns if r <= 0]
    win_rate = len(wins) / len(trade_returns) if trade_returns else 0.0
    avg_win = sum(wins) / len(wins) if wins else 0.0
    avg_loss = abs(sum(losses) / len(losses)) if losses else 0.0
    payoff = (avg_win / avg_loss) if avg_loss > 1e-12 else (avg_win if avg_win > 0 else 0.0)

    by_month: dict[tuple[int, int], float] = {}
    for d, r in zip(sessions, ordered_rets, strict=True):
        key = (d.year, d.month)
        by_month[key] = (1.0 + by_month.get(key, 0.0)) * (1.0 + r) - 1.0
    month_win_rate = (
        sum(1 for v in by_month.values() if v > 0) / len(by_month)
        if by_month else 0.0
    )

    pos_contribs = sorted((r * config.position_weight for r in wins), reverse=True)
    total_pos = sum(pos_contribs)
    top5_share = (sum(pos_contribs[:5]) / total_pos) if total_pos > 1e-12 else 0.0

    return {
        "sessions": len(sessions),
        "triggered_signals": triggered,
        "filled_candidates": int(filled.height),
        "accepted_trades": len(accepted),
        "settled_in_split_trades": settled_in_split,
        "carryout_trades": carryout_trades,
        "unclosed_or_missing_exit": unclosed_or_missing,
        "forced_mtm_trades": forced_mtm_trades,
        "rejected_for_slot": rejected_for_slot,
        "cum_return": round(cum_ret, 6),
        "mean_daily_return": round(mean_r, 6),
        "annualised_sharpe": round(sharpe, 4),
        "max_drawdown": round(max_dd, 4),
        "win_rate": round(win_rate, 4),
        "payoff_ratio": round(payoff, 4),
        "month_win_rate": round(month_win_rate, 4),
        "top5_profit_share": round(top5_share, 4),
        "raw_metrics": {
            "cum_return": cum_ret,
            "annualised_sharpe": sharpe,
            "max_drawdown": max_dd,
            "month_win_rate": month_win_rate,
            "top5_profit_share": top5_share,
        },
        "daily_returns": {d.isoformat(): daily_ret_map[d] for d in sessions},
        "accepted_keys": [
            (e["target_session"].isoformat(), e["symbol"]) for e in accepted
        ],
    }
