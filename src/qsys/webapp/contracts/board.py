"""打板看板对外契约（#662 R2，设计文档 §8.9）。

子模型与读取器 ``queries.board_reader`` 的内部读模型同名同字段，时间一律带时区。
不进契约的只有两项：采集器 ``status.json``（运维组另行定义）与题材快照指纹 ``concept_sha``。
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from qsys.webapp.contracts.base import Contract, Timestamp
from qsys.webapp.contracts.market import MarketSchedule

CardStatus = Literal["sealed", "unknown", "broken", "touched", "rush"]
CompareStatus = Literal["promoted", "broken", "rush", "limit_down", "unknown", "missed"]
Pair = tuple[int | None, int | None]


class BoardSentiment(Contract):
    published_at: Timestamp
    quotes: int
    sealed: int
    limit_down: int
    touched: int
    broken: int
    seal_rate: float | None
    max_height: int | None
    promote_1_2: Pair
    promote_2_3: Pair
    promote_3_up: Pair
    rushing: int
    missing_limit: int
    seal_unknown: int


class BoardCard(Contract):
    symbol: str
    name: str
    status: CardStatus
    column: str | None
    height: int | None
    prev_height: int | None
    first_seal: Timestamp | None
    open_times: int
    resealed: bool
    pct: float | None
    is_st: bool | None
    is_bj: bool
    entered_at: Timestamp
    reason: str
    diffs: dict[str, str | int | None]  # 字段 → 直取值原样（盘后对账差异；高度/开板为整数，上游缺失为 null）


class BoardMismatch(Contract):
    """盘后收盘观测与直取 limit_list_d 的结构化字段对照（#850）；仅在非回放定版帧返回。"""

    symbol: str
    name: str
    field: str
    observed: str | int | None
    direct: str | int | None
    in_cards: bool


class BoardColumn(Contract):
    code: str
    name: str
    sealed_count: int | None
    first_seal: Timestamp | None
    gradient: dict[str, int]


class LadderRow(Contract):
    key: str
    label: str
    yesterday: int | None
    cells: dict[str, list[str]]


class CompareItem(Contract):
    symbol: str
    name: str
    pct: float | None
    column: str | None
    status: CompareStatus
    first_seal: Timestamp | None
    open_times: int | None
    prediction: float | None


class CompareGroup(Contract):
    level: int
    items: list[CompareItem]
    promoted: int


class BoardShadow(Contract):
    state: str
    message: str
    prediction_date: date | None
    model_version: str | None
    precision_at_20: float | None
    scored: int
    hits: int | None


class BoardEvent(Contract):
    at: Timestamp
    symbol: str
    name: str
    kind: str
    detail: str


class ConceptCurve(Contract):
    code: str
    name: str
    points: list[tuple[Timestamp, int]]


class BoardMeta(Contract):
    prev_day: date | None
    concept_fetched_at: Timestamp | None
    concept_error: str | None
    st_published: bool
    heights_error: str | None
    compacted_at: Timestamp | None
    compact_error: str | None
    reconciled_at: Timestamp | None
    reconcile_error: str | None
    has_raw: bool


class EffectItem(Contract):
    symbol: str
    name: str
    pct: float | None
    status: CompareStatus


class MoneyEffect(Contract):
    total: int
    priced: int
    no_quote: int
    avg_pct: float | None
    red_rate: float | None
    multi_avg_pct: float | None
    big_loss: int
    top_level: int
    top_items: list[EffectItem]


class LayerRow(Contract):
    level: int
    total: int
    promoted: int
    broken: int
    break_up: int
    break_down: int
    limit_down: int
    unknown: int
    no_quote: int
    rate: float | None
    prev_rate: float | None
    avg_pct: float | None


class Board(Contract):
    schema_version: Literal[1] = 1
    available: Literal[True] = True
    message: str
    day: date
    days: list[date]
    mode: Literal["live", "final", "history"]
    provisional: bool  # 盘中观测（mode == "live"），数值为暂计
    is_replay: bool = False  # 当前帧早于当日最后一帧（回放中间时刻）
    reconciled: bool = False  # 当日已完成盘后 limit_list_d 对账
    at: Timestamp | None
    times: list[Timestamp]
    meta: BoardMeta
    sentiment: BoardSentiment | None
    columns: list[BoardColumn]
    rows: list[LadderRow]
    cards: dict[str, BoardCard]
    compare: list[CompareGroup]
    compare_unknown: int
    shadow: BoardShadow | None
    timeline: list[BoardEvent]
    curves: list[ConceptCurve]
    mismatch_count: int
    mismatches: list[BoardMismatch] = []
    effect: MoneyEffect | None
    layers: list[LayerRow]
    schedule: MarketSchedule | None
    errors: dict[str, Literal["读取失败"]]


class BoardUnavailable(Contract):
    schema_version: Literal[1] = 1
    available: Literal[False] = False
    message: str
    day: date | None
    days: list[date]


class BoardSeriesPoint(Contract):
    at: Timestamp
    price: float
    volume: int | None  # 相邻快照累计成交量之差；首点或回退为 None


class BoardSeriesEvent(Contract):
    at: Timestamp
    kind: str
    detail: str


class BoardSeries(Contract):
    schema_version: Literal[1] = 1
    available: bool
    message: str
    symbol: str
    name: str
    limit_up: float | None
    prev_close: float | None
    first_seal: Timestamp | None
    points: list[BoardSeriesPoint]
    events: list[BoardSeriesEvent]


# ---- 近 N 日接力（#709）：warehouse limit_list_d 直取连板数的纯派生，不含 ST ----
class RelayRate(Contract):
    level: int                # k：k→k+1
    base: int | None          # 前一交易日连板数为 k 的家数；该日无 limit_list_d 记录为 None
    promoted: int | None      # 其中当日连板数为 k+1 的家数
    rate: float | None        # promoted / base；分母为 0 或未知时为 None


class RelayDay(Contract):
    day: date
    prev_day: date
    rates: list[RelayRate]
    max_height: int | None    # 当日 limit_list_d 最高连板数（不含 ST）


class BoardRelay(Contract):
    schema_version: Literal[1] = 1
    available: bool
    message: str
    days: list[RelayDay]


class BoardSentimentLatest(Contract):
    """最新一份看板快照的情绪摘要（供市场页连板高度，复用看板缓存，不另读库）。"""
    schema_version: Literal[1] = 1
    available: bool
    message: str
    day: date | None
    mode: Literal["live", "final", "history"] | None
    sentiment: BoardSentiment | None
