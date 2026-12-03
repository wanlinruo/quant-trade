"""AI 涨停契约（设计文档 §8.12）：影子榜单与研究回测，只读；不是交易信号。"""

from __future__ import annotations

from datetime import date
from typing import Literal

from qsys.webapp.contracts.base import Contract, Timestamp

ShadowState = Literal["unavailable", "waiting", "generating", "ready", "stale", "failed"]


class ShadowEntry(Contract):
    rank: int
    symbol: str
    name: str
    board: str
    # 模型输出的市场状态（strong / neutral / weak）；旧记录为空串时前端显示缺失
    market_state: str
    p_touch: float
    p_seal_given_touch: float
    p_close_limit: float
    actual_touched: bool | None
    actual_closed_limit: bool | None
    opened_at_limit: bool | None
    one_price_limit: bool | None


class CalibrationBin(Contract):
    """按收盘封板概率分箱：区间 [lo, hi)、样本数、预测均值与实际收盘封板比例（纯派生）。"""
    lo: float
    hi: float
    count: int
    mean_predicted: float
    actual_rate: float


class Calibration(Contract):
    # 与 calibration_error 同一窗口：截至快照日、最近 N 个全部出结果的预测日的榜单条目
    sessions: int
    samples: int
    first_date: date
    last_date: date
    bins: list[CalibrationBin]


class ShadowSnapshot(Contract):
    prediction_date: date
    target_session: date
    generated_at: Timestamp
    status: Literal["waiting", "generating", "ready", "failed"]
    model_version: str
    eligible_count: int
    rolling_precision_at_20: float | None
    calibration_error: float | None
    drift_score: float | None
    entries: list[ShadowEntry]


class ShadowDay(Contract):
    prediction_date: date
    target_session: date
    generated_at: Timestamp
    status: Literal["waiting", "generating", "ready", "failed"]
    model_version: str
    entry_count: int
    precision_at_20: float | None


class ShadowBoard(Contract):
    schema_version: Literal[1] = 1
    state: ShadowState
    message: str
    historical: bool
    snapshot: ShadowSnapshot | None
    history: list[ShadowDay]
    calibration: Calibration | None
    missing: dict[str, str]


class ResearchEntry(Contract):
    rank: int
    symbol: str
    name: str
    board: str
    market_state: str
    p_touch: float
    p_seal_given_touch: float
    p_close_limit: float
    actual_touched: bool
    actual_closed_limit: bool
    opened_at_limit: bool
    one_price_limit: bool


class ResearchDay(Contract):
    prediction_date: date
    target_session: date
    split: Literal["TEST", "OBS"]
    precision_at_20: float
    touch_precision_at_20: float
    entries: list[ResearchEntry]


class ResearchHistoryDay(Contract):
    prediction_date: date
    target_session: date
    split: Literal["TEST", "OBS"]
    precision_at_20: float
    touch_precision_at_20: float


class ResearchMonth(Contract):
    month: date
    split: Literal["TEST", "OBS"]
    precision_at_20: float
    predictions: int
    hits: int


class ResearchSummary(Contract):
    generated_at: Timestamp | None
    source_sha: str
    data_sha: str
    first_prediction_date: date
    last_prediction_date: date
    sessions: int
    test_sessions: int
    obs_sessions: int
    test_precision_at_20: float
    obs_precision_at_20: float
    obs_baseline_precision_at_20: float
    obs_lift_at_20: float
    obs_month_win_rate: float
    promoted_to_shadow: bool


class ResearchBoard(Contract):
    schema_version: Literal[1] = 1
    state: Literal["ready", "unavailable", "not_found"]
    message: str
    summary: ResearchSummary | None
    selected: ResearchDay | None
    history: list[ResearchHistoryDay]
    monthly: list[ResearchMonth]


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
    sentiment_regime: str
    action: Literal["TRADE", "NO_TRADE"]
    suggested_position_scale: float
    drift_psi: float | None


class ArenaPoolBriefing(Contract):
    slot_key: str
    model_id: str
    pool: Literal["continuation", "first_board"]
    entry_mode: Literal["overnight_limit_queue", "auction_limit_gate"]
    exit_policy: Literal["next_open", "two_stage_limit_hold"]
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


class ArenaModelStanding(Contract):
    slot_key: str
    model_id: str
    role: Literal["champion", "challenger", "retired"]
    pool: Literal["continuation", "first_board"]
    entry_mode: Literal["overnight_limit_queue", "auction_limit_gate"]
    exit_policy: Literal["next_open", "two_stage_limit_hold"]
    settled_sessions: int
    min_sessions_required: int
    settled_fills: int
    min_fills_required: int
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
