"""跨机消息协议。

刻意不依赖 qsys.core —— Windows 侧执行代理只需要这个模块和 redis-py，
依赖越少越不容易在 Windows 上出问题（spec §11）。

Redis Stream 的字段值必须是字符串，故整条消息序列化为单个 JSON payload。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Message(BaseModel):
    def to_payload(self) -> dict[str, str]:
        return {"type": type(self).__name__, "data": self.model_dump_json()}

    @classmethod
    def from_payload(cls, payload: dict[str, str]) -> Self:
        tag = payload.get("type")
        if tag != cls.__name__:
            raise ValueError(f"expected {cls.__name__}, got {tag!r}")
        return cls.model_validate_json(payload["data"])


class OrderCommand(Message):
    schema_version: int = 2
    session_id: str = ""
    strategy_id: str = ""
    client_order_id: str
    symbol: str
    side: Literal["buy", "sell"]
    qty: int
    order_type: Literal["market", "limit"]
    limit_price: float | None = None
    created_at: datetime
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.qty <= 0:
            raise ValueError(f"qty must be positive: {self.qty}")
        if self.order_type == "limit" and self.limit_price is None:
            raise ValueError("limit order requires limit_price")
        return self


class FillEvent(Message):
    client_order_id: str
    symbol: str
    side: Literal["buy", "sell"]
    qty: int
    price: float
    fee: float
    filled_at: datetime
    broker_order_id: str | None = None
    broker_trade_id: str | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.qty <= 0 or self.price <= 0 or self.fee < 0:
            raise ValueError("fill qty/price must be positive and fee non-negative")
        return self


class OrderStatusEvent(Message):
    """券商委托状态变化；委托受理与成交是两件不同的事。"""

    client_order_id: str
    broker_order_id: str
    symbol: str
    side: Literal["buy", "sell"]
    ordered_qty: int
    filled_qty: int
    remaining_qty: int
    status: Literal[
        "accepted", "partially_filled", "filled", "cancelled", "rejected", "unknown"
    ]
    at: datetime
    reason: str = ""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.ordered_qty <= 0 or not 0 <= self.filled_qty <= self.ordered_qty:
            raise ValueError("invalid order status quantities")
        if self.remaining_qty != self.ordered_qty - self.filled_qty:
            raise ValueError("remaining_qty must equal ordered_qty - filled_qty")
        return self


class DispatchStatusEvent(Message):
    """发送尝试的事实；不包含券商单号，不推进成交或释放预留。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    client_order_id: str = Field(min_length=1)
    strategy_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    attempt_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    session_nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    command_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    state: Literal["dispatching", "transport_received", "unknown",
                   "resolved_present", "resolved_absent"]
    at: datetime
    reason: str = ""
    transport_ack_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class RejectEvent(Message):
    client_order_id: str
    symbol: str
    reason: str
    at: datetime
    side: Literal["buy", "sell"] | None = None
    unfilled_qty: int | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.unfilled_qty is not None and self.unfilled_qty < 0:
            raise ValueError("unfilled_qty must be non-negative")
        return self


class PositionSnapshot(BaseModel):
    total_qty: int
    available_qty: int
    avg_cost: float
    # 券商直取的持仓市值。取不到就是 None，**不得按 0 或 qty×avg_cost 反推**——
    # 现金等价物的可比现金要用它，推错就会把对账判反。
    market_value: float | None = None


class AccountSnapshot(Message):
    at: datetime
    cash: float
    positions: dict[str, PositionSnapshot]
    frozen_cash: float = 0.0
    market_value: float = 0.0
    total_asset: float | None = None
    # 账户级全部可撤委托数。旧 agent 未上报时为 None，实盘验证按未知拒绝。
    active_order_count: int | None = None

    @field_validator("active_order_count")
    @classmethod
    def _active_orders_non_negative(cls, value: int | None) -> int | None:
        if value is not None and value < 0:
            raise ValueError("active_order_count must be non-negative")
        return value


class ControlCommand(Message):
    action: Literal["kill", "resume", "cancel_all", "query"]
    at: datetime
    reason: str = ""


class HostProcess(BaseModel):
    """Windows 节点上一个被关注进程的只读观测（#697）：不存在时 pid 为 None。"""

    name: str
    pid: int | None = None
    memory_bytes: int | None = None


class HostStatus(BaseModel):
    """执行网关所在 Windows 主机的资源观测（#697）。各项读不到为 None，不填默认值。"""

    sampled_at: datetime
    cpu_ratio: float | None = Field(default=None, ge=0, le=1)
    memory_ratio: float | None = Field(default=None, ge=0, le=1)
    disk_mount: str | None = None
    disk_free_bytes: int | None = None
    disk_total_bytes: int | None = None
    processes: list[HostProcess] = []
    error: str | None = None


class Heartbeat(Message):
    source: str
    at: datetime
    # 仅供运营监控解释发送端当前节奏；LIVE 安全检查仍使用固定阈值。
    expected_interval_s: float | None = None
    phase: str | None = None
    # core 的进程存活与策略事件进度是两个信号。事件由独立心跳线程发布，
    # 因而耗时事件不会伪装成进程停止；超过 SLA 又能让执行代理独立落闸。
    activity: Literal["idle", "event"] | None = None
    event_key: str | None = None
    event_phase: str | None = None
    event_started_at: datetime | None = None
    event_timeout_s: float | None = None
    event_timed_out: bool = False
    # Windows execution agent publishes its effective safety posture so a
    # Linux-side preflight cannot report a false green while the agent is
    # still running in shadow mode.  Other heartbeat sources leave these
    # fields unset.
    trading_mode: Literal["disabled", "shadow", "live"] | None = None
    orders_enabled: bool | None = None
    account_protected: bool | None = None
    local_kill_engaged: bool | None = None
    commissioning_lease_active: bool | None = None
    # 行情网关（source=market）发布最近一次全推快照的盘口覆盖（#651）：有效报价中
    # 买一或卖一价 > 0 的比例及对应快照时刻；未统计时为空，不得视为正常。
    order_book_ratio: float | None = Field(default=None, ge=0, le=1)
    order_book_at: datetime | None = None
    # 执行网关（source=agent）上报 QMT 内置执行器状态（#662 计划 03b）。时刻按网关本机时钟，
    # 与 at 同一时钟：读者以 at - executor_heartbeat_at 得执行器心跳年龄。读不到为 None（未知）。
    executor_epoch: str | None = None
    executor_heartbeat_at: datetime | None = None
    executor_started_at: datetime | None = None
    executor_latest_seq: int | None = None
    executor_ring_full: bool | None = None
    # 执行网关所在主机的资源与关注进程（#697）；后台线程每 60 秒采一次，读不到为 None。
    host: HostStatus | None = None


class QuoteRequest(Message):
    """Core-side request for a fresh, read-only QMT market snapshot."""

    request_id: str
    symbols: list[str]
    requested_at: datetime

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.request_id:
            raise ValueError("request_id cannot be empty")
        if not self.symbols:
            raise ValueError("symbols cannot be empty")
        return self


class MarketQuote(BaseModel):
    symbol: str
    at: datetime
    # 网关完成本次按需请求的时间，不是交易所行情事实。调用方用它区分
    # “刚请求到的集合竞价最终快照”和“传输链路里滞留的旧响应”。
    received_at: datetime | None = None
    price: float
    open: float
    high: float
    low: float
    prev_close: float
    volume: int = 0  # shares, cumulative for the session
    amount: float = 0.0
    upper_limit: float | None = None
    lower_limit: float | None = None
    suspended: bool = False
    bid1: float = 0.0
    ask1: float = 0.0
    bid1_volume: int = 0
    ask1_volume: int = 0
    tick_size: float = 0.01

    @model_validator(mode="after")
    def _valid_price(self) -> Self:
        if self.price < 0 or self.volume < 0:
            raise ValueError("quote price and volume must be non-negative")
        return self


class MarketIndexQuote(BaseModel):
    symbol: str
    name: str
    price: float
    change_pct: float
    amount: float = 0.0


class ExchangeCoverage(BaseModel):
    market: Literal["SH", "SZ", "BJ"]
    expected: int
    received: int
    valid: int
    suspended: int
    missing: int
    invalid: int
    other_session: int
    missing_samples: list[str]
    source_at_min: datetime | None
    source_at_max: datetime | None


class MarketCoverage(BaseModel):
    status: Literal["complete", "incomplete", "unknown"]
    universe_source: str | None
    universe_session: date | None
    universe_sha256: str | None
    expected: int | None
    excluded_non_a: int | None
    invalid_identity_count: int | None
    unexpected_count: int | None
    by_market: list[ExchangeCoverage]


class ReturnBin(BaseModel):
    """涨跌幅分布的一档。数值档区间写明开闭；涨停 / 跌停档只计封板证据成立的标的（#675）。"""

    kind: Literal["limit_down", "range", "flat", "limit_up"]
    label: str
    lower: float | None
    upper: float | None
    lower_inclusive: bool
    upper_inclusive: bool
    count: int = Field(ge=0)


class ReturnDistribution(BaseModel):
    """同一次聚合的有效股票按 price/prev_close−1 分档计数；各档合计 = sample_count = valid_stock_count。"""

    sample_count: int = Field(ge=0)
    bins: list[ReturnBin]


class MarketOverviewSnapshot(Message):
    """Atomic market-wide snapshot published by the read-only QMT gateway."""

    session: date
    published_at: datetime
    indices: list[MarketIndexQuote]
    valid_stock_count: int
    advance_count: int
    decline_count: int
    flat_count: int
    limit_up_count: int
    limit_down_count: int
    touched_limit_up_count: int
    broken_board_count: int
    broken_board_rate: float
    market_advance_ratio: float
    market_median_return_1d: float
    market_total_money: float
    # 缺当日直取涨跌停价、未计入涨停类统计的标的数（D-19）
    limit_price_missing_count: int = 0
    # 价在涨/跌停价但两侧盘口量都为 0、无法判定是否封板的标的数（#647）；
    # 旧生产者没有该口径时保持 None。
    limit_up_unknown_count: int | None = None
    limit_down_unknown_count: int | None = None
    # 旧生产者没有绑定覆盖信息时保持None，不能由当前状态补写历史。
    coverage: MarketCoverage | None = None
    # 涨跌幅分布（#675）；旧生产者没有时为 None，读者不得由涨跌家数反推。
    return_distribution: ReturnDistribution | None = None


class MarketSchedule(Message):
    checked_at: datetime
    is_trading_day: bool
    is_open: bool
    next_open_at: datetime | None = None


class QuoteSnapshot(Message):
    request_id: str
    published_at: datetime
    quotes: dict[str, MarketQuote]
    error: str = ""
