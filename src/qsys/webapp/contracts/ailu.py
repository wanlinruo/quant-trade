"""AI 预测涨停契约（limit_up_v2 隔夜简报与赛马场，只读；不是交易信号）。"""

from __future__ import annotations

from datetime import date
from typing import Literal

from qsys.research.limit_up_v2.outcomes import ArenaEntryMode, ArenaExitPolicy
from qsys.webapp.contracts.base import Contract, Timestamp

ArenaState = Literal["unavailable", "empty", "ready", "failed"]


class ArenaDriver(Contract):
    feature: str
    contribution: float


class ArenaGateThresholds(Contract):
    min_fill_prob: float
    min_utility: float
    max_tail_loss: float
    max_picks_per_day: int


class ArenaPickCard(Contract):
    rank: int
    symbol: str
    name: str
    name_is_fallback: bool
    sw_l1_name: str
    pool_tier: str
    p_fill: float
    expected_net_return: float
    q10_return: float
    p_close: float
    utility: float
    disagreement_std: float
    uncertainty_level: Literal["low", "medium", "high"]
    attribution_method: str
    attribution_scope: str
    positive_drivers: list[ArenaDriver]
    negative_drivers: list[ArenaDriver]


class ArenaCandidatePoint(Contract):
    symbol: str
    name: str
    p_fill: float
    expected_net_return: float
    q10_return: float
    utility: float
    selected: bool
    gate_passed: bool
    filter_reason: str


class ArenaEquityPoint(Contract):
    prediction_date: date
    target_session: date
    slot_key: str
    model_id: str
    cum_return: float
    drawdown: float
    action: Literal["TRADE", "NO_TRADE"]


class ArenaMonitorPoint(Contract):
    prediction_date: date
    slot_key: str
    model_id: str | None = None
    sentiment_regime: str
    action: Literal["TRADE", "NO_TRADE"]
    suggested_position_scale: float
    drift_psi: float | None


class ArenaPoolBriefing(Contract):
    slot_key: str
    model_id: str
    model_role: Literal["champion", "challenger", "retired"] = "champion"
    pool: Literal["continuation", "first_board"]
    entry_mode: ArenaEntryMode
    exit_policy: ArenaExitPolicy
    target_session: date
    sentiment_regime: str
    action: Literal["TRADE", "NO_TRADE"]
    suggested_position_scale: float
    recent_20d_drawdown: float | None
    eligible_count: int
    frontier_count: int
    drift_psi: float | None
    gate_thresholds: ArenaGateThresholds
    selected_cards: list[ArenaPickCard]
    candidate_points: list[ArenaCandidatePoint]
    checklist: list[str]
    # 同槽位全部活跃模型（champion + challenger）已结算预测日集合交集（截至当前累计，中间可能存在缺口）
    comparable_window_start: date | None = None
    comparable_window_end: date | None = None
    comparable_sessions: int = 0
    active_model_count: int = 0


class ArenaModelStanding(Contract):
    slot_key: str
    model_id: str
    role: Literal["champion", "challenger", "retired"]
    pool: Literal["continuation", "first_board"]
    entry_mode: ArenaEntryMode
    exit_policy: ArenaExitPolicy
    settled_sessions: int
    min_sessions_required: int
    settled_fills: int
    min_fills_required: int
    # 首个与最末已结算预测日边界（截至当前累计，中间可能存在未结算缺口，实际样本数以 settled_sessions 为准）
    settled_start: date | None = None
    settled_end: date | None = None
    # Challenger 与同槽位 Champion 已结算预测日集合的交集日数（Champion 自身为 None）
    comparable_sessions_vs_champion: int | None = None
    cum_return: float | None
    max_drawdown: float | None
    sharpe: float | None
    brier_fill: float | None
    brier_close: float | None
    latest_drift_psi: float | None
    proposal_status: str | None


class ArenaSectorOverlap(Contract):
    sw_l1_name: str
    slots: list[str]
    symbols: list[str]


class ArenaHistoryDay(Contract):
    prediction_date: date
    target_session: date
    sentiment_regime: str
    action: Literal["TRADE", "NO_TRADE"]
    selected_count: int


class ArenaBoard(Contract):
    schema_version: Literal[1] = 1
    state: ArenaState
    message: str
    historical: bool
    prediction_date: date | None
    replayed_at: Timestamp | None = None
    selected_model_id: str | None = None
    selected_model_role: Literal["champion", "challenger", "retired"] | None = None
    selected_model_slot_key: str | None = None
    selected_model_missing_reason: str | None = None
    overall_action: Literal["TRADE", "NO_TRADE"] | None
    sentiment_regime: str | None
    champion_pools: list[ArenaPoolBriefing]
    standings: list[ArenaModelStanding]
    equity_series: list[ArenaEquityPoint]
    monitor_series: list[ArenaMonitorPoint]
    sector_overlaps: list[ArenaSectorOverlap]
    history: list[ArenaHistoryDay]


class ArenaErrorItem(Contract):
    prediction_date: date
    model_id: str
    symbol: str
    name: str
    sw_l1_name: str
    rank: int
    pool_tier: str
    sentiment_regime: str
    p_fill: float
    expected_net_return: float
    utility: float
    filter_reason: str
    outcome_net_return: float
    outcome_exit_reason: str


class ArenaNoTradeAudit(Contract):
    trade_day_filled_count: int
    trade_day_mean_return: float | None
    no_trade_sessions: int
    hypothetical_top3_filled_count: int
    hypothetical_top3_mean_return: float | None
    hypothetical_mean_negative: bool | None


class ArenaErrorLedger(Contract):
    schema_version: Literal[1] = 1
    state: ArenaState
    message: str
    scope: str
    window_start: date | None
    window_end: date | None
    sessions_covered: int
    worst_selected_losses_top5: list[ArenaErrorItem]
    missed_topk_winners_top5: list[ArenaErrorItem]
    no_trade_audit: ArenaNoTradeAudit | None
