"""只读资讯契约。撤稿不返回原始内容。"""
from datetime import date
from typing import Literal

from qsys.data.news.models import Article, Channel
from qsys.webapp.contracts.base import Contract, Timestamp


class NewsStats(Contract):
    cycles: int
    completed: int
    succeeded: int
    retries: int
    added: int
    duplicates: int
    median_cycle_ms: float | None


class NewsHealth(Contract):
    seven_days: NewsStats | None = None
    channel: Channel
    attempted: Timestamp
    success: Timestamp | None
    state: Literal["ok", "error", "stale"]


class NewsEdition(Contract):
    source: str
    channel: Channel
    revision: int
    raw_time: str | None
    first_received: Timestamp
    received: Timestamp
    available: Timestamp
    article: Article | None


class NewsView(Contract):
    schema_version: Literal[1] = 1
    day: date | None
    as_of: Timestamp
    items: list[NewsEdition]
    calendar: list[NewsEdition]
    health: list[NewsHealth]
    truncated: bool


class NewsUnavailable(Contract):
    schema_version: Literal[1] = 1
    reason: str
