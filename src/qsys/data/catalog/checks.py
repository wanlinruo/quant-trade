"""验证规则的注册表与 runner。

三条硬纪律：规则崩溃也写失败行；checked_rows=0 不算通过；只有规则与指标
共同登记同一已知缺陷时才把失败降为 warning。
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path

import polars as pl
import pyarrow as pa
import structlog

from qsys.data import schema
from qsys.data.catalog import REGISTRY
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse

log = structlog.get_logger(__name__)
_ARTIFACTS = Path("artifacts/metric_checks")


class Category(StrEnum):
    TRUTHFULNESS = "truthfulness"
    COMPLETENESS = "completeness"
    VALIDITY = "validity"


class Scope(StrEnum):
    INCREMENTAL = "incremental"
    FULL = "full"


@dataclass(frozen=True, slots=True)
class CheckContext:
    query: WarehouseQuery
    warehouse: Warehouse
    start: date
    end: date
    cache: dict[str, pl.DataFrame] = field(default_factory=dict, compare=False)


@dataclass(frozen=True, slots=True)
class CheckResult:
    violations: int
    checked_rows: int
    detail: str = ""
    sample: pl.DataFrame | None = None
    applicable: bool = True
    # 一条规则可以覆盖多个指标。默认它们同判——单一关注点的规则本就如此。
    # 但像 B4.arrival 这样一条规则管好几张表的，必须说清楚是谁坏了：
    # 否则 live_recon 的问题会把 auction_ticks、instruments 一起标成失败，
    # 页面上看就像三个数据源同时出事（2026-09-30 维护者截图指出）。
    failed_metrics: tuple[str, ...] | None = None
    # 按资产契约回看更长历史的规则须记录实际核验起点。
    scope_start: date | None = None


@dataclass(frozen=True, slots=True)
class Check:
    id: str
    category: Category
    scope: Scope
    metrics: tuple[str, ...]
    known_issues: tuple[str, ...]
    description: str
    run: Callable[[CheckContext], CheckResult]
    # 比较的字段全部是同一上游的直取原值且原样保存：违规即上游自相矛盾，不是本系统故障。
    # 只记警告并标注上游；规则自身崩溃或分母为 0 仍按阻断（维护者 2026-11-14 裁决，#653）。
    upstream_self_consistency: bool = False


# 上游自相矛盾的 known_issue 标记；服务检查与页面据此与系统故障区分。
UPSTREAM_INCONSISTENCY = "上游数据自相矛盾"


CHECKS: dict[str, Check] = {}


def register(check: Check) -> Check:
    if check.id in CHECKS:
        raise ValueError(f"重复的规则 id：{check.id}")
    if not check.metrics:
        raise ValueError(f"{check.id} 没有声明覆盖指标")
    unknown = [metric for metric in check.metrics if metric not in REGISTRY]
    if unknown:
        raise ValueError(f"{check.id} 声称覆盖未登记的指标：{unknown}")
    CHECKS[check.id] = check
    return check


def _severity_and_issue(
    check: Check, metric_id: str, passed: bool
) -> tuple[str, str | None]:
    if passed:
        return "warning", None
    registered = set(REGISTRY[metric_id].known_issues)
    matches = sorted(set(check.known_issues) & registered)
    return ("warning", matches[0]) if matches else ("blocking", None)


def run_checks(
    ctx: CheckContext,
    run_id: str,
    now: datetime,
    *,
    scope: Scope | None = None,
    only: Sequence[Check] | None = None,
    artifacts: Path | None = None,
) -> pl.DataFrame:
    """执行规则并返回严格符合 METRIC_CHECKS 的 DataFrame，尚不落盘。"""
    selected = list(only) if only is not None else [
        check for check in CHECKS.values()
        if scope is None or check.scope is scope
    ]
    # Cache only small derived check results within this immutable batch.
    # A subsequent run must observe new inputs even when the caller reuses ctx.
    ctx = replace(ctx, cache={})
    root = Path(artifacts) if artifacts is not None else _ARTIFACTS
    rows: list[dict[str, object]] = []

    for check in selected:
        sample_path: str | None = None
        # 只有规则真正执行、分母大于 0 且发现违规时，才可降为上游警告。
        upstream_violation = False
        try:
            result = check.run(ctx)
        except Exception as exc:  # 闸门自身失效也必须可见
            log.warning("check.crashed", check=check.id, error=str(exc))
            result = CheckResult(
                violations=0,
                checked_rows=0,
                detail=f"runner error: {type(exc).__name__}: {exc}",
            )
            passed = False
        else:
            if not result.applicable:
                passed = True
                result = CheckResult(
                    result.violations,
                    result.checked_rows,
                    (result.detail + " | " if result.detail else "") + "本次范围不适用",
                    result.sample,
                    applicable=False,
                )
            elif result.checked_rows <= 0:
                passed = False
                result = CheckResult(
                    result.violations,
                    result.checked_rows,
                    (result.detail + " | " if result.detail else "")
                    + "没有可检查的行（分母为 0，不算通过）",
                    result.sample,
                )
            else:
                passed = result.violations == 0
                upstream_violation = check.upstream_self_consistency and not passed

        if result.sample is not None and result.sample.height:
            path = root / run_id / f"{check.id}.parquet"
            path.parent.mkdir(parents=True, exist_ok=True)
            result.sample.write_parquet(path)
            sample_path = str(path)

        for metric_id in check.metrics:
            # 规则指名了责任方时，没被点到的指标不连坐
            implicated = (
                result.failed_metrics is None or metric_id in result.failed_metrics
            )
            metric_passed = passed or not implicated
            severity, issue = _severity_and_issue(check, metric_id, metric_passed)
            if severity == "blocking" and upstream_violation:
                severity, issue = "warning", UPSTREAM_INCONSISTENCY
            rows.append({
                "run_id": run_id,
                "checked_at": now,
                "metric_id": metric_id,
                "check_id": check.id,
                "category": check.category.value,
                "scope_start": result.scope_start or ctx.start,
                "scope_end": ctx.end,
                "passed": metric_passed,
                "severity": severity,
                "known_issue": issue,
                "violations": result.violations if implicated else 0,
                "checked_rows": result.checked_rows,
                "detail": result.detail if implicated else
                          f"本指标无违规；同规则的其它指标未通过（{check.id}）",
                "sample_path": sample_path,
            })

    if not rows:
        return pl.from_arrow(schema.METRIC_CHECKS.empty_table())
    return pl.from_arrow(
        pa.Table.from_pylist(rows, schema=schema.METRIC_CHECKS)
    )


def write_results(warehouse: Warehouse, frame: pl.DataFrame) -> int:
    """按 checked_at 年份纯追加；同一指标/规则的历史结果不覆盖。"""
    if frame.height == 0:
        return 0
    query = WarehouseQuery(warehouse)
    written = 0
    years = sorted(set(frame["checked_at"].dt.year().to_list()))
    for year in years:
        chunk = frame.filter(pl.col("checked_at").dt.year() == year)
        existing = query.metric_checks().filter(
            pl.col("checked_at").dt.year() == year
        )
        merged = pl.concat([existing, chunk], how="vertical")
        warehouse.write(
            "metric_checks",
            merged.select(schema.METRIC_CHECKS.names)
            .to_arrow().cast(schema.METRIC_CHECKS),
            year=year,
        )
        written += chunk.height
    return written


def load_builtin_checks() -> None:
    """显式加载内建规则，避免注册表依赖 pytest 的文件收集顺序。"""
    for module in (
        "qsys.data.catalog.rules_truth",
        "qsys.data.catalog.rules_recompute",
        "qsys.data.catalog.rules_complete",
        "qsys.data.catalog.rules_valid",
        "qsys.data.catalog.rules_paid_minute",
        "qsys.data.catalog.rules_canonical_minute",
        "qsys.data.catalog.rules_contract",
    ):
        importlib.import_module(module)


load_builtin_checks()
