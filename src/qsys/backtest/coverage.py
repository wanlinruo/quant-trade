"""回测分钟行情需求静态探测与覆盖边界校验（Web 预检与 Worker 最终门禁共用，#731）。"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Set as AbstractSet
from dataclasses import dataclass
from datetime import date, datetime
import threading
import time
from typing import Any

from qsys.backtest.modes import MINUTES
from qsys.core.calendar import AShareCalendar, TradingCalendar
from qsys.data.cutover import CutoverConfig, CutoverMarketData
from qsys.data.query import WarehouseQuery
from qsys.strategy.parameters import parameter_specs


_ALWAYS_CHECKPOINT_IMPORTS: dict[str, frozenset[str]] = {
    "qsys.strategy.structural.strategy": frozenset({"StructuralStrategy"}),
    "qsys.strategy.structural_etf_overlay": frozenset({"StructuralEtfOverlayStrategy"}),
}
_PARAM_CHECKPOINT_IMPORTS: dict[str, tuple[str, str, frozenset[str]]] = {
    # module -> (class_name, param_name, non_checkpoint_values)
    "qsys.strategy.ai_limit_up_continuation": (
        "AiLimitUpContinuationStrategy",
        "exit_policy",
        frozenset({"next_open"}),
    ),
}


@dataclass(frozen=True, slots=True)
class MinuteRequirement:
    """单次回测请求对分钟行情的显式依赖拆分。"""

    checkpoint_required: bool
    entry_minute_required: bool
    dynamic_param: str | None = None
    non_checkpoint_values: tuple[str, ...] = ()
    entry_label: str = "09:31"

    @property
    def requires_minute(self) -> bool:
        return self.checkpoint_required or self.entry_minute_required

    def reason_label(self) -> str:
        if self.checkpoint_required and self.entry_minute_required:
            return f"策略声明了盘中检查点且选择了连续竞价入场（{self.entry_label} 分钟线）"
        if self.checkpoint_required:
            return "策略声明了盘中检查点"
        if self.entry_minute_required:
            return f"选择了连续竞价入场（{self.entry_label} 分钟线）"
        return "策略需要分钟行情"


def _has_schedule_checkpoint_call(tree: ast.AST) -> bool:
    """检查源码中是否显式调用 `*.schedule.checkpoint(...)`。"""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "checkpoint"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "schedule"
        ):
            return True
    return False


def _attribute_chain(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        parts.reverse()
        return parts
    return None


def _imported_symbols(tree: ast.Module) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    module_aliases: dict[str, str] = {}
    imported_modules: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                found.add((node.module, alias.name))
                local_name = alias.asname or alias.name
                module_aliases[local_name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name)
                if alias.asname:
                    module_aliases[alias.asname] = alias.name

    if module_aliases or imported_modules:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Attribute):
                continue
            chain = _attribute_chain(node)
            if not chain or len(chain) < 2:
                continue
            if len(chain) == 2 and chain[0] in module_aliases:
                found.add((module_aliases[chain[0]], chain[1]))
            else:
                mod_path = ".".join(chain[:-1])
                if mod_path in imported_modules:
                    found.add((mod_path, chain[-1]))

    return found


def inspect_backtest_minute_requirement(
    source: str,
    *,
    params: Mapping[str, object] | None = None,
    entry_fill: str = "open",
) -> MinuteRequirement:
    """纯 AST 静态探测策略与入场口径是否依赖分钟行情，绝不执行策略源码。"""
    entry_minute_required = entry_fill in MINUTES
    entry_label = MINUTES[entry_fill].strftime("%H:%M") if entry_minute_required else "09:31"
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return MinuteRequirement(
            checkpoint_required=False,
            entry_minute_required=entry_minute_required, entry_label=entry_label,
        )

    if _has_schedule_checkpoint_call(tree):
        return MinuteRequirement(
            checkpoint_required=True,
            entry_minute_required=entry_minute_required, entry_label=entry_label,
        )

    imported = _imported_symbols(tree)
    for mod, names in _ALWAYS_CHECKPOINT_IMPORTS.items():
        if (mod, "*") in imported or any((mod, name) in imported for name in names):
            return MinuteRequirement(
                checkpoint_required=True,
                entry_minute_required=entry_minute_required, entry_label=entry_label,
            )

    for mod, (cls_name, param_name, non_cp_values) in _PARAM_CHECKPOINT_IMPORTS.items():
        if (mod, cls_name) in imported or (mod, "*") in imported:
            effective_val: object = None
            if params is not None and param_name in params:
                effective_val = params[param_name]
            else:
                try:
                    specs = parameter_specs(source)
                    for spec in specs:
                        if spec.name == param_name:
                            effective_val = spec.default
                            break
                except (SyntaxError, ValueError):
                    effective_val = None
            cp_req = str(effective_val) not in non_cp_values if effective_val is not None else True
            return MinuteRequirement(
                checkpoint_required=cp_req,
                entry_minute_required=entry_minute_required, entry_label=entry_label,
                dynamic_param=param_name,
                non_checkpoint_values=tuple(sorted(non_cp_values)),
            )

    return MinuteRequirement(
        checkpoint_required=False,
        entry_minute_required=entry_minute_required, entry_label=entry_label,
    )


def _as_date(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


def validate_minute_coverage(
    start: date,
    end: date,
    bounds: tuple[date, date] | None,
    *,
    calendar: TradingCalendar | None = None,
    covered_days: AbstractSet[date] | None = None,
    reason: str = "策略声明了盘中检查点",
) -> None:
    """统一校验回测区间是否被当前分钟行情覆盖（支持按交易日历逐日核验，#731/#875）。"""
    sessions: list[date] | None = None
    req_start, req_end = start, end
    if calendar is not None:
        sessions = list(calendar.sessions_in_range(start, end))
        if not sessions:
            raise ValueError("所选区间没有可用交易日数据")
        req_start, req_end = sessions[0], sessions[-1]

    if (
        bounds is None
        or bounds[0] is None
        or bounds[1] is None
        or (covered_days is not None and not covered_days)
    ):
        raise ValueError(f"{reason}，但仓库没有分钟行情")
    first_day, last_day = _as_date(bounds[0]), _as_date(bounds[1])
    if covered_days is not None:
        cov_first, cov_last = min(covered_days), max(covered_days)
        if (first_day, last_day) != (cov_first, cov_last):
            raise ValueError("分钟行情边界与逐日覆盖集合不一致")
    if req_start < first_day or req_end > last_day:
        raise ValueError(
            f"分钟行情仅覆盖 {first_day} ~ {last_day}（当前最大可回测交易日为 {last_day}），"
            "不能精确回测所选区间"
        )
    if covered_days is not None:
        if calendar is None or sessions is None:
            raise ValueError("交易日历不可用，无法逐日校验分钟行情覆盖")
        missing = [d for d in sessions if d not in covered_days]
        if missing:
            preview = "、".join(str(d) for d in missing[:5])
            if len(missing) > 5:
                preview += f" 等 {len(missing)} 个交易日"
            raise ValueError(
                f"所选区间内缺失 {len(missing)} 个交易日的分钟行情（{preview}），"
                "不能精确回测所选区间"
            )


MinuteCoverageSnapshot = tuple[
    tuple[date, date] | None,
    TradingCalendar | None,
    frozenset[date],
]


class CachedMinuteCoverageProvider:
    """线程安全短 TTL 缓存的分钟覆盖与交易日历读取器（singleflight，绝不缓存异常）。"""

    def __init__(
        self,
        query: WarehouseQuery,
        *,
        ttl_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        cutover_config: CutoverConfig | None = None,
    ) -> None:
        self._query = query
        self._ttl = max(0.0, float(ttl_seconds))
        self._clock = clock
        self._cutover_config = cutover_config
        self._lock = threading.Lock()
        self._cached_at: float | None = None
        self._cached: MinuteCoverageSnapshot | None = None

    def _load(self) -> MinuteCoverageSnapshot:
        cfg = self._cutover_config or CutoverConfig.from_env()
        market = CutoverMarketData(self._query, cfg)
        covered_days = market.intraday_days()
        bounds = (min(covered_days), max(covered_days)) if covered_days else None
        cal_df = self._query.trading_calendar(date(1990, 1, 1), date(2100, 12, 31), open_only=True)
        cal = AShareCalendar(cal_df["dt"].to_list()) if cal_df.height else None
        return bounds, cal, covered_days

    def snapshot(self) -> MinuteCoverageSnapshot:
        with self._lock:
            now = self._clock()
            if (
                self._cached is not None
                and self._cached_at is not None
                and (now - self._cached_at) < self._ttl
            ):
                return self._cached
            # 读取异常绝不缓存，原样上抛由路由映射 503；锁内加载避免 TTL 过期并发重扫。
            value = self._load()
            self._cached = value
            self._cached_at = self._clock()
            return value
