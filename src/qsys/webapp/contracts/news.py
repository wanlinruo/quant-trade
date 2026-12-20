"""只读资讯契约。撤稿不返回原始内容。"""
from datetime import date
from typing import Literal

from qsys.data.news.models import Article, Channel
from qsys.webapp.contracts.base import Contract, Timestamp


class NewsHealth(Contract):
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
