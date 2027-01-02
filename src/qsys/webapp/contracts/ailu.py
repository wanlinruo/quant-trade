"""新版 AI 涨停契约（KPL 主线共振 × 竞价微观 × E3 移动止盈，全时段实时 + 盘后对账只读视图）。"""

from __future__ import annotations

from typing import Literal

from qsys.webapp.contracts.base import Contract

AiluStage = Literal["uninitialized", "premarket_ready", "intraday_live", "settled", "degraded"]
AiluBook = Literal["expanded", "zt_only"]


class AiluSentimentSummary(Contract):
    regime: Literal["strong", "neutral", "frozen", "unknown"] = "unknown"
    max_exposure: float = 0.0
    max_slots: int = 0
    per_slot_budget: float = 0.0
    n_zt: int = 0
    n_zb: int = 0
    n_dt: int = 0
    zb_rate: float = 0.0


class AiluThemeItem(Contract):
    code: str
    name: str
    score: int
    yiziban_count: int = 0
    strong_count: int = 0
    leader_text: str = ""


class AiluSignalItem(Contract):
    symbol: str
    name: str
    stage_reached: int
    passed_final: bool = False
    status: Literal["buy", "wait", "drop"] = "drop"
    theme_code: str = ""
    theme_name: str = ""
    open_pct: float = 0.0
    bid_amt_ratio_pct: float = 0.0
    rel_slope: float | None = None
    rel_tail: float | None = None
    hot_num: int = 0
    buy_price: float | None = None
    reason: str = ""
    drop_note: str = ""


class AiluFunnelStep(Contract):
    id: int
    step: str
    count: int
    pass_count: int
    drop_count: int
    desc: str
    rule: str = ""


class AiluEquityPoint(Contract):
    session: str
    expanded_cum_return: float | None = None
    zt_only_cum_return: float | None = None
    bench_regime_cum_return: float | None = None
    bench_mkt_cum_return: float | None = None


class AiluGateStatus(Contract):
    settled_days: int = 0
    min_days: int = 60
    closed_trades: int = 0
    min_trades: int = 50
    cum_return: float = 0.0
    excess_vs_regime: float = 0.0
    max_drawdown: float = 0.0
    profit_factor: float = 0.0
    win_rate: float = 0.0


class AiluLiveReconcile(Contract):
    live_selected: list[str] = []
    settled_selected: list[str] = []
    matched: bool = True
    live_theme_source: str = "unknown"


class AiluOverview(Contract):
    schema_version: Literal[2] = 2
    stage: AiluStage
    message: str = ""
    book: AiluBook = "expanded"
    session: str | None = None
    available_days: list[str] = []
    frozen_at: str | None = None
    updated_at: str | None = None
    chain_verified: bool = False
    chain_message: str = ""
    theme_source: str = "full_market_quote_latest"
    degraded: bool = False
    hot_threshold: float = 0.0
    sentiment: AiluSentimentSummary = AiluSentimentSummary()
    funnel_steps: list[AiluFunnelStep] = []
    top_themes: list[AiluThemeItem] = []
    current_signals: list[AiluSignalItem] = []
    all_pool: list[AiluSignalItem] = []
    equity_curve: list[AiluEquityPoint] = []
    gate: AiluGateStatus = AiluGateStatus()
    live_reconcile: AiluLiveReconcile | None = None


class AiluTimelineStep(Contract):
    type: str = "pre"
    time: str = ""
    title: str = ""
    tag: str = ""
    desc: str = ""
    pills: list[str] = []


class AiluTradeItem(Contract):
    id: str
    book: AiluBook = "expanded"
    state: Literal["open", "win", "loss"] = "open"
    state_label: str = ""
    buy_date: str
    sell_date: str = "持仓中"
    symbol: str
    name: str
    theme: str = ""
    buy_price: float = 0.0
    sell_price: float = 0.0
    qty: int = 0
    hold_days: int = 1
    net_ret: float = 0.0
    pnl_rmb: float = 0.0
    exit_reason: str = ""
    snapshot_hash: str = ""
    timeline: list[AiluTimelineStep] = []


class AiluLedger(Contract):
    book: AiluBook = "expanded"
    chain_verified: bool = False
    chain_message: str = ""
    total_trades: int = 0
    open_count: int = 0
    win_count: int = 0
    loss_count: int = 0
    trades: list[AiluTradeItem] = []


class AiluTickPoint(Contract):
    t: str
    price: float
    vol: int = 0


class AiluTickTrace(Contract):
    schema_version: Literal[2] = 2
    book: AiluBook | None
    session: str | None = None
    symbol: str
    name: str = ""
    found: bool = False
    points: list[AiluTickPoint] = []
    brothers: list[str] = []


class KplCandidate(Contract):
    symbol: str
    status: Literal["buy", "wait", "drop"]
    stage_reached: int
    theme_code: str
    theme_name: str
    reason: str
    open_pct: float | None
    bid_amt_ratio_pct: float | None
    rel_slope: float | None
    rel_tail: float | None


class KplTailRow(Contract):
    symbol: str
    tags: list[bool]
    sector: str
    status: Literal["门禁拦截", "微观缺证", "微观淘汰", "主线缺证", "主线淘汰", "终筛缺证", "终筛淘汰", "入选"]
    main: str | None
    gap: str | None


class KplTail(Contract):
    generated_at: str
    state: Literal["冻结缺证", "门禁拦截", "终筛未决", "部分缺证", "完成"]
    selected: list[str] | None
    rows: list[KplTailRow]
    freeze_gaps: int
    fade: list[Literal["Y", "N", "?"]]


class KplShadowPosition(Contract):
    symbol: str
    buy_date: str
    qty: int
    avg_cost: float
    last_price: float
    market_value: float


class KplShadowBalance(Contract):
    """原策略雷达和同日影子状态对照，不证明委托或成交。"""

    cash: float
    market_value: float
    total_equity: float
    cum_return: float
    settled_days: int
    closed_trades: int
    positions: list[KplShadowPosition]


class KplSector(Contract):
    code: str
    name: str
    size: int
    seen: int
    rise: float
    strong: bool | None


class KplLeader(Contract):
    symbol: str
    code: str
    change: float
    edge: float


class KplPoint(Contract):
    clock: str
    seen: int | None
    rise: float | None
    fall: float | None
    locked: bool | None
    sectors: list[KplSector]
    leaders: list[KplLeader] | None
    cap: list[int] | None


class KplMetric(Contract):
    name: str | None = None
    day_change: float | None
    recent: float | None
    amount: float | None
    rank: int | None


class KplReview(Contract):
    source: Literal["盘后分钟重建 · 非实收"] = "盘后分钟重建 · 非实收"
    total: int
    points: list[KplPoint]
    metrics: dict[str, KplMetric]


class KplMinute(Contract):
    clock: str
    price: float | None
    amount: float | None


class KplTrace(Contract):
    source: Literal["盘后分钟重建 · 非实收"] = "盘后分钟重建 · 非实收"
    session: str
    cutoff: str
    book: AiluBook
    symbol: str
    minutes: list[KplMinute] | None


class KplWorkbench(Contract):
    """只读归档时间视图。无筛选证据时整个结果为空值，不能推断为无人入选。"""

    schema_version: Literal[1] = 1
    session: str
    cutoff: str
    book: AiluBook
    stage: Literal["missing", "premarket", "intraday", "radar"]
    message: str
    frozen_at: str | None = None
    prev_day: str | None = None
    sentiment: AiluSentimentSummary | None = None
    pool: list[str] | None = None
    recorded_at: str | None = None
    candidates: list[KplCandidate] | None = None
    themes: list[AiluThemeItem] | None = None
    funnel: list[int] | None = None
    review: KplReview | None = None
    tail: KplTail | None = None
    shadow_balance: KplShadowBalance | None = None
