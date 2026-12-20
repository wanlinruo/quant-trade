"""公开事件快照。日期精度与采集时刻分存。"""
from datetime import date
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

Symbol = Annotated[str, Field(pattern=r"^[0-9]{6}\.(SH|SZ|BJ)$")]
Fingerprint = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False,
                              json_schema_serialization_defaults_required=True)


class EventGroup(Record):
    symbol: Symbol
    kind: str
    stage: str
    action: date | None
    period: str | None
    count: int
    fingerprint: Fingerprint


class EventBatch(Record):
    source: Literal["stk_holdertrade", "share_float", "repurchase", "forecast", "express"]
    label: str
    announced: date
    error: str | None
    received: AwareDatetime | None
    changed: AwareDatetime | None
    revision: int
    fingerprint: Fingerprint | None
    rejected: int
    items: list[EventGroup]
