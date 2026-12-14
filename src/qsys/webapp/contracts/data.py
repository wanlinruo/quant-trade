"""数据组对外契约：数据资产、指标字典、数据质量（#662 R4，设计文档 §8.13）。

只输出代码与目录登记的事实；状态、维度、域、指标状态等的中文名由前端映射。
灰（gray）表示缺证据，不当正常。
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import JsonValue

from qsys.webapp.contracts.base import Contract, Timestamp

Health = Literal["red", "yellow", "green", "gray"]
Dimension = Literal["freshness", "completeness", "structure", "validity", "lineage"]
ImpactTier = Literal["live", "paper", "research", "other"]


class DataDisabled(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[False] = False


class DomainRef(Contract):
    code: str  # DataDomain 值；未归类为 "unclassified"
    unclassified_reason: str | None


class SourceRef(Contract):
    kind: Literal["source", "table", "note"]
    id: str
    provider: str | None
    api: str | None
    status: Literal["active", "frozen", "dead"] | None


class Coverage(Contract):
    rows: int
    symbols: int
    first_dt: Timestamp | date | None
    last_dt: Timestamp | date | None
    measured_at: Timestamp | None


class DataTableRow(Contract):
    id: str
    name: str
    layer: str
    domain: DomainRef
    status: Health
    purpose: str
    grain: str
    coverage: Coverage | None
    # pending/failed 时 coverage 可能是上次的结果；none 表示没有统计且不在刷新中
    coverage_state: Literal["ready", "pending", "failed", "none"]
    # 契约元数据是否声明了时间列（静态/映射表为 False，避免把无日期列误判为缺端，#859）
    has_time_column: bool | None = None


class DataTableList(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    rows: list[DataTableRow]


class DatasetContract(Contract):
    id: str
    name: str
    purpose: str
    layer: str
    role: str
    status: str
    grain: str
    primary_key: list[str]
    time_columns: list[str]
    partition_keys: list[str]
    sort_keys: list[str]
    schema_id: str | None
    schema_version: int  # 数据集自身的 schema 版本
    compatibility: str
    builder: str
    update_mode: str
    finalized_at: str
    lifecycle: str
    sources: list[str]
    consumers: list[str]
    health_policy: str | None
    domain: DomainRef
    physical: bool


class DependencyInfo(Contract):
    upstream: str
    downstream: str
    kind: str
    join_keys: list[tuple[str, str]]
    cardinality: str
    requirement: str
    allowed_lag: str
    metrics: list[str]
    health_policy: str | None
    note: str


class HealthReasonInfo(Contract):
    code: str
    message: str
    dimension: Dimension | None
    check_id: str | None


class FieldInfo(Contract):
    name: str
    type: str
    meaning: str | None


class DataTableDetail(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    row: DataTableRow
    contract: DatasetContract
    sources: list[SourceRef]
    root_sources: list[SourceRef]
    dimensions: dict[Dimension, Health]
    reasons: list[HealthReasonInfo]
    evidence: list[dict[str, JsonValue]]
    upstream: list[DependencyInfo]
    downstream: list[DependencyInfo]
    fields: list[FieldInfo]
    rules: list[str]


class TableSample(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    available: bool
    reason: Literal["ok", "logical_view", "no_file", "empty_file", "read_failed"]
    file: str | None
    row_group: int | None
    columns: list[str]
    rows: list[dict[str, JsonValue]]
    limit: int


class OverviewTable(Contract):
    id: str
    name: str
    layer: str
    domain: DomainRef
    status: Health
    dimensions: dict[Dimension, Health]
    # #852：显式影响层级、缺证维度、直接下游与最近证据时刻（逐维日期见表详情）
    impact_tier: ImpactTier = "other"
    missing_dimensions: list[Dimension] = []
    downstream_direct: list[str] = []
    latest_evidence_at: Timestamp | None = None


class DomainSummary(Contract):
    domain: DomainRef
    tables: int
    sources: int
    status_counts: dict[Health, int]


class LineageNode(Contract):
    id: str
    label: str
    kind: str
    ref: str | None
    status: Health | None


class LineageEdge(Contract):
    source: str
    target: str


class Lineage(Contract):
    nodes: list[LineageNode]
    edges: list[LineageEdge]


class DataOverview(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    tables: list[OverviewTable]
    domains: list[DomainSummary]
    lineage: Lineage
    # 已登记的质检规则数（字段级 CHECKS + 表/关系级规则）；只在历史结果里出现的不计
    rule_count: int


# ---- 指标字典 ----
MetricStatus = Literal["failed", "unknown", "uncovered", "unverified", "known_issue", "ok"]


class DirectLineage(Contract):
    source_id: str
    provider: str | None
    api: str | None
    field: str
    multiplier: float


class MetricRow(Contract):
    id: str
    dataset: str
    column: str
    kind: str
    validity: str
    meaning: str | None  # 含义未登记为 None
    direct: DirectLineage | None  # 直取指标的接口与字段；派生指标为 None
    roots: list[str]  # 递归追溯到的根源接口
    status: MetricStatus
    issues: list[str]
    last_checked_at: Timestamp | None = None


class CatalogSummary(Contract):
    total: int
    by_kind: dict[str, int]
    covered: int
    pending: int
    # #852：严格互斥完备的 6 状态计数（passed + failed + known_issue + unverified + uncovered + unknown == total）
    passed: int = 0
    failed: int = 0
    known_issue: int = 0
    unverified: int = 0
    uncovered: int = 0
    unknown: int = 0
    latest_run: Timestamp | None


class MetricList(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    summary: CatalogSummary
    rows: list[MetricRow]
    datasets: list[str]
    kinds: list[str]


class MetricCheckRow(Contract):
    run_id: str
    checked_at: Timestamp | None
    metric_id: str
    check_id: str
    category: str | None
    scope_start: date | None
    scope_end: date | None
    passed: bool | None
    severity: str | None
    known_issue: str | None
    violations: int | None
    checked_rows: int | None
    detail: str | None
    sample_file: str | None  # "<run_id>/<check_id>.parquet"，可经质检样本接口下载


class MetricEvidence(Contract):
    metric_id: str
    symbol: str | None
    dt: date | None
    our_value: str | None
    reference_value: str | None
    reference_source: str | None
    verdict: str | None
    checked_by: str | None
    checked_at: Timestamp | None
    note: str | None


class MetricDetail(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    row: MetricRow
    upstream: list[str]
    downstream: list[str]
    ext_consumers: list[str]
    formula: str | None
    params: dict[str, JsonValue]
    checks: list[MetricCheckRow]
    history: list[MetricCheckRow]
    evidence: list[MetricEvidence]


# ---- 数据质量 ----
RuleStatus = Literal["blocking", "warning", "unknown", "passed"]


class FieldCounts(Contract):
    total: int
    passed: int
    blocking: int
    warning: int


class QualityRun(Contract):
    run_id: str
    checked_at: Timestamp | None
    fields: FieldCounts | None  # 该 run 没有字段级记录时为 None，不填全 0（#852）
    tables: dict[Health, int] | None  # 该 run 没有表级记录时为 None，不当 0
    relations: dict[Health, int] | None = None  # 该 run 全量关系级记录；无记录为 None
    relations_required: dict[Health, int] | None = None  # 该 run 必需关系（required=True）记录；无记录为 None


class WarningSample(Contract):
    metric_id: str
    check_id: str
    detail: str | None
    known_issue: str | None


class WarningSource(Contract):
    key: Literal["upstream", "registered", "unclassified"]
    issue: str | None
    count: int
    samples: list[WarningSample]


class RuleRow(Contract):
    id: str
    name: str
    category: str
    scope: str
    known_issues: list[str]
    upstream_self_consistency: bool
    latest_status: RuleStatus


class QualitySummary(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    runs: list[QualityRun]
    warning_sources: list[WarningSource]
    rules: list[RuleRow]


class RuleResult(Contract):
    """字段级 / 表级 / 关系级质检记录的并集；不适用的字段为 None。"""

    run_id: str | None
    checked_at: Timestamp | None
    metric_id: str | None
    dataset_id: str | None
    upstream: str | None
    downstream: str | None
    check_id: str
    category: str | None
    dimension: str | None
    scope_start: date | None
    scope_end: date | None
    passed: bool | None
    severity: str | None
    known_issue: str | None
    status: str | None
    evidence_at: Timestamp | None
    expires_at: Timestamp | None
    required: bool | None
    violations: int | None
    checked_rows: int | None
    upstream_rows: int | None
    downstream_rows: int | None
    matched_rows: int | None
    orphan_rows: int | None
    detail: str | None
    input_version: str | None
    sample_file: str | None


class RuleDetail(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    id: str
    name: str
    category: str
    condition: str
    limitation: str
    implementation: str
    targets: list[str]
    latest: list[RuleResult]
    history: list[RuleResult]


# ---- 数据到达（#709 B4a）：服务登记表 + ServiceRun 纯派生 ----
class TableArrival(Contract):
    table: str
    services: list[str]
    arrived_at: Timestamp | None
    by: str | None
    due_at: Timestamp | None
    state: Literal["arrived", "pending", "overdue"]
    # #852：区分任务未成功、监测缺证、目标服务运行记录缺失，不凭无关服务或 last_dt 臆断断供
    reason: Literal["arrived", "pending", "task_failed", "monitoring_missing", "evidence_missing"] | None = None


class DataArrival(Contract):
    schema_version: Literal[1] = 1
    available: bool
    message: str
    session: date | None
    expected: int
    arrived: int
    latest: TableArrival | None
    tables: list[TableArrival]
