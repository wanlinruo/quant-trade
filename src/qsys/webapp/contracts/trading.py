"""交易组对外契约（#662 计划 06c）。

金额单位元，比例取 0–1；没有直取事实就返回 ``None``，原因写入 ``missing``。
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from qsys.webapp.contracts.base import Contract, Timestamp
from qsys.webapp.contracts.shell import KillStatus


class TradingDisabled(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[False] = False


class HoldingSymbols(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    at: Timestamp
    valid_for_ms: int
    symbols: list[str]


class TradingDayInfo(Contract):
    selected: date | None
    available: list[date]


class MoneyObservation(Contract):
    at: Timestamp | None
    cash: float | None
    market_value: float | None
    total_value: float | None
    return_ratio: None = None


class TradingPosition(Contract):
    symbol: str
    # 证券名称（warehouse 名称历史，按快照日）；取不到为 None
    name: str | None
    total_qty: int
    available_qty: int
    avg_cost: float | None
    last_price: float | None
    market_value: float | None
    reserved_qty: int | None
    # 昨收：price_limits_daily（Tushare stk_limit）直取 pre_close，取不晚于快照日的最近交易日
    pre_close: float | None
    pre_close_day: date | None


class TradingHeartbeat(Contract):
    source: str
    at: Timestamp | None
    age_seconds: float | None
    threshold_seconds: float | None
    fresh: bool | None
    detail: str | None
    version: str | None = None


class RiskLimit(Contract):
    id: str
    label: str
    value: float | None
    limit: float
    ratio: float | None
    unit: Literal["ratio", "yuan"]
    state: Literal["ok", "warning", "blocked", "unknown"]


class EquityPoint(Contract):
    day: date
    total_value: float | None


class AccountPoint(Contract):
    """health-observer 留存的券商账户快照（#709 B2）；at 为快照自带时刻。"""
    at: Timestamp
    total_value: float | None
    cash: float | None
    market_value: float | None


class LiveTradingOverview(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    historical: bool = False
    day: TradingDayInfo
    posture: Literal["trading", "reduce_only", "closed", "unknown"]
    posture_label: str
    observation: MoneyObservation
    positions: list[TradingPosition]
    heartbeats: list[TradingHeartbeat]
    kill: KillStatus
    risks: list[RiskLimit]
    equity: list[EquityPoint]
    # 所选交易日的账户分时（每 60 秒一次留存，#709 B2）；观察器库不可读为 None
    intraday: list[AccountPoint] | None
    order_count: int | None
    # 所选交易日实盘链路中断告警次数：live.heartbeat.timeout 与 subject=live-core 的
    # observer.chain.down 的 firing 事件；告警目录不可读为 None（#709）
    link_faults: int | None
    missing: dict[str, str]


class OrderStage(Contract):
    state: str
    at: Timestamp | None
    detail: str | None


class TradingOrder(Contract):
    id: str
    event_key: str
    symbol: str
    side: str
    qty: int
    remaining_qty: int
    order_type: str
    limit_price: float | None
    status: str
    created_at: Timestamp
    updated_at: Timestamp | None
    broker_order_id: str | None
    broker_accepted_at: Timestamp | None
    unknown_no_retry: bool
    stages: list[OrderStage]


class TradingFill(Contract):
    order_id: str
    symbol: str
    side: str
    qty: int
    price: float
    fee: float
    filled_at: Timestamp
    broker_order_id: str | None
    broker_trade_id: str | None


class TradingReject(Contract):
    order_id: str
    symbol: str
    side: str
    qty: int
    reason: str
    at: Timestamp


class TradingOrders(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    day: TradingDayInfo
    orders: list[TradingOrder]
    fills: list[TradingFill]
    rejects: list[TradingReject]
    missing: dict[str, str]


class ReconCell(Contract):
    day: date
    layer: Literal["cash", "positions", "orders"]
    state: Literal["consistent", "inconsistent", "unknown", "not_applicable", "not_started"]
    at: Timestamp | None
    detail: str | None
    reason: str | None = None
    mismatch_count: int | None = None


class ReconciliationRecord(Contract):
    at: Timestamp | None
    layer: str
    mode: str
    consistent: bool | None
    cash_diff: float | None
    mismatches: int | None
    detail: str


class KillReviewItemInfo(Contract):
    id: str
    label: str
    state: Literal["pass", "fail", "unknown", "confirm", "info"]
    detail: str
    observed: dict[str, JsonValue]


class KillReviewInfo(Contract):
    reviewed_at: Timestamp
    overall: Literal["ready", "blocked", "needs_confirmation"]
    engaged: bool
    stale: bool
    items: list[KillReviewItemInfo]


class KillEventInfo(Contract):
    """一道停机闸的一次状态变化（health-observer 留存，#709 B1）。"""
    observed_at: Timestamp          # 观测到变化的时刻（精度 = 观测周期）
    source: Literal["redis", "linux_local", "windows_gateway"]
    state: Literal["engaged", "clear", "unknown"]
    reason: str | None              # 写入方原样写下的原因；网关只报布尔，为 None
    stamp: Timestamp | None         # 写入方自带的落闸时刻（直取）；解除没有
    baseline: bool                  # 观察器启动时的初始状态，不是一次变化


class TradingReconciliation(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    day_scope: Literal["historical", "today", "future"] = "today"
    day: TradingDayInfo
    selected_layers: list[ReconCell] = []
    heatmap: list[ReconCell]
    records: list[ReconciliationRecord]
    risks: list[RiskLimit]
    kill: KillStatus
    review: KillReviewInfo | None
    # 近 30 天三道停机闸的状态变化（时间倒序）；观察器库不可读为 None
    kill_events: list[KillEventInfo] | None
    missing: dict[str, str]


class StrategyRunInfo(Contract):
    event_key: str
    phase: str
    scheduled_at: Timestamp | None
    started_at: Timestamp | None
    finished_at: Timestamp | None
    duration_ms: int
    status: Literal["completed", "failed"]
    candidates: int | None
    routed: int | None
    passed: int | None
    orders: int
    rejects: int
    summary: str
    reasons: dict[str, int]
    note: str
    error: str
    event_status: str | None
    event_detail: str | None
    details: list[dict[str, JsonValue]] = []


class RunBinding(Contract):
    """实盘核心**当前**绑定（读取时刻），不是逐次运行时的版本；运行记录本身不带版本。"""
    version_id: str | None            # 承袭模拟账户的策略版本
    paper_account_name: str | None    # 承袭的模拟账户
    release_sha: str | None           # live-core 当前发布的 source_sha（节点 release.json 直取）
    released_at: Timestamp | None     # current 指针切换时刻（文件系统 mtime）
    strategy_id: str | None = None    # 承袭模拟账户对应的策略 ID（当前绑定，非历史运行快照）
    strategy_name: str | None = None  # 承袭模拟账户对应的策略名称（当前绑定，非历史运行快照）


class TradingRuns(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    day: TradingDayInfo
    runs: list[StrategyRunInfo]
    binding: RunBinding
    report_text: str | None
    missing: dict[str, str]


class PaperAccountRow(Contract):
    id: str
    name: str
    strategy_name: str
    version_id: str
    status: str
    activation_date: date
    error: str | None
    total_value: float | None
    return_ratio: float | None
    max_drawdown_ratio: float | None
    position_count: int | None
    # 最近 40 个交易日每日收盘结算后的总资产（时间正序，直取 paper_equity）；读不到为空
    recent_nav: list[float]


class PaperAccounts(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    accounts: list[PaperAccountRow]


class PaperEquityPoint(Contract):
    at: Timestamp | None
    day: date
    total_value: float
    strategy_ratio: float | None
    benchmark_ratio: float | None


class PaperBacktestPoint(Contract):
    day: date
    total_value: float | None
    return_ratio: float | None


class PaperAccountDetail(PaperAccountRow):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    backtest_id: str
    strategy_id: str
    initial_cash: float
    cash: float
    notify_mask: str | None
    positions: list[dict[str, JsonValue]]
    orders: list[dict[str, JsonValue]]
    fills: list[dict[str, JsonValue]]
    rejects: list[dict[str, JsonValue]]
    events: list[dict[str, JsonValue]]
    logs: list[dict[str, JsonValue]]
    runs: list[StrategyRunInfo]
    equity: list[PaperEquityPoint]
    source_backtest: list[PaperBacktestPoint]
    day: TradingDayInfo
    missing: dict[str, str]
    # 模拟账户与来源回测的费用假设（无法确认时为 None，不以默认值猜测，#858）
    cost_assumption: str | None = None
    source_cost_assumption: str | None = None


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PaperActionRequest(_Request):
    action: Literal["pause", "resume", "end"]


class PaperNotifyRequest(_Request):
    webhook: str


class PaperActionResult(Contract):
    schema_version: Literal[1] = 1
    id: str
    status: str
    notify_mask: str | None = None
