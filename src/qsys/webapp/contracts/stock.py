"""#882 按所选交易日事后研究。价格为原始元、量为手、金额为元、涨幅与换手为百分数。"""
from datetime import date
from typing import Literal

from pydantic import ConfigDict

from qsys.data.events.moves import EventWatch
from qsys.webapp.contracts.base import Contract, Timestamp


class StockUnavailable(Contract):
    scope: Literal["unavailable"] = "unavailable"
    reason: str


class StockMatch(Contract):
    symbol: str
    name: str


class StockLookup(Contract):
    scope: Literal["matches"] = "matches"
    day: date
    expires: Timestamp
    items: list[StockMatch]


class StockDay(Contract):
    model_config = ConfigDict(allow_inf_nan=False)
    dt: date
    open: float
    high: float
    low: float
    close: float
    factor: float | None
    amount: float
    volume: float
    pre_close: float | None
    pct_change: float | None
    turnover_ratio: float | None
    market_cap: float | None
    pe_ttm: float | None
    pb: float | None


class StockPeer(Contract):
    model_config = ConfigDict(allow_inf_nan=False)
    symbol: str
    name: str
    change: float
    concepts: list[str]


class StockTopic(Contract):
    code: str
    name: str
    valid: int
    advancing: int
    up: int | None
    broken: int | None
    rank: int | None


class StockLimit(Contract):
    kind: Literal["U", "Z"]
    first: str | None
    height: int | None
    opens: int | None


class StockResearch(Contract):
    model_config = ConfigDict(allow_inf_nan=False)
    schema_version: Literal[1] = 1
    scope: Literal["close"] = "close"
    symbol: str
    day: date
    name: str | None
    checked: Timestamp
    status: str
    version: str | None = None
    daily: StockDay | None = None
    candles: list[StockDay] = []
    minutes: list[tuple[str, float, float]] = []
    amount_diff: float | None = None
    volume_diff: float | None = None
    flow: float | None = None
    buckets: list[float | None] = []
    limit: StockLimit | None = None
    topics: list[StockTopic] = []
    total: int | None = None
    peers: list[StockPeer] = []
    news: list[tuple[str, str]] = []
    disclosures: list[tuple[date, str, str]] = []
    watch: EventWatch | None = None
    missing: dict[str, str] = {}
