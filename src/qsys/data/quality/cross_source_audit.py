"""#962 跨源行情时点、午间边界与复权缺口只读核验原语。

纯确定性数据质量核验逻辑：不修改生产数据、不放宽质量阈值、不变更交易参数。
所有不确定、语义未知、跨日、时区不符、重复冲突或非有限输入均 fail-closed
显式隔离或标记不可用，禁止自动平移、丢弃或猜测填充。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import math
from typing import Literal

_SHANGHAI_OFFSET = timedelta(hours=8)

# 5 分钟结束时间标签基准：09:35..11:30（24 根）+ 13:05..15:00（24 根）= 48 根
FIVE_MIN_END_GRID: tuple[time, ...] = tuple(
    [
        time(h, m)
        for h in (9, 10, 11)
        for m in range(0, 60, 5)
        if time(9, 35) <= time(h, m) <= time(11, 30)
    ]
    + [
        time(h, m)
        for h in (13, 14, 15)
        for m in range(0, 60, 5)
        if time(13, 5) <= time(h, m) <= time(15, 0)
    ]
)

# 5 分钟起始时间标签基准：09:30..11:25（24 根）+ 13:00..14:55（24 根）= 48 根
FIVE_MIN_START_GRID: tuple[time, ...] = tuple(
    [
        time(h, m)
        for h in (9, 10, 11)
        for m in range(0, 60, 5)
        if time(9, 30) <= time(h, m) <= time(11, 25)
    ]
    + [
        time(h, m)
        for h in (13, 14)
        for m in range(0, 60, 5)
        if time(13, 0) <= time(h, m) <= time(14, 55)
    ]
)


# ---------------------------------------------------------------------------
# 1. 产物日期与可用时间
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FieldFreshness:
    name: str
    effective_day: date | None
    requires_target_close: bool
    available: bool
    reason: str | None


@dataclass(frozen=True, slots=True)
class ArtifactFreshnessReport:
    task_status: str
    target_day: date
    last_valid_close_day: date | None
    consumer_ready: bool
    fields: tuple[FieldFreshness, ...]

    def field(self, name: str) -> FieldFreshness:
        for item in self.fields:
            if item.name == name:
                return item
        raise KeyError(name)


def assess_artifact_freshness(
    *,
    task_status: str,
    target_day: date,
    last_valid_close_day: date | None,
    field_effective_days: Mapping[str, date | None],
    close_dependent_fields: Sequence[str],
) -> ArtifactFreshnessReport:
    """区分任务退出状态、估值目标日与各字段最新有效日。

    - 空字段清单 fail-closed 拒绝，防止空契约恒为 ready。
    - 即使任务退出成功，只要最后有效收盘停在 T-1，依赖当日收盘的字段必须标为不可用；
      独立有效字段（有效日 == target_day）仍可单独展示。
    - 未来生效日（> target_day）显式拒绝，防止 T+1 数据泄漏进 T 日固定时点估值。
    """
    if not field_effective_days:
        raise ValueError("field_effective_days must not be empty")
    dependent = set(close_dependent_fields)
    unknown = dependent - set(field_effective_days)
    if unknown:
        raise ValueError(f"unknown close-dependent fields: {sorted(unknown)}")

    results: list[FieldFreshness] = []
    for name, eff_day in field_effective_days.items():
        needs_close = name in dependent
        if eff_day is None:
            results.append(FieldFreshness(name, None, needs_close, False, "missing_effective_day"))
        elif eff_day > target_day:
            results.append(
                FieldFreshness(
                    name,
                    eff_day,
                    needs_close,
                    False,
                    f"future_field_after_target:effective={eff_day}>target={target_day}",
                )
            )
        elif needs_close and (last_valid_close_day is None or last_valid_close_day < target_day):
            results.append(
                FieldFreshness(
                    name,
                    eff_day,
                    True,
                    False,
                    f"stale_close:last_valid_close={last_valid_close_day}<target={target_day}",
                )
            )
        elif needs_close and last_valid_close_day > target_day:
            results.append(
                FieldFreshness(
                    name,
                    eff_day,
                    True,
                    False,
                    f"future_close_after_target:last_valid_close={last_valid_close_day}>target={target_day}",
                )
            )
        elif eff_day < target_day:
            results.append(
                FieldFreshness(
                    name,
                    eff_day,
                    needs_close,
                    False,
                    f"stale_field:effective={eff_day}<target={target_day}",
                )
            )
        else:
            results.append(FieldFreshness(name, eff_day, needs_close, True, None))

    future_close_global = last_valid_close_day is not None and last_valid_close_day > target_day
    consumer_ready = (
        task_status == "succeeded"
        and not future_close_global
        and all(r.available for r in results)
    )
    return ArtifactFreshnessReport(
        task_status=task_status,
        target_day=target_day,
        last_valid_close_day=last_valid_close_day,
        consumer_ready=consumer_ready,
        fields=tuple(results),
    )


@dataclass(frozen=True, slots=True)
class VersionedObservation:
    """带可证到达时刻与修订记录的单条观测。"""

    symbol: str
    as_of: datetime
    value: float
    received_at: datetime | None
    revised_at: datetime | None = None
    overwritten_in_place: bool = False


@dataclass(frozen=True, slots=True)
class ReplaySelection:
    accepted: tuple[VersionedObservation, ...]
    excluded: tuple[tuple[VersionedObservation, str], ...]


def _is_aware(stamp: datetime) -> bool:
    return stamp.tzinfo is not None and stamp.utcoffset() is not None


def _normalize_dt(stamp: datetime, cutoff_aware: bool, label: str) -> datetime:
    aware = _is_aware(stamp)
    if aware != cutoff_aware:
        raise ValueError(f"mixed naive and aware datetimes in {label}")
    return stamp.astimezone(timezone.utc) if aware else stamp


def select_intraday_replay_versions(
    observations: Sequence[VersionedObservation],
    *,
    cutoff: datetime,
) -> ReplaySelection:
    """盘中回放只采用 cutoff 时已可证收到的版本；无法证明、未来观测、非法值或冲突均排除。

    - aware 时间统一归一化至 UTC 后比较与分组，防止夏令时回拨（fold=1）绕过 cutoff。
    - 同一 ``(symbol, as_of)`` 存在多个 cutoff 前版本时，按 ``(received_at, revised_at)``
      顺序无关地选取唯一最新版本，旧版本标 ``superseded_before_cutoff``；最高时刻若完全
      幂等重传则保留 1 条并标其余为 ``duplicate_identical_version``，若值冲突则全部隔离
      为 ``ambiguous_same_timestamp_version``。
    """
    cutoff_aware = _is_aware(cutoff)
    norm_cutoff = cutoff.astimezone(timezone.utc) if cutoff_aware else cutoff
    candidates_by_key: dict[tuple[str, datetime], list[tuple[VersionedObservation, datetime, datetime]]] = defaultdict(list)
    excluded: list[tuple[VersionedObservation, str]] = []

    for obs in observations:
        norm_as_of = _normalize_dt(obs.as_of, cutoff_aware, "as_of")
        norm_recv = _normalize_dt(obs.received_at, cutoff_aware, "received_at") if obs.received_at is not None else None
        norm_rev = _normalize_dt(obs.revised_at, cutoff_aware, "revised_at") if obs.revised_at is not None else None

        if norm_recv is None:
            excluded.append((obs, "unprovable_arrival_time"))
            continue
        if not math.isfinite(obs.value):
            excluded.append((obs, "non_finite_value"))
            continue
        if norm_as_of > norm_cutoff:
            excluded.append((obs, "future_as_of_after_cutoff"))
            continue
        if obs.overwritten_in_place and (norm_rev is None or norm_rev > norm_cutoff):
            excluded.append((obs, "overwritten_after_cutoff"))
            continue
        if norm_rev is not None and norm_rev > norm_cutoff:
            excluded.append((obs, "post_close_revision_after_cutoff"))
            continue
        if norm_recv > norm_cutoff:
            excluded.append((obs, "arrived_after_cutoff"))
            continue
        eff_rev = norm_rev if norm_rev is not None else norm_recv
        candidates_by_key[(obs.symbol, norm_as_of)].append((obs, norm_recv, eff_rev))

    accepted: list[VersionedObservation] = []
    for key in sorted(candidates_by_key):
        group = candidates_by_key[key]
        ranked = sorted(group, key=lambda item: (item[1], item[2]))
        top_stamp = (ranked[-1][1], ranked[-1][2])
        top_items = [item[0] for item in ranked if (item[1], item[2]) == top_stamp]
        earlier_items = [item[0] for item in ranked if (item[1], item[2]) != top_stamp]
        for old in earlier_items:
            excluded.append((old, "superseded_before_cutoff"))
        if len(top_items) == 1:
            accepted.append(top_items[0])
        elif len({(o.value, o.overwritten_in_place) for o in top_items}) == 1:
            accepted.append(top_items[0])
            for dup in top_items[1:]:
                excluded.append((dup, "duplicate_identical_version"))
        else:
            for conflict in top_items:
                excluded.append((conflict, "ambiguous_same_timestamp_version"))

    return ReplaySelection(accepted=tuple(accepted), excluded=tuple(excluded))


# ---------------------------------------------------------------------------
# 2. 午间边界与量额（5 分钟）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FiveMinBar:
    dt: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


@dataclass(frozen=True, slots=True)
class FiveMinAuditResult:
    status: Literal["ok", "boundary_violation", "isolated"]
    label_semantics: str
    expected_bars: int
    observed_bars: int
    unexpected_times: tuple[time, ...]
    duplicate_times: tuple[time, ...]
    missing_times: tuple[time, ...]
    invalid_bar_count: int
    raw_volume: float | None
    raw_amount: float | None
    raw_vwap: float | None
    baseline_volume: float | None
    baseline_amount: float | None
    baseline_vwap: float | None
    volume_diff: float | None
    amount_diff: float | None
    vwap_diff: float | None
    reason: str | None = None


def _vwap(amount: float, volume: float) -> float | None:
    if volume <= 0 or not math.isfinite(volume) or not math.isfinite(amount):
        return None
    val = amount / volume
    return val if (math.isfinite(val) and val > 0.0) else None


def _bar_values_valid(bar: FiveMinBar) -> bool:
    prices = (bar.open, bar.high, bar.low, bar.close)
    if not all(math.isfinite(p) and p > 0.0 for p in prices):
        return False
    if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(bar.open, bar.close, bar.high):
        return False
    if not (math.isfinite(bar.volume) and bar.volume >= 0.0):
        return False
    if not (math.isfinite(bar.amount) and bar.amount >= 0.0):
        return False
    if (bar.volume == 0.0) != (bar.amount == 0.0):
        return False
    return True


def _timezone_contract_ok(bars: Sequence[FiveMinBar]) -> bool:
    """所有 bar 必须同为 naive（默认交易所本地时间）或同为 UTC+08:00。"""
    tz_flags = {_is_aware(b.dt) for b in bars}
    if len(tz_flags) > 1:
        return False
    if True in tz_flags:
        return all(b.dt.utcoffset() == _SHANGHAI_OFFSET for b in bars)
    return True


def audit_five_minute_bars(
    bars: Sequence[FiveMinBar],
    *,
    label_semantics: Literal["end", "start", "unknown"],
    expected_day: date | None = None,
) -> FiveMinAuditResult:
    """校验单日 5 分钟合成样本的午间边界、重复计量、聚合量额与加权均价差异。

    - ``label_semantics="end"``：基准 48 根（09:35..11:30、13:05..15:00），13:00 为越界。
    - ``label_semantics="start"``：基准 48 根（09:30..11:25、13:00..14:55），13:00 合法。
    - ``label_semantics="unknown"``：显式隔离，不自动平移或丢弃任何记录，基准/差值置 None。
    - 跨日拼接、混用或非 UTC+8 时区显式隔离；逐根非法 OHLC/量额显式阻断；
      存在重复时间戳时基线不可确定（全置 None），确保结果与输入顺序无关。
    """
    if label_semantics not in ("end", "start", "unknown"):
        raise ValueError(f"unsupported label_semantics: {label_semantics!r}")

    invalid_count = sum(1 for b in bars if not _bar_values_valid(b))
    all_finite_totals = all(
        math.isfinite(b.volume) and math.isfinite(b.amount) for b in bars
    )
    raw_vol_sum = sum(b.volume for b in bars) if all_finite_totals else None
    raw_amt_sum = sum(b.amount for b in bars) if all_finite_totals else None
    raw_vol = raw_vol_sum if (raw_vol_sum is not None and math.isfinite(raw_vol_sum)) else None
    raw_amt = raw_amt_sum if (raw_amt_sum is not None and math.isfinite(raw_amt_sum)) else None
    raw_vwap = _vwap(raw_amt, raw_vol) if (raw_amt is not None and raw_vol is not None) else None

    def _isolated(reason: str) -> FiveMinAuditResult:
        return FiveMinAuditResult(
            status="isolated",
            label_semantics=label_semantics,
            expected_bars=len(FIVE_MIN_END_GRID),
            observed_bars=len(bars),
            unexpected_times=(),
            duplicate_times=(),
            missing_times=(),
            invalid_bar_count=invalid_count,
            raw_volume=raw_vol,
            raw_amount=raw_amt,
            raw_vwap=raw_vwap,
            baseline_volume=None,
            baseline_amount=None,
            baseline_vwap=None,
            volume_diff=None,
            amount_diff=None,
            vwap_diff=None,
            reason=reason,
        )

    if not bars:
        if label_semantics == "unknown":
            return _isolated("unknown_timestamp_label_semantics")
        return FiveMinAuditResult(
            status="boundary_violation",
            label_semantics=label_semantics,
            expected_bars=len(FIVE_MIN_END_GRID),
            observed_bars=0,
            unexpected_times=(),
            duplicate_times=(),
            missing_times=FIVE_MIN_END_GRID if label_semantics != "start" else FIVE_MIN_START_GRID,
            invalid_bar_count=0,
            raw_volume=0.0,
            raw_amount=0.0,
            raw_vwap=None,
            baseline_volume=0.0,
            baseline_amount=0.0,
            baseline_vwap=None,
            volume_diff=0.0,
            amount_diff=0.0,
            vwap_diff=None,
            reason="empty_bars",
        )

    if not _timezone_contract_ok(bars):
        return _isolated("invalid_or_mixed_timezone")

    days = {b.dt.date() for b in bars}
    if len(days) > 1 or (expected_day is not None and days != {expected_day}):
        return _isolated("multi_day_or_wrong_day_bars")

    if label_semantics == "unknown":
        return _isolated("unknown_timestamp_label_semantics")

    grid = FIVE_MIN_END_GRID if label_semantics == "end" else FIVE_MIN_START_GRID
    grid_set = set(grid)
    by_time: dict[time, list[FiveMinBar]] = defaultdict(list)
    for bar in bars:
        by_time[bar.dt.time()].append(bar)

    duplicates = tuple(sorted(t for t, items in by_time.items() if len(items) > 1))
    unexpected = tuple(sorted(t for t in by_time if t not in grid_set))
    missing = tuple(t for t in grid if t not in by_time)

    # 仅在无重复时间戳且全部基线 bar 合法且总量有限时，才可唯一确定基线量额与差值（顺序无关）
    if duplicates or invalid_count > 0 or raw_vol is None or raw_amt is None:
        base_vol = base_amt = base_vwap = vol_diff = amt_diff = vwap_diff = None
    else:
        baseline_bars = [by_time[t][0] for t in grid if t in by_time]
        bv = sum(b.volume for b in baseline_bars)
        ba = sum(b.amount for b in baseline_bars)
        if not (math.isfinite(bv) and math.isfinite(ba)):
            base_vol = base_amt = base_vwap = vol_diff = amt_diff = vwap_diff = None
        else:
            base_vol, base_amt = bv, ba
            base_vwap = _vwap(base_amt, base_vol)
            vol_diff = raw_vol - base_vol
            amt_diff = raw_amt - base_amt
            vwap_diff = None if (raw_vwap is None or base_vwap is None) else raw_vwap - base_vwap

    has_issue = bool(unexpected or duplicates or missing or invalid_count > 0 or raw_vwap is None)
    reason = None
    if invalid_count > 0:
        reason = "invalid_bar_values"
    elif duplicates:
        reason = "duplicate_bar_timestamps"
    elif unexpected and time(13, 0) in unexpected:
        reason = "unexpected_lunch_boundary_1300"
    elif unexpected:
        reason = "unexpected_bar_timestamps"
    elif missing:
        reason = "missing_grid_bars"
    elif raw_vwap is None:
        reason = "zero_or_invalid_total_volume"

    return FiveMinAuditResult(
        status="boundary_violation" if has_issue else "ok",
        label_semantics=label_semantics,
        expected_bars=len(grid),
        observed_bars=len(bars),
        unexpected_times=unexpected,
        duplicate_times=duplicates,
        missing_times=missing,
        invalid_bar_count=invalid_count,
        raw_volume=raw_vol,
        raw_amount=raw_amt,
        raw_vwap=raw_vwap,
        baseline_volume=base_vol,
        baseline_amount=base_amt,
        baseline_vwap=base_vwap,
        volume_diff=vol_diff,
        amount_diff=amt_diff,
        vwap_diff=vwap_diff,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# 3. 复权与缺口（严格按交易日历相邻区间计算，禁止跨缺口连算）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DailyObservation:
    symbol: str
    dt: date
    close: float | None
    cum_factor: float | None
    suspended: bool = False


@dataclass(frozen=True, slots=True)
class IntervalReturn:
    symbol: str
    prev_day: date
    curr_day: date
    adjusted_return: float | None
    excluded_reason: str | None


@dataclass(frozen=True, slots=True)
class AdjacentReturnReport:
    symbol: str
    total_intervals: int
    valid_denominator: int
    duplicate_keys: tuple[date, ...]
    out_of_calendar_dates: tuple[date, ...]
    intervals: tuple[IntervalReturn, ...]


def _valid_positive(value: float | None) -> bool:
    return value is not None and math.isfinite(value) and value > 0.0


def _stable_adjusted_return(
    prev_close: float, curr_close: float, prev_factor: float, curr_factor: float,
) -> float | None:
    """按同量级比值计算 (curr_close / prev_close) * (curr_factor / prev_factor) - 1，防上下溢。"""
    price_ratio = curr_close / prev_close
    factor_ratio = curr_factor / prev_factor
    if not (math.isfinite(price_ratio) and price_ratio > 0.0):
        return None
    if not (math.isfinite(factor_ratio) and factor_ratio > 0.0):
        return None
    product = price_ratio * factor_ratio
    if not (math.isfinite(product) and product > 0.0):
        return None
    ret = product - 1.0
    return ret if math.isfinite(ret) else None


def compute_adjacent_adjusted_returns(
    *,
    symbol: str,
    sessions: Sequence[date],
    observations: Sequence[DailyObservation],
) -> AdjacentReturnReport:
    """按交易日历先组成相邻区间，再剔除缺行、停牌、价格或因子无效的区间。

    - 严禁跨缺口将非相邻交易日拼接连算。
    - 检测到重复键 ``(symbol, dt)`` 或非交易日历日期时 fail-closed 拦截，不静默去重或忽略。
    """
    ordered_sessions = sorted(sessions)
    if len(set(ordered_sessions)) != len(ordered_sessions):
        raise ValueError("duplicate dates in trading calendar")
    session_set = set(ordered_sessions)

    by_day: dict[date, DailyObservation] = {}
    duplicates: list[date] = []
    out_of_calendar: list[date] = []
    for obs in observations:
        if obs.symbol != symbol:
            raise ValueError(f"mixed symbol {obs.symbol!r} != {symbol!r}")
        if obs.dt not in session_set:
            out_of_calendar.append(obs.dt)
        if obs.dt in by_day:
            duplicates.append(obs.dt)
        else:
            by_day[obs.dt] = obs

    if duplicates or out_of_calendar:
        return AdjacentReturnReport(
            symbol=symbol,
            total_intervals=max(0, len(ordered_sessions) - 1),
            valid_denominator=0,
            duplicate_keys=tuple(sorted(set(duplicates))),
            out_of_calendar_dates=tuple(sorted(set(out_of_calendar))),
            intervals=(),
        )

    intervals: list[IntervalReturn] = []
    for prev_day, curr_day in zip(ordered_sessions, ordered_sessions[1:]):
        prev_obs = by_day.get(prev_day)
        curr_obs = by_day.get(curr_day)
        if prev_obs is None and curr_obs is None:
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "missing_both"))
        elif prev_obs is None:
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "missing_prev"))
        elif curr_obs is None:
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "missing_curr"))
        elif prev_obs.suspended and curr_obs.suspended:
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "suspended_both"))
        elif prev_obs.suspended:
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "suspended_prev"))
        elif curr_obs.suspended:
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "suspended_curr"))
        elif not _valid_positive(prev_obs.close) or not _valid_positive(curr_obs.close):
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "invalid_price"))
        elif not _valid_positive(prev_obs.cum_factor) or not _valid_positive(curr_obs.cum_factor):
            intervals.append(IntervalReturn(symbol, prev_day, curr_day, None, "invalid_factor"))
        else:
            ret = _stable_adjusted_return(
                prev_obs.close, curr_obs.close, prev_obs.cum_factor, curr_obs.cum_factor,
            )
            if ret is None:
                intervals.append(
                    IntervalReturn(symbol, prev_day, curr_day, None, "numeric_overflow_or_underflow")
                )
            else:
                intervals.append(IntervalReturn(symbol, prev_day, curr_day, ret, None))

    valid_count = sum(1 for item in intervals if item.excluded_reason is None)
    return AdjacentReturnReport(
        symbol=symbol,
        total_intervals=len(intervals),
        valid_denominator=valid_count,
        duplicate_keys=(),
        out_of_calendar_dates=(),
        intervals=tuple(intervals),
    )


def verify_adjustment_consistency(
    *,
    prev_close: float,
    curr_close: float,
    prev_factor: float,
    curr_factor: float,
    reported_return: float,
    tolerance: float = 1e-9,
) -> tuple[bool, str | None]:
    """核对复权收益与正确口径是否一致，识别倒用因子或混用原始价。

    注：当 ``prev_factor == curr_factor``（无除权事件）时，复权收益、原始收益与倒用因子
    收益在数值上相等，不能仅靠无除权样本证明复权链路正确。
    """
    if not math.isfinite(tolerance) or tolerance < 0.0:
        raise ValueError("tolerance must be finite and non-negative")
    if not math.isfinite(reported_return):
        return False, "non_finite_reported_return"
    if not all(_valid_positive(v) for v in (prev_close, curr_close, prev_factor, curr_factor)):
        return False, "invalid_price_or_factor"

    expected = _stable_adjusted_return(prev_close, curr_close, prev_factor, curr_factor)
    if expected is None:
        return False, "numeric_overflow_or_underflow"
    if abs(reported_return - expected) <= tolerance:
        return True, None

    raw_return = curr_close / prev_close - 1.0
    inverted = _stable_adjusted_return(prev_close, curr_close, curr_factor, prev_factor)
    if inverted is not None and abs(reported_return - inverted) <= tolerance:
        return False, "inverted_factor_applied"
    if math.isfinite(raw_return) and abs(reported_return - raw_return) <= tolerance:
        return False, "unadjusted_raw_price_mixed"
    return False, "adjustment_return_mismatch"
