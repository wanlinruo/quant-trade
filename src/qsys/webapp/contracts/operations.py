"""运维组三页对外契约（#662 计划 07）。"""

from __future__ import annotations

from datetime import date
from typing import Literal

from qsys.webapp.contracts.base import Contract, Timestamp

OpsState = Literal["ok", "warning", "failed", "running", "fixed", "paused", "unknown", "not_due"]


class OperationsDisabled(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[False] = False


class ServiceCell(Contract):
    day: date
    state: OpsState
    run_id: str | None
    detail: str | None


class ServiceStep(Contract):
    name: str
    state: str
    started_at: Timestamp | None
    finished_at: Timestamp | None
    detail: str
    affects_run: bool


class ServiceRunItem(Contract):
    run_id: str
    service_id: str
    session: date | None
    started_at: Timestamp
    finished_at: Timestamp | None
    state: str
    note: str
    error: str
    steps: list[ServiceStep]


class ServiceDurationPoint(Contract):
    run_id: str
    started_at: Timestamp
    duration_seconds: float


class ServiceRow(Contract):
    id: str
    name: str
    kind: str
    # 执行周期：daily＝交易日；everyday＝含休市日；monthly / monthly_closed＝月度
    cadence: str
    node: str
    schedule: str
    latest_state: OpsState
    latest_at: Timestamp | None
    completion_ratio_30d: float | None
    duration_seconds: float | None
    average_duration_seconds: float | None
    duration_history: list[ServiceDurationPoint]
    recent_runs: list[ServiceRunItem]
    version: str | None
    cells: list[ServiceCell]


class ServicesView(Contract):
    schema_version: Literal[2] = 2
    enabled: Literal[True] = True
    selected_day: date
    days: list[date]
    services: list[ServiceRow]
    runs: list[ServiceRunItem]
    missing: dict[str, str]
    # 交易日历直取事实：只含规范表中存在的日期；缺行不出现，不按星期推算。
    trading_days: dict[date, bool] = {}


class MetricPoint(Contract):
    at: Timestamp
    value: float | None


class DiskInfo(Contract):
    id: str
    label: str
    mount: str
    free_bytes: int | None
    total_bytes: int | None
    fail_below_bytes: int | None
    state: OpsState
    # statvfs (f_blocks - f_bfree) * f_frsize，与 df / storage-report 的已用口径一致（含 root 保留块
    # 之外的全部已分配块）；不能用 total - free 代替（free 是非特权可用量）。旧快照没有此字段时为 null。
    used_bytes: int | None = None


class NodeInfo(Contract):
    id: str
    label: str
    platform: str
    state: OpsState
    cpu: list[MetricPoint]
    memory: list[MetricPoint]
    io: list[MetricPoint]
    disks: list[DiskInfo]


class LinkEvent(Contract):
    at: Timestamp
    state: OpsState
    detail: str


class LinkInfo(Contract):
    id: str
    label: str
    state: OpsState
    last_ok_at: Timestamp | None
    # 序列口径由 series_label 写明（“往返延迟”或“心跳年龄”），单位毫秒；没有序列时为空，不冒充延迟
    latency_ms: list[MetricPoint]
    last_error: str | None
    series_label: str | None = None
    direction: str | None = None          # 如 “Linux → Windows”
    note: str | None = None
    method: str | None = None             # 检查方式
    last_check_at: Timestamp | None = None
    events: list[LinkEvent] = []          # 近 24 小时异常（新在前）


class ProcessInfo(Contract):
    id: str
    label: str
    node_id: str
    state: OpsState
    pid: int | None
    restart_count: int | None
    identity: str | None
    resource_limit: str | None
    last_log: str | None
    memory_bytes: int | None = None       # 当前内存（systemd MemoryCurrent / Windows 工作集）
    started_at: Timestamp | None = None   # 本次启动时刻
    source: str | None = None             # 采集来源说明


class SecurityCheck(Contract):
    id: str
    label: str
    state: OpsState
    mismatches: list[str]
    failed_logins_24h: int | None
    rejected_unauthenticated_24h: int | None


class NodesView(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    captured_at: Timestamp
    ttl_seconds: int
    stale: bool
    nodes: list[NodeInfo]
    links: list[LinkInfo]
    processes: list[ProcessInfo]
    security: list[SecurityCheck]
    missing: dict[str, str]


class ReleaseStep(Contract):
    id: str
    label: str
    state: OpsState
    at: Timestamp | None
    detail: str | None


class ComponentRelease(Contract):
    id: str
    label: str
    current_sha: str | None
    rollback_sha: str | None
    released_at: Timestamp | None
    state: OpsState
    three_way_consistent: bool | None
    workflow_id: str | None
    deployment_id: str | None
    record_id: str | None
    steps: list[ReleaseStep]
    pr_number: int | None = None
    # 白名单 release_root 下保留的 release 目录数（#697）；旧快照没有时为 null
    retained_releases: int | None = None


class ReleaseEvent(Contract):
    id: str
    component_id: str
    at: Timestamp
    sha: str | None
    state: OpsState
    current: bool
    detail: str | None
    run_id: str | None = None
    steps: list[ReleaseStep] = []


class ReleasesView(Contract):
    schema_version: Literal[1] = 1
    enabled: Literal[True] = True
    captured_at: Timestamp
    ttl_seconds: int
    stale: bool
    main_sha: str | None
    consistent_components: int | None
    component_count: int | None
    components: list[ComponentRelease]
    events: list[ReleaseEvent]
    missing: dict[str, str]
    main_sha_at: Timestamp | None = None          # main_sha 的取得时刻（发布 workflow 回执）
    whitelist_consistent: bool | None = None      # 节点白名单与回执中 main 的 component-releases.json 一致
    pending_prune: int | None = None              # 超出“current + 回退目标”的旧 release 目录数
