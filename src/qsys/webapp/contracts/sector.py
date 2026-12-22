"""#881 板块复盘。正式定版与研究快照使用独立状态。"""

from datetime import date
from typing import Literal

from qsys.webapp.contracts.base import Contract, Timestamp


class SectorValue(Contract):
    value: int | float
    rank: int


class SectorMissing(Contract):
    value: None = None
    rank: None = None
    missing: str


class SectorMetrics(Contract):
    up: SectorValue | SectorMissing
    broken: SectorValue | SectorMissing
    highest: SectorValue | SectorMissing
    advance: SectorValue | SectorMissing
    change: SectorValue | SectorMissing


class SectorLeaders(Contract):
    symbols: list[str]
    missing: str | None


class SectorPoint(Contract):
    day: date
    ratio: float | None
    available: Literal[True] = True


class SectorRotation(Contract):
    common: int
    risingBoth: int
    turnedUp: int
    lostAdvance: int


class SectorConcept(Contract):
    rotation: SectorRotation | None
    code: str
    name: str
    members: int
    valid: int
    excluded: int
    missing: int
    advancing: int
    comparable: int | None
    metrics: SectorMetrics
    history: list[SectorPoint]
    earliest: SectorLeaders
    highest: SectorLeaders
    largest: SectorLeaders


class SectorStock(Contract):
    symbol: str
    name: str | None
    kind: Literal["U", "Z"] | None
    firstSeal: str | None
    height: int | None
    opens: int | None
    amount: float | None
    concepts: list[str]


class SectorSummary(Contract):
    withUp: int | None
    majority: int
    advancing: int
    valid: int
    ratio: float | None
    up: int
    broken: int


class SectorReviewData(Contract):
    day: date
    version: str
    headline: str
    summary: SectorSummary
    concepts: list[SectorConcept]
    stocks: list[SectorStock]
    reconciled_at: Timestamp
    reviewed_at: Timestamp | None
    checked_at: Timestamp
    differences: int


class SectorResearch(Contract):
    schema_version: Literal[1] = 1
    scope: Literal["research"] = "research"
    day: date
    version: str
    review: SectorReviewData


class SectorReviewed(Contract):
    # v1 客户端只能说明同步凭据，必须拒绝这类独立复核的历史材料。
    schema_version: Literal[2] = 2
    scope: Literal["research"] = "research"
    basis: Literal["suspension_review"] = "suspension_review"
    excluded_symbol: str
    day: date
    version: str
    review: SectorReviewData


class SectorOfficial(Contract):
    schema_version: Literal[1] = 1
    scope: Literal["official"] = "official"
    day: date
    version: str
    review: SectorReviewData
    published_at: Timestamp
    snapshot_sha256: str


class SectorUnavailable(Contract):
    schema_version: Literal[1] = 1
    scope: Literal["unavailable"] = "unavailable"
    reason: str


class SectorHistory(Contract):
    schema_version: Literal[2] = 2
    requested: str
    days: list[date]
    selected_day: date
    result: SectorResearch | SectorReviewed | SectorOfficial | SectorUnavailable
