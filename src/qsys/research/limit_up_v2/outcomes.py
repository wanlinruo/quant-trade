"""Counterfactual execution and exit outcome labeller for limit-up v2.

Supports two realistic A-share entry regimes:
* ``overnight_limit_queue``: overnight limit-up queue order (夜市委托涨停价排板).
  - Full-day one-price limit-up (``low >= limit_up - SEALED_TOLERANCE``) is
    strictly marked unfillable (``filled=False``) to eliminate winner's-curse
    illusions.
  - Non-limit open (``open < limit_up - SEALED_TOLERANCE``) fills at ``open`` by
    A-share opening-auction price-priority rules (rounded to 0.01 CNY).
  - Limit-up open that subsequently breaks intraday fills at ``limit_up``.
* ``auction_limit_gate``: next-morning 09:25 auction gap-gated limit order.
  - Rejects limit-up open or gaps outside ``[gap_min, gap_max)``.
  - Uses strict 09:31 minute bar when available (or explicit stressed open when
    ``require_minute_entry=False``).

And three exit policies with full A-share fees, slippage, corporate actions (with
20% short-term dividend tax), equity-based MAE, limit-down sell-block carryover,
and explicit ``forced_mark_to_market`` valuation for positions still locked at
``max_hold_sessions`` so extreme left-tail losses are never silently dropped:
* ``next_open``: exit at next-session open (blocked if limit-down open).
* ``two_stage_limit_hold``: legacy same-bar checkpoint exit at 11:25 / 14:25.
* ``two_stage_limit_hold_next_min`` (#824): strict causal next-minute open exit
  (11:25->11:26, 14:25->14:26; fill price uses the next-minute bar ``open``, while
  tradability is confirmed at ``visible_at`` via whole-minute ``volume > 0``; supports
  both paid left-label ``ts=visible_at-1m`` and qmt/tushare/joinquant right-label
  ``ts=visible_at``) without EOD close pre-dependency during intraday exit evaluation.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import errno
import math
import os
import stat
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal

import polars as pl

from qsys.backtest.entry_fill import EntryFill, EntryFillMode, MinuteBar, decide
from qsys.backtest.fees import (
    ACCOUNT_COMMISSION_RATE,
    ACCOUNT_MIN_COMMISSION,
    AShareFeeModel,
)
from qsys.backtest.slippage import FixedRateSlippage
from qsys.core.trading import Order, OrderType, Side
from qsys.core.types import Symbol
from qsys.research.limit_up_v2.features import minute_bar_files


EntryMode = Literal["overnight_limit_queue", "auction_limit_gate"]
ArenaEntryMode = Literal["overnight_limit_queue", "auction_limit_gate", "intraday_broken_reseal_0925"]
ArenaExitPolicy = Literal["next_open", "two_stage_limit_hold", "two_stage_limit_hold_next_min"]
ExitPolicy = Literal["next_open", "two_stage_limit_hold", "two_stage_limit_hold_next_min"]
VALID_ENTRY_MODES: tuple[EntryMode, ...] = ("overnight_limit_queue", "auction_limit_gate")
ARENA_ENTRY_MODES: tuple[ArenaEntryMode, ...] = (
    "overnight_limit_queue",
    "auction_limit_gate",
    "intraday_broken_reseal_0925",
)
ARENA_EXIT_POLICIES: tuple[ArenaExitPolicy, ...] = (
    "next_open",
    "two_stage_limit_hold",
    "two_stage_limit_hold_next_min",
)
VALID_EXIT_POLICIES: tuple[ExitPolicy, ...] = (
    "next_open",
    "two_stage_limit_hold",
    "two_stage_limit_hold_next_min",
)

ENTRY_AT = time(9, 31)
CHECK_1125 = time(11, 25)
EXEC_1126 = time(11, 26)
AFTERNOON_START = time(13, 0)
CHECK_1425 = time(14, 25)
EXEC_1426 = time(14, 26)
SEALED_TOLERANCE = 0.005
SHORT_TERM_DIVIDEND_TAX_RATE = 0.20


def exit_policy_requires_minutes(exit_policy: ExitPolicy) -> bool:
    """Return True if ``exit_policy`` requires intraday 1m bars."""
    return exit_policy in ("two_stage_limit_hold", "two_stage_limit_hold_next_min")


def resolve_minute_query_spec(
    exit_policies: tuple[ExitPolicy, ...],
    *,
    strict_completeness: bool,
) -> tuple[time, tuple[str, ...]]:
    """Return ``(end_time, columns)`` for ``bar_minute_1m`` queries across exit policies."""
    needs_next_min = "two_stage_limit_hold_next_min" in exit_policies
    end_time = EXEC_1426 if needs_next_min else CHECK_1425
    if needs_next_min:
        cols: tuple[str, ...] = (
            "symbol", "ts", "open", "high", "low", "close", "volume", "amount", "visible_at",
        )
    elif strict_completeness:
        cols = ("symbol", "ts", "open", "low", "close", "volume", "visible_at")
    else:
        cols = ("symbol", "ts", "open", "low", "close", "visible_at")
    return end_time, cols


def _to_cents(price: float) -> float:
    return round(float(price), 2)


@dataclass(frozen=True)
class OutcomeConfig:
    entry_mode: EntryMode = "overnight_limit_queue"
    exit_policy: ExitPolicy = "two_stage_limit_hold"
    cash_per_slot: float = 10_000.0
    cost_stress: float = 0.005
    queue_open_stress: float = 0.0
    slippage_rate: float = 0.0005
    gap_min: float = -0.02
    gap_max: float = 0.07
    max_gap_to_limit_ratio: float | None = None
    entry_price_buffer: float = 0.03
    require_minute_entry: bool = False
    max_hold_sessions: int = 15
    forced_mtm_haircut: float = 0.05
    chunk_sessions: int = 20
    strict_completeness: bool = False

    def __post_init__(self) -> None:
        if self.entry_mode not in VALID_ENTRY_MODES:
            raise ValueError(f"unsupported entry_mode: {self.entry_mode!r}")
        if self.exit_policy not in VALID_EXIT_POLICIES:
            raise ValueError(f"unsupported exit_policy: {self.exit_policy!r}")
        if self.gap_min >= self.gap_max:
            raise ValueError("gap_min must be below gap_max")
        if self.max_gap_to_limit_ratio is not None and not (
            math.isfinite(self.max_gap_to_limit_ratio) and 0.0 < self.max_gap_to_limit_ratio <= 1.0
        ):
            raise ValueError("max_gap_to_limit_ratio must be in (0, 1]")
        if self.cash_per_slot <= 0:
            raise ValueError("cash_per_slot must be positive")
        if self.chunk_sessions < 1:
            raise ValueError("chunk_sessions must be positive")


@dataclass(slots=True)
class PreloadedOutcomeInputs:
    """Bounded in-memory warehouse snapshot for lock-free outcome simulation."""

    sessions: list[date]
    daily_by_key: dict[tuple[date, str], dict[str, object]]
    limits_by_key: dict[tuple[date, str], dict[str, object]]
    st_flags_by_key: dict[tuple[date, str], bool | None]
    status_by_key: dict[tuple[date, str], dict[str, object]]
    actions_by_key: dict[tuple[date, str], dict[str, object]]
    minute_by_day: dict[date, pl.DataFrame]
    minute_partition_days: set[date]
    has_minutes: bool
    has_corporate_actions_table: bool
    corrupt_minute_partition_days: set[date] = field(default_factory=set)
    next_min_minutes_loaded: bool = False


@dataclass(slots=True)
class _Lot:
    row_index: int
    symbol: str
    entry_date: date
    entry_price: float
    qty: int
    committed: float
    cash_dividend_net: float = 0.0
    sell_blocked: bool = False
    min_equity_return: float | None = None
    last_known_price: float = 0.0
    last_known_day: date | None = None


def _is_finite_positive(val: object) -> bool:
    if val is None:
        return False
    try:
        f = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return math.isfinite(f) and f > 0.0


def _latest_prices(
    frame: pl.DataFrame,
    day: date,
    at: time,
    *,
    min_time: time | None = None,
) -> dict[str, float]:
    if frame.is_empty():
        return {}
    upper = datetime.combine(day, at)
    cond = pl.col("visible_at") <= upper
    if min_time is not None:
        cond = cond & (pl.col("ts") >= datetime.combine(day, min_time))
    rows = (
        frame.filter(cond)
        .sort(["symbol", "visible_at", "ts"])
        .group_by("symbol", maintain_order=True)
        .last()
    )
    return {
        row["symbol"]: float(row["close"])
        for row in rows.iter_rows(named=True)
        if _is_finite_positive(row["close"])
    }


def _exact_checkpoint_prices(
    frame: pl.DataFrame,
    day: date,
    at: time,
    *,
    min_time: time | None = None,
) -> dict[str, float]:
    """Return per-symbol close strictly visible at checkpoint ``at`` with valid ts and volume > 0."""
    if frame.is_empty():
        return {}
    moment = datetime.combine(day, at)
    lower_ts = moment - timedelta(minutes=1)
    if min_time is not None:
        lower_ts = max(lower_ts, datetime.combine(day, min_time))
    cond = (
        (pl.col("visible_at") == moment)
        & (pl.col("ts") >= lower_ts)
        & (pl.col("ts") <= moment)
    )
    if "volume" in frame.columns:
        cond = (
            cond
            & pl.col("volume").is_not_null()
            & pl.col("volume").cast(pl.Float64).is_finite()
            & (pl.col("volume") > 0)
        )
    rows = (
        frame.filter(cond)
        .sort(["symbol", "ts"])
        .group_by("symbol", maintain_order=True)
        .last()
    )
    return {
        row["symbol"]: float(row["close"])
        for row in rows.iter_rows(named=True)
        if row["close"] is not None and math.isfinite(float(row["close"])) and float(row["close"]) > 0
    }


@dataclass(slots=True)
class _CausalMinuteBar:
    open: float
    high: float
    low: float
    close: float


def _exact_causal_minute_bars(
    frame: pl.DataFrame,
    day: date,
    at: time,
    *,
    min_time: time | None = None,
    require_full_ohlc: bool = True,
) -> dict[str, _CausalMinuteBar]:
    """Return unique, schema-valid 1m bars strictly visible at exact minute ``at``.

    Fail-closed invariants (#824):
    - Exact whole-minute endpoints only: ``ts == at - 1m`` (paid left-label) or
      ``ts == at`` (qmt/tushare/joinquant right-label), plus ``ts >= min_time``.
    - Duplicate candidates for the same ``(symbol, visible_at)`` are rejected rather
      than silently taking ``.last()``.
    - Always requires finite positive ``volume`` (minimum offline 1m tradability gate)
      and finite positive ``open``.
    - When ``require_full_ohlc=True`` (completed checkpoint decision bars 11:25/14:25),
      also validates finite positive ``high``/``low``/``close`` with
      ``low <= open <= high`` and ``low <= close <= high``.
    - When ``require_full_ohlc=False`` (execution bar open fill at 11:26/14:26),
      avoids coupling execution eligibility to end-of-minute ``high``/``low``/``close``.
    """
    required_cols = (
        {"symbol", "ts", "open", "high", "low", "close", "volume", "visible_at"}
        if require_full_ohlc
        else {"symbol", "ts", "open", "volume", "visible_at"}
    )
    if frame.is_empty() or not required_cols.issubset(frame.columns):
        return {}
    moment = datetime.combine(day, at)
    valid_ts = {moment - timedelta(minutes=1), moment}
    min_dt = datetime.combine(day, min_time) if min_time is not None else None

    rows = frame.filter(pl.col("visible_at") == moment)
    if rows.is_empty():
        return {}

    grouped: dict[str, list[dict[str, object]]] = {}
    for row in rows.iter_rows(named=True):
        grouped.setdefault(str(row["symbol"]), []).append(row)

    # Enforce (symbol, ts) uniqueness strictly within causal window visible_at <= moment
    # so future late-arriving rows never retroactively alter earlier decisions (#824).
    ts_counts: dict[tuple[str, datetime], int] = {}
    for rec in (
        frame.filter(
            (pl.col("visible_at") <= moment) & pl.col("ts").is_in(list(valid_ts))
        )
        .group_by(["symbol", "ts"])
        .len()
        .iter_rows(named=True)
    ):
        ts_v = rec["ts"]
        if isinstance(ts_v, datetime):
            ts_counts[(str(rec["symbol"]), ts_v)] = int(rec["len"])

    out: dict[str, _CausalMinuteBar] = {}
    for sym, sym_rows in grouped.items():
        if len(sym_rows) != 1:
            continue
        row = sym_rows[0]
        ts_val = row.get("ts")
        if row.get("_ts_subsec_nonzero"):
            continue
        if not isinstance(ts_val, datetime) or ts_val not in valid_ts:
            continue
        if ts_counts.get((sym, ts_val), 0) != 1:
            continue
        if min_dt is not None and ts_val < min_dt:
            continue
        raw_vol = row.get("volume")
        raw_o = row.get("open")
        if not (_is_finite_positive(raw_vol) and _is_finite_positive(raw_o)):
            continue
        o = float(raw_o)
        if require_full_ohlc:
            raw_h, raw_l, raw_c = row.get("high"), row.get("low"), row.get("close")
            if not (
                _is_finite_positive(raw_h)
                and _is_finite_positive(raw_l)
                and _is_finite_positive(raw_c)
            ):
                continue
            h, l, c = float(raw_h), float(raw_l), float(raw_c)
            if not (l <= o <= h and l <= c <= h):
                continue
            out[sym] = _CausalMinuteBar(open=o, high=h, low=l, close=c)
        else:
            out[sym] = _CausalMinuteBar(open=o, high=o, low=o, close=o)
    return out


def _probe_minute_partition(part: Path, wh_root: Path | None = None) -> tuple[bool, bool]:
    """Probe a canonical minute partition path, returning ``(present, corrupt)``.

    Checks intermediate directory components (under ``bar_minute_1m``) for dangling/broken
    symlinks and uses ``os.stat``/``os.lstat`` so ``ENOTDIR``, broken symlinks,
    directories, or permission errors return ``(True, True)``.
    """
    if wh_root is not None:
        base = wh_root / "bar_minute_1m"
        try:
            rel_parts = part.relative_to(base).parts
        except ValueError:
            rel_parts = ()
        dirs_to_check = [base]
        cur = base
        for comp in rel_parts[:-1]:
            cur = cur / comp
            dirs_to_check.append(cur)
        for d_path in dirs_to_check:
            try:
                lst = os.lstat(d_path)
            except FileNotFoundError as exc:
                if exc.errno == errno.ENOENT:
                    return False, False
                return True, True
            except OSError:
                return True, True
            if stat.S_ISLNK(lst.st_mode):
                try:
                    st_dir = os.stat(d_path)
                except OSError:
                    return True, True
                if not stat.S_ISDIR(st_dir.st_mode):
                    return True, True
            elif not stat.S_ISDIR(lst.st_mode):
                return True, True
    try:
        st = os.stat(part)
        if stat.S_ISREG(st.st_mode):
            return True, False
        return True, True
    except FileNotFoundError as exc:
        if exc.errno == errno.ENOENT:
            try:
                os.lstat(part)
                # Dangling symlink exists at target path -> corrupt.
                return True, True
            except FileNotFoundError as lexc:
                if lexc.errno == errno.ENOENT:
                    return False, False
                return True, True
            except OSError:
                return True, True
        return True, True
    except OSError:
        return True, True


def _load_day_minute_bars(
    wh_root: Path,
    query: object,
    day: date,
    symbols: list[str],
    minute_end_time: time,
    minute_cols: tuple[str, ...],
    *,
    read_by_visible_at: bool,
) -> tuple[pl.DataFrame, bool]:
    """Load per-day 1m bars for ``symbols``, returning ``(frame, partition_corrupt)``.

    - When ``read_by_visible_at=False`` (legacy policies), delegates directly to
      ``query.bar_minute_1m`` with unchanged legacy behavior and error propagation.
    - When ``read_by_visible_at=True`` (``two_stage_limit_hold_next_min``), reads the
      full day partition for ``symbols`` without pre-filtering on ``ts`` or truncating
      post-14:26 rows; invalid schemas (non-string ``symbol``, timezone-aware or
      non-Datetime ``ts``/``visible_at``, non-numeric/Null price/volume/amount columns,
      ``symbol=NULL`` rows), non-regular partition paths, or ``PolarsError``/``OSError``
      all return ``(empty, True)`` so callers fail closed.
    """
    if not symbols:
        return pl.DataFrame(), False
    if not read_by_visible_at:
        return (
            query.bar_minute_1m(  # type: ignore[attr-defined]
                symbols,
                datetime.combine(day, time(9, 30)),
                datetime.combine(day, minute_end_time),
                columns=minute_cols,
            ),
            False,
        )
    part = _minute_partition_path(wh_root, day)
    present, probe_corrupt = _probe_minute_partition(part, wh_root)
    if probe_corrupt:
        return pl.DataFrame(), True
    if not present:
        return pl.DataFrame(), False
    try:
        scan = pl.scan_parquet(part)
        schema = scan.collect_schema()
        available = set(schema.names())
        required_partition_cols = {"symbol", "ts", "visible_at", "open", "high", "low", "close", "volume"}
        if not required_partition_cols.issubset(available):
            return pl.DataFrame(), True
        sym_dtype = schema["symbol"]
        if sym_dtype not in (pl.String, pl.Utf8, pl.Categorical):
            return pl.DataFrame(), True
        vis_dtype = schema["visible_at"]
        ts_dtype = schema["ts"]
        if (
            not isinstance(vis_dtype, pl.Datetime)
            or vis_dtype.time_zone is not None
            or not isinstance(ts_dtype, pl.Datetime)
            or ts_dtype.time_zone is not None
        ):
            return pl.DataFrame(), True
        numeric_cols = {"open", "high", "low", "close", "volume", "amount"}
        # Reject non-numeric (including Null/string/nested/binary) numeric columns fail-closed.
        for c in numeric_cols:
            if c in available:
                dt = schema[c]
                if not dt.is_numeric():
                    return pl.DataFrame(), True
        # Any NULL symbol row in the partition renders suspension/activity checks untrustworthy.
        if scan.filter(pl.col("symbol").is_null()).limit(1).collect().height > 0:
            return pl.DataFrame(), True
        select_exprs: list[pl.Expr] = []
        for c in minute_cols:
            if c not in available:
                if c == "amount":
                    continue
                select_exprs.append(pl.lit(None, dtype=pl.Float64 if c in numeric_cols else pl.Null).alias(c))
            elif c in numeric_cols:
                select_exprs.append(pl.col(c).cast(pl.Float64, strict=False).alias(c))
            else:
                select_exprs.append(pl.col(c))
        ts_subsec = (
            pl.col("ts").is_not_null()
            & (
                (pl.col("ts").dt.second() != 0)
                | (pl.col("ts").dt.nanosecond() != 0)
            )
        )
        vis_subsec = (
            pl.col("visible_at").is_not_null()
            & (
                (pl.col("visible_at").dt.second() != 0)
                | (pl.col("visible_at").dt.nanosecond() != 0)
            )
        )
        select_exprs.append((ts_subsec | vis_subsec).alias("_ts_subsec_nonzero"))
        # Partition-level check (independent of symbols subset) for historical 'paid' bar-end
        # partitions where ts already uses right-edge labels (11:30 / 15:00, NEVER 13:00) yet
        # visible_at was doubly shifted by +1m (11:31 / 15:01).
        part_stats_exprs: list[pl.Expr] = [
            (
                pl.col("ts").is_not_null()
                & pl.col("visible_at").is_not_null()
                & (
                    ((pl.col("ts").dt.hour() == 11) & (pl.col("ts").dt.minute() == 30))
                    | ((pl.col("ts").dt.hour() == 15) & (pl.col("ts").dt.minute() == 0))
                )
            ).any().alias("_has_right_edge"),
            (
                pl.col("ts").is_not_null()
                & (pl.col("ts").dt.hour() == 13)
                & (pl.col("ts").dt.minute() == 0)
            ).any().alias("_has_left_1300"),
            (
                pl.col("ts").is_not_null()
                & pl.col("visible_at").is_not_null()
                & (pl.col("visible_at") != (pl.col("ts") + pl.duration(minutes=1)))
            ).any().alias("_has_non_plus_1m"),
        ]
        if "source" in available:
            part_stats_exprs.append(
                (pl.col("source").is_null() | (pl.col("source").cast(pl.String) != "paid"))
                .any()
                .alias("_has_non_paid")
            )
        pstat = scan.select(part_stats_exprs).collect().row(0, named=True)
        normalize_paid_shift = bool(
            pstat["_has_right_edge"]
            and not pstat["_has_left_1300"]
            and not pstat["_has_non_plus_1m"]
            and not pstat.get("_has_non_paid", False)
        )
        frame = (
            scan.filter(pl.col("symbol").cast(pl.String).is_in(symbols))
            .select(select_exprs)
            .collect()
        )
        if normalize_paid_shift and not frame.is_empty():
            frame = frame.with_columns(
                pl.when(pl.col("ts").is_not_null() & pl.col("visible_at").is_not_null())
                .then(pl.col("ts"))
                .otherwise(pl.col("visible_at"))
                .alias("visible_at")
            )
        return frame, False
    except (pl.exceptions.PolarsError, OSError):
        return pl.DataFrame(), True


def _intraday_min_low_before_exec(
    frame: pl.DataFrame,
    day: date,
    checkpoint_at: time,
    limits_by_key: dict[tuple[date, str], dict[str, object]],
    *,
    allow_flat_intraday_zero_vol: bool = False,
) -> tuple[dict[str, float], set[str]]:
    """Return ``(min_low_by_symbol, corrupt_symbols)`` for completed 1m bars <= ``checkpoint_at``.

    Validates all bars in ``[09:30, checkpoint_at]`` in chronological order per symbol:
    - Exact whole-minute ``ts``/``visible_at`` (including sub-second/ns rejection),
      ``(symbol, visible_at)`` uniqueness, full finite positive OHLC, and
      ``[limit_down - 1e-9, limit_up + 1e-9]`` strict price-band checks.
    - Canonical ``09:30`` auction bars are validated for uniqueness, OHLC, finite
      non-negative volume, and price band; positive-volume ``09:30`` marks trading as
      started, while zero-volume ``09:30`` requires flat OHLC and physical ``amount == 0.0``.
    - Flat leading zero-volume bars (strictly before the first positive-volume bar for
      that symbol, within the strict price band, with physical ``amount == 0.0``) are
      skipped without marking the symbol corrupt; non-leading zero-volume bars,
      lunch-break ``(11:30, 13:00]`` bars, and any malformed bars mark the symbol corrupt
      so callers fail closed (#824 B2). Excludes the execution bar itself.
    """
    required_cols = {"symbol", "ts", "open", "high", "low", "close", "volume", "visible_at"}
    if frame.is_empty() or not required_cols.issubset(frame.columns):
        return {}, set()
    start_dt = datetime.combine(day, time(9, 30))
    end_dt = datetime.combine(day, checkpoint_at)
    morning_start = datetime.combine(day, time(9, 31))
    morning_end = datetime.combine(day, time(11, 30))
    afternoon_start = datetime.combine(day, time(13, 1))
    rows = (
        frame.filter(
            pl.col("visible_at").is_null()
            | ((pl.col("visible_at") >= start_dt) & (pl.col("visible_at") <= end_dt))
        )
        .sort(["symbol", "visible_at"])
    )
    if rows.is_empty():
        return {}, set()

    has_amount = "amount" in frame.columns
    seen_keys: set[tuple[str, datetime]] = set()
    seen_ts_keys: set[tuple[str, datetime]] = set()
    seen_positive_vol: set[str] = set()
    min_low: dict[str, float] = {}
    corrupt: set[str] = set()
    for row in rows.iter_rows(named=True):
        sym = str(row["symbol"])
        vis_val = row.get("visible_at")
        ts_val = row.get("ts")
        if row.get("_ts_subsec_nonzero"):
            corrupt.add(sym)
            continue
        if not isinstance(vis_val, datetime) or not isinstance(ts_val, datetime):
            corrupt.add(sym)
            continue
        if vis_val.second != 0 or vis_val.microsecond != 0:
            corrupt.add(sym)
            continue
        is_auction_0930 = vis_val == start_dt
        in_morning = morning_start <= vis_val <= morning_end
        in_afternoon = afternoon_start <= vis_val <= end_dt
        if not (is_auction_0930 or in_morning or in_afternoon):
            corrupt.add(sym)
            continue
        key = (sym, vis_val)
        ts_key = (sym, ts_val)
        if key in seen_keys or ts_key in seen_ts_keys:
            corrupt.add(sym)
            continue
        seen_keys.add(key)
        seen_ts_keys.add(ts_key)
        expected_ts = {start_dt} if is_auction_0930 else {vis_val - timedelta(minutes=1), vis_val}
        if ts_val not in expected_ts:
            corrupt.add(sym)
            continue
        raw_vol = row.get("volume")
        raw_o, raw_h, raw_l, raw_c = row.get("open"), row.get("high"), row.get("low"), row.get("close")
        if not (
            _is_finite_positive(raw_o)
            and _is_finite_positive(raw_h)
            and _is_finite_positive(raw_l)
            and _is_finite_positive(raw_c)
        ):
            corrupt.add(sym)
            continue
        o, h, l, c = float(raw_o), float(raw_h), float(raw_l), float(raw_c)
        if not (l <= o <= h and l <= c <= h):
            corrupt.add(sym)
            continue
        if raw_vol is None or not math.isfinite(float(raw_vol)) or float(raw_vol) < 0.0:
            corrupt.add(sym)
            continue
        vol_f = float(raw_vol)
        lim = limits_by_key.get((day, sym))
        if lim is not None:
            up_r, down_r = lim.get("limit_up"), lim.get("limit_down")
            if _is_finite_positive(up_r) and _is_finite_positive(down_r):
                up_f, down_f = float(up_r), float(down_r)
                if l < down_f - 1e-9 or h > up_f + 1e-9:
                    corrupt.add(sym)
                    continue
        if is_auction_0930:
            # Validated 09:30 opening-auction bar: positive volume starts trading activity
            # and its traded low counts toward held-lot MAE; zero-volume 09:30 must be flat
            # with physical amount == 0.0.
            if vol_f > 0.0:
                seen_positive_vol.add(sym)
                prev = min_low.get(sym)
                if prev is None or l < prev:
                    min_low[sym] = l
                continue
            raw_amt = row.get("amount") if has_amount else None
            amt_ok = has_amount and raw_amt is not None and math.isfinite(float(raw_amt)) and float(raw_amt) == 0.0
            if not (amt_ok and o == h == l == c):
                corrupt.add(sym)
            continue
        if vol_f == 0.0:
            # Leading zero-volume flat placeholder bar (strictly before first positive-volume
            # bar including 09:30 auction; requires physical amount == 0.0).
            # When allow_flat_intraday_zero_vol=True (e.g. Stage 4 limit-locked minutes),
            # mid-session flat zero-volume/zero-amount bars are also accepted without corrupting.
            if sym in seen_positive_vol and not allow_flat_intraday_zero_vol:
                corrupt.add(sym)
                continue
            raw_amt = row.get("amount") if has_amount else None
            amt_ok = has_amount and raw_amt is not None and math.isfinite(float(raw_amt)) and float(raw_amt) == 0.0
            if amt_ok and o == h == l == c:
                continue
            corrupt.add(sym)
            continue
        seen_positive_vol.add(sym)
        prev = min_low.get(sym)
        if prev is None or l < prev:
            min_low[sym] = l
    for sym in corrupt:
        min_low.pop(sym, None)
    return min_low, corrupt


def _entry_minutes(
    frame: pl.DataFrame,
    day: date,
    *,
    strict: bool = False,
) -> dict[str, MinuteBar]:
    if frame.is_empty():
        return {}
    moment = datetime.combine(day, ENTRY_AT)
    # Match visible_at == 09:31:00 to preserve 100% parity with backtest/runner.py:
    # qmt labels 09:30–09:31 as (ts=09:31, visible_at=09:31); paid labels it as
    # (ts=09:30, visible_at=09:31).  Because 09:25 auction features read only
    # tushare_daily.open (never bar_minute_1m), there is zero self-referential leakage.
    cond = pl.col("visible_at") == moment
    if strict:
        cond = cond & (pl.col("ts") >= moment - timedelta(minutes=1)) & (pl.col("ts") <= moment)
        if "volume" in frame.columns:
            cond = (
                cond
                & pl.col("volume").is_not_null()
                & pl.col("volume").cast(pl.Float64).is_finite()
                & (pl.col("volume") > 0)
            )
    rows = (
        frame.filter(cond)
        .sort(["symbol", "ts"])
        .group_by("symbol", maintain_order=True)
        .last()
    )
    return {
        row["symbol"]: MinuteBar(float(row["open"]), float(row["low"]))
        for row in rows.iter_rows(named=True)
        if row["open"] is not None and row["low"] is not None
        and math.isfinite(float(row["open"])) and math.isfinite(float(row["low"]))
        and float(row["open"]) > 0 and float(row["low"]) > 0
    }


def _decide_overnight_queue_entry(
    daily_row: dict[str, object],
    limit_up: float,
    *,
    queue_open_stress: float,
) -> tuple[float | None, str]:
    """Simulate an overnight limit-up queue order under conservative A-share rules."""
    opened = float(daily_row["open"])
    low = float(daily_row["low"])
    if low >= limit_up - SEALED_TOLERANCE:
        return None, "one_price_limit_unfillable"
    if opened < limit_up - SEALED_TOLERANCE:
        fill_px = _to_cents(opened * (1.0 + queue_open_stress))
        return min(fill_px, _to_cents(limit_up)), "filled_at_auction_open"
    return _to_cents(limit_up), "filled_at_limit_after_break"


def _decide_auction_gate_entry(
    row_index: int,
    symbol: str,
    day: date,
    daily_row: dict[str, object],
    limit_up: float,
    minute_bar: MinuteBar | None,
    *,
    config: OutcomeConfig,
    slippage: FixedRateSlippage,
    entry_rule: EntryFill,
) -> tuple[float | None, int, str]:
    """Simulate a 09:25 auction gap-gated limit order."""
    opened = float(daily_row["open"])
    pre_close = daily_row.get("pre_close")
    if pre_close is None or float(pre_close) <= 0:
        return None, 0, "missing_pre_close"
    if opened >= limit_up - SEALED_TOLERANCE:
        return None, 0, "opened_at_limit_up"
    gap = opened / float(pre_close) - 1.0
    if not (config.gap_min <= gap < config.gap_max):
        return None, 0, "auction_gap_outside_range"
    if config.max_gap_to_limit_ratio is not None and limit_up > float(pre_close):
        gap_ratio = (opened - float(pre_close)) / (limit_up - float(pre_close))
        if gap_ratio >= config.max_gap_to_limit_ratio:
            return None, 0, "auction_gap_ratio_above_limit"
    protect = min(_to_cents(opened * (1.0 + config.entry_price_buffer)), _to_cents(limit_up))
    qty = int(config.cash_per_slot / protect / 100) * 100
    if qty <= 0:
        return None, 0, "position_budget_below_one_lot"
    if minute_bar is not None:
        if minute_bar.low >= limit_up - SEALED_TOLERANCE:
            return None, 0, "sealed_at_entry_bar"
        order = Order(
            f"v2-{row_index}", Symbol.parse(symbol), Side.BUY, qty,
            OrderType.LIMIT, protect, datetime.combine(day, time(9, 30)),
        )
        decision = decide(entry_rule, order, opened, minute_bar, slippage)
        px = _to_cents(decision.price) if decision.price is not None else None
        return px, qty if px is not None else 0, decision.outcome
    if config.require_minute_entry:
        return None, 0, "missing_entry_minute"
    stressed = _to_cents(slippage.adjust(Side.BUY, opened) * (1.0 + config.cost_stress))
    if stressed > protect + 1e-6:
        return None, 0, "stressed_open_above_protect"
    return min(stressed, _to_cents(limit_up)), qty, "filled_open_stressed_fallback"


def _update_lot_mae(lot: _Lot, low_price: float | None) -> None:
    """Track corporate-action-adjusted equity MAE."""
    if low_price is None or low_price <= 0 or lot.committed <= 0:
        return
    eq_ret = (low_price * lot.qty + lot.cash_dividend_net) / lot.committed - 1.0
    if lot.min_equity_return is None or eq_ret < lot.min_equity_return:
        lot.min_equity_return = float(eq_ret)


def _empty_outcomes_frame(candidates: pl.DataFrame) -> pl.DataFrame:
    return candidates.with_columns(
        pl.lit(False).alias("outcome_filled"),
        pl.lit("").alias("outcome_fill_reason"),
        pl.lit(None, dtype=pl.Float64).alias("outcome_entry_price"),
        pl.lit(0, dtype=pl.Int64).alias("outcome_entry_qty"),
        pl.lit(None, dtype=pl.Float64).alias("outcome_net_return"),
        pl.lit(None, dtype=pl.Date).alias("outcome_exit_date"),
        pl.lit(None, dtype=pl.Float64).alias("outcome_exit_price"),
        pl.lit("").alias("outcome_exit_reason"),
        pl.lit(False).alias("outcome_sell_blocked"),
        pl.lit(None, dtype=pl.Int64).alias("outcome_holding_days"),
        pl.lit(None, dtype=pl.Float64).alias("outcome_mae"),
    )


def _minute_partition_path(warehouse: Path, day: date) -> Path:
    return warehouse / "bar_minute_1m" / f"year={day.year}" / f"date={day:%Y%m%d}" / "part.parquet"


_STRICT_REQUIRED_DAILY_TABLES: tuple[str, ...] = (
    "bar_daily",
    "daily_flags",
    "price_limit_daily",
    "security_status_daily",
)


def _has_corporate_actions_table(warehouse: Path) -> bool:
    return (warehouse / "corporate_actions" / "part.parquet").is_file()


def _resolve_sessions(
    warehouse: Path,
    first_target: date,
    last_target: date,
    config: OutcomeConfig,
    *,
    target_dates: set[date] | None = None,
    max_session: date | None = None,
) -> list[date]:
    if config.strict_completeness:
        cal_paths = list((Path(warehouse) / "trading_calendar").glob("year=*/part.parquet"))
        if not cal_paths:
            raise FileNotFoundError("authoritative trading_calendar is required for strict outcome settlement")
        # Common published watermark: minimum of max(dt) across all required daily tables so
        # a newer market_regime never advances sessions past unpublished bars/limits/status.
        table_maxes: list[date] = []
        for table in _STRICT_REQUIRED_DAILY_TABLES:
            t_paths = list((Path(warehouse) / table).glob("year=*/part.parquet"))
            if not t_paths:
                return []
            df_max = pl.scan_parquet(t_paths).select(pl.col("dt").max().alias("m")).collect()
            val = df_max["m"][0] if df_max.height else None
            if not isinstance(val, date):
                return []
            table_maxes.append(val)
        max_pub = min(table_maxes)
        if max_session is not None:
            max_pub = min(max_pub, max_session)
        if max_pub < first_target:
            return []

        cal_scan = pl.scan_parquet(cal_paths)
        cal_cols = set(cal_scan.collect_schema().names())
        if "exchange" in cal_cols:
            cal_scan = cal_scan.filter(pl.col("exchange") == "SSE")
        cal_df = (
            cal_scan
            .filter(pl.col("dt").is_between(first_target, max_pub))
            .select("dt", "is_open")
            .sort("dt")
            .collect()
        )
        cal_map: dict[date, bool | None] = {}
        for r in cal_df.iter_rows(named=True):
            dt_val = r["dt"]
            open_val = r["is_open"]
            if dt_val in cal_map and cal_map[dt_val] != open_val:
                raise ValueError(
                    f"conflicting trading_calendar status at {dt_val.isoformat()}"
                )
            cal_map[dt_val] = open_val
        # Fail-closed on any missing calendar day or null is_open in [first_target, max_pub].
        cur = first_target
        bounded: list[date] = []
        while cur <= max_pub:
            if cur not in cal_map or cal_map[cur] is None:
                raise ValueError(
                    f"incomplete trading_calendar coverage at {cur.isoformat()} (missing or null is_open)"
                )
            if bool(cal_map[cur]):
                bounded.append(cur)
            cur += timedelta(days=1)
        if not bounded:
            return []
        eligible_targets = [
            d for d in (target_dates if target_dates is not None else {last_target})
            if d in bounded
        ]
        if not eligible_targets:
            return []
        latest_in_window = max(eligible_targets)
        end_idx = min(len(bounded) - 1, bounded.index(latest_in_window) + config.max_hold_sessions)
        return bounded[: end_idx + 1]

    cal_paths = list((Path(warehouse) / "market_regime").glob("year=*/part.parquet"))
    if not cal_paths:
        raise FileNotFoundError("market_regime is required to enumerate trading sessions")
    all_sessions = sorted(
        pl.scan_parquet(cal_paths)
        .filter(pl.col("dt") >= first_target)
        .select("dt")
        .unique()
        .collect()["dt"]
        .to_list()
    )
    if not all_sessions:
        raise ValueError("no trading sessions available from target start")
    end_idx = min(
        len(all_sessions) - 1,
        (all_sessions.index(last_target) if last_target in all_sessions else len(all_sessions) - 1)
        + config.max_hold_sessions,
    )
    return all_sessions[: end_idx + 1]


def _load_chunk_tables(
    warehouse: Path,
    query: object,
    chunk_days: list[date],
    chunk_symbols: list[str],
    flags_paths: list[Path],
    status_paths: list[Path],
    *,
    strict_unique_keys: bool = False,
) -> tuple[
    dict[tuple[date, str], dict[str, object]],
    dict[tuple[date, str], dict[str, object]],
    dict[tuple[date, str], bool | None],
    dict[tuple[date, str], dict[str, object]],
]:
    def _index_rows(rows_df: pl.DataFrame, table_name: str) -> dict[tuple[date, str], dict[str, object]]:
        out: dict[tuple[date, str], dict[str, object]] = {}
        for r in rows_df.iter_rows(named=True):
            k = (r["dt"], r["symbol"])
            if strict_unique_keys and k in out and out[k] != r:
                raise ValueError(
                    f"conflicting {table_name} rows for {k[1]} on {k[0].isoformat()}"
                )
            out[k] = r
        return out

    c_first, c_last = chunk_days[0], chunk_days[-1]
    daily = query.bar_daily(  # type: ignore[attr-defined]
        chunk_symbols, c_first, c_last,
        columns=("symbol", "dt", "open", "high", "low", "close", "pre_close"),
    )
    daily_by_key = _index_rows(daily, "bar_daily")

    limits = query.price_limit_daily(chunk_symbols, c_first, c_last)  # type: ignore[attr-defined]
    limits_by_key = _index_rows(limits, "price_limit_daily")

    st_flags_by_key: dict[tuple[date, str], bool | None] = {}
    if flags_paths:
        fl_df = (
            pl.scan_parquet(flags_paths)
            .filter(
                pl.col("dt").is_between(c_first, c_last)
                & pl.col("symbol").is_in(chunk_symbols)
            )
            .select("dt", "symbol", "is_st")
            .collect()
        )
        st_flags_by_key = {
            (r["dt"], r["symbol"]): (None if r["is_st"] is None else bool(r["is_st"]))
            for r in fl_df.iter_rows(named=True)
        }

    status_by_key: dict[tuple[date, str], dict[str, object]] = {}
    if status_paths:
        st_df = (
            pl.scan_parquet(status_paths)
            .filter(
                pl.col("dt").is_between(c_first, c_last)
                & pl.col("symbol").is_in(chunk_symbols)
            )
            .collect()
        )
        status_by_key = _index_rows(st_df, "security_status_daily")

    return daily_by_key, limits_by_key, st_flags_by_key, status_by_key


def load_outcome_inputs(
    warehouse: Path,
    candidates: pl.DataFrame,
    config: OutcomeConfig = OutcomeConfig(),
    *,
    need_minutes: bool | None = None,
    minute_exit_policies: tuple[ExitPolicy, ...] | None = None,
    min_session: date | None = None,
    max_session: date | None = None,
    strict_unique_keys: bool = False,
) -> PreloadedOutcomeInputs:
    """Read bounded warehouse tables into memory so simulation can run outside warehouse lock."""
    required = {"prediction_date", "target_session", "symbol"}
    if missing := required - set(candidates.columns):
        raise ValueError(f"candidates miss required columns: {sorted(missing)}")
    wh_root = Path(warehouse)
    has_ca_table = _has_corporate_actions_table(wh_root)
    if candidates.is_empty():
        return PreloadedOutcomeInputs(
            sessions=[], daily_by_key={}, limits_by_key={}, st_flags_by_key={},
            status_by_key={}, actions_by_key={}, minute_by_day={},
            minute_partition_days=set(), has_minutes=False,
            has_corporate_actions_table=has_ca_table,
        )

    from qsys.data.query import WarehouseQuery
    from qsys.data.storage import Warehouse

    wh = Warehouse(wh_root)
    query = WarehouseQuery(wh)

    symbols = sorted(candidates["symbol"].unique().to_list())
    target_dates = set(candidates["target_session"].unique().to_list())
    first_target = min(target_dates)
    last_target = max(target_dates)
    assert isinstance(first_target, date) and isinstance(last_target, date)

    sessions = _resolve_sessions(
        wh_root, first_target, last_target, config,
        target_dates=target_dates, max_session=max_session,
    )
    if not sessions:
        return PreloadedOutcomeInputs(
            sessions=[], daily_by_key={}, limits_by_key={}, st_flags_by_key={},
            status_by_key={}, actions_by_key={}, minute_by_day={},
            minute_partition_days=set(), has_minutes=False,
            has_corporate_actions_table=has_ca_table,
        )

    flags_paths = list((wh_root / "daily_flags").glob("year=*/part.parquet"))
    status_paths = list((wh_root / "security_status_daily").glob("year=*/part.parquet"))

    # H3: only read warehouse days inside each target_session's actual holding window union
    # so sparse old+new batches never scan unrelated months in between.
    pos = {d: idx for idx, d in enumerate(sessions)}
    needed_set: set[date] = set()
    for t in target_dates:
        if t in pos:
            start_i = pos[t]
            end_i = min(len(sessions), start_i + config.max_hold_sessions + 1)
            needed_set.update(sessions[start_i:end_i])
    needed_days = sorted(
        d
        for d in needed_set
        if (min_session is None or d >= min_session)
        and (max_session is None or d <= max_session)
    )
    if not needed_days:
        return PreloadedOutcomeInputs(
            sessions=[], daily_by_key={}, limits_by_key={}, st_flags_by_key={},
            status_by_key={}, actions_by_key={}, minute_by_day={},
            minute_partition_days=set(), has_minutes=False,
            has_corporate_actions_table=has_ca_table,
        )

    # Split needed_days into contiguous sub-runs (gap <= 1 session) to avoid wide parquet ranges.
    daily_by_key: dict[tuple[date, str], dict[str, object]] = {}
    limits_by_key: dict[tuple[date, str], dict[str, object]] = {}
    st_flags_by_key: dict[tuple[date, str], bool | None] = {}
    status_by_key: dict[tuple[date, str], dict[str, object]] = {}
    sub_run: list[date] = []
    for d in needed_days:
        if sub_run and pos[d] - pos[sub_run[-1]] > 1:
            d_k, l_k, f_k, s_k = _load_chunk_tables(
                wh_root, query, sub_run, symbols, flags_paths, status_paths,
                strict_unique_keys=strict_unique_keys,
            )
            daily_by_key.update(d_k)
            limits_by_key.update(l_k)
            st_flags_by_key.update(f_k)
            status_by_key.update(s_k)
            sub_run = [d]
        else:
            sub_run.append(d)
    if sub_run:
        d_k, l_k, f_k, s_k = _load_chunk_tables(
            wh_root, query, sub_run, symbols, flags_paths, status_paths,
            strict_unique_keys=strict_unique_keys,
        )
        daily_by_key.update(d_k)
        limits_by_key.update(l_k)
        st_flags_by_key.update(f_k)
        status_by_key.update(s_k)

    actions = query.corporate_actions(symbols) if has_ca_table else pl.DataFrame()
    if not actions.is_empty() and "ex_date" in actions.columns:
        if min_session is not None:
            actions = actions.filter(pl.col("ex_date") >= min_session)
        if max_session is not None:
            actions = actions.filter(pl.col("ex_date") <= max_session)
    actions_by_key: dict[tuple[date, str], dict[str, object]] = {}
    for r in actions.iter_rows(named=True):
        k = (r["ex_date"], r["symbol"])
        if strict_unique_keys and k in actions_by_key and actions_by_key[k] != r:
            raise ValueError(
                f"conflicting corporate_actions rows for {k[1]} on {k[0].isoformat()}"
            )
        actions_by_key[k] = r

    has_minutes = bool(minute_bar_files(wh_root))
    minute_by_day: dict[date, pl.DataFrame] = {}
    minute_partition_days: set[date] = set()
    corrupt_minute_partition_days: set[date] = set()
    effective_policies = (
        minute_exit_policies if minute_exit_policies is not None else (config.exit_policy,)
    )
    load_minutes = (
        need_minutes
        if need_minutes is not None
        else (
            config.entry_mode == "auction_limit_gate"
            or any(exit_policy_requires_minutes(p) for p in effective_policies)
        )
    )
    minute_end_time, minute_cols = resolve_minute_query_spec(
        effective_policies,
        strict_completeness=config.strict_completeness,
    )
    read_by_visible = "two_stage_limit_hold_next_min" in effective_policies
    if load_minutes and (has_minutes or read_by_visible):
        for day in needed_days:
            part = _minute_partition_path(wh_root, day)
            part_exists, probe_corrupt = _probe_minute_partition(part, wh_root)
            if probe_corrupt:
                minute_partition_days.add(day)
                corrupt_minute_partition_days.add(day)
                minute_by_day[day] = pl.DataFrame()
                continue
            if not part_exists:
                continue
            minute_partition_days.add(day)
            day_frame, day_corrupt = _load_day_minute_bars(
                wh_root,
                query,
                day,
                symbols,
                minute_end_time,
                minute_cols,
                read_by_visible_at=read_by_visible,
            )
            minute_by_day[day] = day_frame
            if day_corrupt:
                corrupt_minute_partition_days.add(day)

    return PreloadedOutcomeInputs(
        sessions=sessions,
        daily_by_key=daily_by_key,
        limits_by_key=limits_by_key,
        st_flags_by_key=st_flags_by_key,
        status_by_key=status_by_key,
        actions_by_key=actions_by_key,
        minute_by_day=minute_by_day,
        minute_partition_days=minute_partition_days,
        has_minutes=has_minutes,
        has_corporate_actions_table=has_ca_table,
        corrupt_minute_partition_days=corrupt_minute_partition_days,
        next_min_minutes_loaded=bool(load_minutes and read_by_visible),
    )


def _simulate_day(
    day: date,
    *,
    entering: pl.DataFrame | None,
    active: list[_Lot],
    results: list[dict[str, object]],
    positions: dict[date, int],
    daily_by_key: dict[tuple[date, str], dict[str, object]],
    limits_by_key: dict[tuple[date, str], dict[str, object]],
    st_flags_by_key: dict[tuple[date, str], bool | None],
    status_by_key: dict[tuple[date, str], dict[str, object]],
    actions_by_key: dict[tuple[date, str], dict[str, object]],
    minute: pl.DataFrame,
    minute_partition_present: bool,
    has_corporate_actions_table: bool,
    config: OutcomeConfig,
    fee_model: AShareFeeModel,
    slippage: FixedRateSlippage,
    entry_rule: EntryFill,
    minute_partition_corrupt: bool = False,
) -> list[_Lot]:
    def _settle_lot(lot: _Lot, exit_price: float, exit_day: date, exit_reason: str) -> None:
        result = results[lot.row_index]
        exit_px = _to_cents(exit_price)
        sell_gross = exit_px * lot.qty
        proceeds = (
            sell_gross
            - fee_model.fee_for(Side.SELL, sell_gross)
            + lot.cash_dividend_net
        )
        net_return = proceeds / lot.committed - 1.0
        result["outcome_net_return"] = float(net_return)
        result["outcome_exit_date"] = exit_day
        result["outcome_exit_price"] = float(exit_px)
        result["outcome_exit_reason"] = exit_reason
        result["outcome_sell_blocked"] = lot.sell_blocked
        result["outcome_holding_days"] = positions[exit_day] - positions[lot.entry_date]
        result["outcome_mae"] = lot.min_equity_return

    is_next_min_policy = config.exit_policy == "two_stage_limit_hold_next_min"
    if is_next_min_policy:
        causal_1125 = _exact_causal_minute_bars(minute, day, CHECK_1125, require_full_ohlc=True)
        causal_1126 = _exact_causal_minute_bars(minute, day, EXEC_1126, require_full_ohlc=False)
        causal_1425 = _exact_causal_minute_bars(
            minute, day, CHECK_1425, min_time=AFTERNOON_START, require_full_ohlc=True,
        )
        causal_1426 = _exact_causal_minute_bars(
            minute, day, EXEC_1426, min_time=AFTERNOON_START, require_full_ohlc=False,
        )
        causal_1500 = _exact_causal_minute_bars(
            minute, day, time(15, 0), min_time=AFTERNOON_START, require_full_ohlc=True,
        )
        low_to_1125, corrupt_to_1125 = _intraday_min_low_before_exec(
            minute, day, CHECK_1125, limits_by_key,
        )
        low_to_1425, corrupt_to_1425 = _intraday_min_low_before_exec(
            minute, day, CHECK_1425, limits_by_key,
        )
        # #824 H-3: Coarse fail-closed invariant — any row for a symbol anywhere in the
        # full-day minute partition (09:30..15:00, including zero-vol or corrupt rows)
        # disqualifies it from being treated as full-day suspended.
        symbols_with_minute_activity: set[str] = (
            set(str(s) for s in minute["symbol"].to_list())
            if (not minute.is_empty() and "symbol" in minute.columns)
            else set()
        )
        prices_1125: dict[str, float] = {}
        prices_1425: dict[str, float] = {}
    else:
        causal_1125 = {}
        causal_1126 = {}
        causal_1425 = {}
        causal_1426 = {}
        causal_1500 = {}
        low_to_1125 = {}
        low_to_1425 = {}
        corrupt_to_1125 = set()
        corrupt_to_1425 = set()
        symbols_with_minute_activity = set()
        prices_1125 = (
            _exact_checkpoint_prices(minute, day, CHECK_1125)
            if config.strict_completeness
            else _latest_prices(minute, day, CHECK_1125)
        )
        # P1-6: 14:25 checkpoint requires an afternoon bar (>= 13:00); never reuse 11:30.
        prices_1425 = (
            _exact_checkpoint_prices(minute, day, CHECK_1425, min_time=AFTERNOON_START)
            if config.strict_completeness
            else _latest_prices(minute, day, CHECK_1425, min_time=AFTERNOON_START)
        )

    remaining: list[_Lot] = []
    for lot in active:
        daily_row = daily_by_key.get((day, lot.symbol))
        limit = limits_by_key.get((day, lot.symbol))
        st_day = status_by_key.get((day, lot.symbol))
        action = actions_by_key.get((day, lot.symbol))

        if config.strict_completeness:
            if not has_corporate_actions_table:
                results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue
            if (
                st_day is None
                or st_day.get("is_suspended") is None
                or st_day.get("is_delisting") is None
            ):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue
            if action is not None:
                raw_cash = action.get("cash_per_share")
                raw_stock = action.get("stock_per_share")
                raw_rights = action.get("rights_per_share")
                if (
                    raw_cash is None
                    or raw_stock is None
                    or raw_rights is None
                    or not math.isfinite(float(raw_cash))
                    or not math.isfinite(float(raw_stock))
                    or not math.isfinite(float(raw_rights))
                    or float(raw_rights) != 0.0
                ):
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                cash_ps = float(raw_cash)
                stock_ps = float(raw_stock)
                if not math.isfinite(1.0 + stock_ps) or (1.0 + stock_ps) <= 0.0:
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                if lot.last_known_price > 0:
                    adj_ref = (lot.last_known_price - cash_ps) / (1.0 + stock_ps)
                    if not math.isfinite(adj_ref) or adj_ref <= 0:
                        results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                        results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                        results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                        continue
                    if daily_row is not None:
                        pre_c = daily_row.get("pre_close")
                        if pre_c is None or not math.isfinite(float(pre_c)) or float(pre_c) <= 0:
                            results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                            results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                            results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                            continue
                        if abs(float(pre_c) - adj_ref) > 0.015:
                            results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                            results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                            results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                            continue
            elif daily_row is not None:
                pre_c = daily_row.get("pre_close")
                if pre_c is None or not math.isfinite(float(pre_c)) or float(pre_c) <= 0:
                    results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                # Reconcile pre_close against last_known_price across both consecutive days and
                # multi-day suspensions; any >= 0.01 CNY ex-dividend/ex-rights drop fails closed.
                jump_tol = (0.005 + 1e-9) if is_next_min_policy else 0.005
                if lot.last_known_price > 0 and abs(float(pre_c) - lot.last_known_price) > jump_tol:
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue

        if action is not None:
            if is_next_min_policy:
                # #824 H-1: Under next-min policy, fail closed on NULL/negative/rights/overflow/
                # inconsistent corporate actions.
                raw_cash = action.get("cash_per_share")
                raw_stock = action.get("stock_per_share")
                raw_rights = action.get("rights_per_share")
                if raw_cash is None or raw_stock is None or raw_rights is None:
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                cash_ps = float(raw_cash)
                stock_ps = float(raw_stock)
                rights_ps = float(raw_rights)
                if (
                    not math.isfinite(cash_ps)
                    or not math.isfinite(stock_ps)
                    or not math.isfinite(rights_ps)
                    or cash_ps < 0.0
                    or stock_ps < 0.0
                    or rights_ps != 0.0
                    or not math.isfinite(1.0 + stock_ps)
                    or (1.0 + stock_ps) <= 0.0
                ):
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                delta_qty_f = lot.qty * stock_ps
                if not math.isfinite(delta_qty_f) or abs(delta_qty_f) > 1e15:
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                new_qty = lot.qty + int(delta_qty_f)
                if new_qty <= 0:
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                if lot.last_known_price > 0:
                    adj_ref = (lot.last_known_price - cash_ps) / (1.0 + stock_ps)
                    if not math.isfinite(adj_ref) or adj_ref <= 0.0:
                        results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                        results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                        results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                        continue
                    if daily_row is not None and _is_finite_positive(daily_row.get("pre_close")):
                        tol = 0.005 + 1e-9 if (cash_ps == 0.0 and stock_ps == 0.0) else 0.015
                        if abs(float(daily_row["pre_close"]) - adj_ref) > tol:
                            results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                            results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                            results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                            continue
                gross_div = lot.qty * cash_ps
                if not math.isfinite(gross_div):
                    results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                lot.cash_dividend_net += gross_div * (1.0 - SHORT_TERM_DIVIDEND_TAX_RATE)
                lot.qty = new_qty
                if lot.last_known_price > 0:
                    lot.last_known_price = max(0.01, (lot.last_known_price - cash_ps) / (1.0 + stock_ps))
            else:
                # Legacy policies preserve exact baseline corporate-action behavior (P1-5).
                cash_ps = float(action.get("cash_per_share") or 0.0)
                stock_ps = float(action.get("stock_per_share") or 0.0)
                gross_div = lot.qty * cash_ps
                lot.cash_dividend_net += gross_div * (1.0 - SHORT_TERM_DIVIDEND_TAX_RATE)
                lot.qty += int(lot.qty * stock_ps)
                if lot.last_known_price > 0 and (1.0 + stock_ps) > 0:
                    lot.last_known_price = max(0.01, (lot.last_known_price - cash_ps) / (1.0 + stock_ps))
        elif is_next_min_policy and daily_row is not None and lot.last_known_price > 0:
            # #824 H-1: Even in non-strict mode, next-min policy fails closed on unrecorded
            # ex-dividend/ex-rights jumps between last_known_price and today's pre_close.
            raw_pre = daily_row.get("pre_close")
            if not _is_finite_positive(raw_pre):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue
            if abs(float(raw_pre) - lot.last_known_price) > (0.005 + 1e-9):
                results[lot.row_index]["outcome_exit_reason"] = "missing_corporate_action"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue
        held_days = positions[day] - positions[lot.entry_date]

        if is_next_min_policy:
            # #824: Strict causal next-minute exit branch.
            # Evaluates 11:25->11:26 and 14:25->14:26 BEFORE touching daily close/low so
            # intraday exits never depend on EOD close or absorb post-exit intraday lows.
            is_susp = bool(st_day is not None and st_day.get("is_suspended") is True)
            if daily_row is None:
                # #824 H-1/H-3: Full-day suspension requires is_suspended=True, missing daily_row,
                # non-corrupt minute partition, no row-level corrupt bars, AND zero minute activity.
                if (
                    not is_susp
                    or minute_partition_corrupt
                    or lot.symbol in symbols_with_minute_activity
                    or lot.symbol in corrupt_to_1425
                ):
                    results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                if held_days >= config.max_hold_sessions:
                    lot.sell_blocked = True
                    mtm_px = max(0.01, lot.last_known_price * (1.0 - config.forced_mtm_haircut))
                    _settle_lot(lot, mtm_px, day, "forced_mark_to_market")
                else:
                    remaining.append(lot)
                continue

            pre_c_raw = daily_row.get("pre_close")
            up_raw = limit.get("limit_up") if limit is not None else None
            down_raw = limit.get("limit_down") if limit is not None else None
            limit_pre_raw = limit.get("pre_close") if limit is not None else None
            if (
                not _is_finite_positive(pre_c_raw)
                or not _is_finite_positive(limit_pre_raw)
                or not _is_finite_positive(up_raw)
                or not _is_finite_positive(down_raw)
                or float(down_raw) >= float(up_raw)
                or not minute_partition_present
                or minute_partition_corrupt
            ):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue

            pre_c_val = float(pre_c_raw)
            limit_pre_val = float(limit_pre_raw)
            up, down = float(up_raw), float(down_raw)
            # #824 H-2/H-4: Enforce strict pre_close consistency (with 1e-9 float guard for 0.005)
            # and strict containment down <= pre_close <= up on both daily and limit tables.
            if (
                not (down <= pre_c_val <= up)
                or not (down <= limit_pre_val <= up)
                or abs(limit_pre_val - pre_c_val) > (0.005 + 1e-9)
            ):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue

            down_cents = _to_cents(down)

            def _in_price_band(px: float) -> bool:
                return (down - 1e-9) <= px <= (up + 1e-9)

            # Checkpoint 1: 11:25 decision -> 11:26 next-minute open execution.
            b1125 = causal_1125.get(lot.symbol)
            if b1125 is None or not _in_price_band(b1125.close):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue

            settled_intraday = False
            if b1125.close > pre_c_val and b1125.close < up - SEALED_TOLERANCE:
                b1126 = causal_1126.get(lot.symbol)
                if (
                    b1126 is None
                    or not _in_price_band(b1126.open)
                    or lot.symbol in corrupt_to_1125
                ):
                    results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                if b1126.open <= down + SEALED_TOLERANCE:
                    # Conservative causal rule: opening at limit-down on the execution bar
                    # is treated as sell-blocked without peeking at subsequent bar high.
                    lot.sell_blocked = True
                else:
                    _update_lot_mae(lot, low_to_1125.get(lot.symbol))
                    _update_lot_mae(lot, b1126.open)
                    exit_px = max(down_cents, _to_cents(slippage.adjust(Side.SELL, b1126.open)))
                    _settle_lot(lot, exit_px, day, "two_stage_1125_next_min_exit")
                    settled_intraday = True

            if settled_intraday:
                continue

            # Checkpoint 2: 14:25 decision -> 14:26 next-minute open execution.
            b1425 = causal_1425.get(lot.symbol)
            if b1425 is None or not _in_price_band(b1425.close):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue

            if b1425.close < up - SEALED_TOLERANCE:
                b1426 = causal_1426.get(lot.symbol)
                if (
                    b1426 is None
                    or not _in_price_band(b1426.open)
                    or lot.symbol in corrupt_to_1425
                ):
                    results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                if b1426.open <= down + SEALED_TOLERANCE:
                    lot.sell_blocked = True
                else:
                    _update_lot_mae(lot, low_to_1425.get(lot.symbol))
                    _update_lot_mae(lot, b1426.open)
                    exit_px = max(down_cents, _to_cents(slippage.adjust(Side.SELL, b1426.open)))
                    _settle_lot(lot, exit_px, day, "two_stage_1425_next_min_exit")
                    continue

            # Held through both intraday checkpoints: now EOD close is required.
            # Note (#824 B2/H-3/H-4): Corrupt intraday bars still fail closed here;
            # strict session watermarks in _resolve_sessions still follow daily table publication.
            if lot.symbol in corrupt_to_1425 or not _is_finite_positive(daily_row.get("close")):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue

            closed_px = float(daily_row["close"])
            raw_daily_low = daily_row.get("low")
            # #824 H-5: EOD daily close & low use strict [down - 1e-9, up + 1e-9] bounds
            # (never widened by SEALED_TOLERANCE) so out-of-band lows never enter MAE.
            def _in_strict_eod_band(px: float) -> bool:
                return (down - 1e-9) <= px <= (up + 1e-9)

            if (
                not _in_strict_eod_band(closed_px)
                or not _is_finite_positive(raw_daily_low)
                or not _in_strict_eod_band(float(raw_daily_low))
                or float(raw_daily_low) > closed_px + 1e-9
            ):
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue
            _update_lot_mae(lot, float(raw_daily_low))
            lot.last_known_price = closed_px
            lot.last_known_day = day

            if held_days >= config.max_hold_sessions:
                # #824 H4/R9/R10: Maturity close exit requires both non-limit-down close AND
                # schema/price-band-valid 15:00 closing-minute volume>0 evidence; corrupt 15:00
                # fails closed as missing_exit_data, absent 15:00 or limit-down falls back to MTM.
                b1500 = causal_1500.get(lot.symbol)
                if b1500 is not None and not (_in_price_band(b1500.low) and _in_price_band(b1500.high)):
                    results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                if closed_px <= down + SEALED_TOLERANCE or b1500 is None:
                    lot.sell_blocked = True
                    base_px = min(closed_px, down) if closed_px <= down + SEALED_TOLERANCE else closed_px
                    mtm_px = max(0.01, base_px * (1.0 - config.forced_mtm_haircut))
                    _settle_lot(lot, mtm_px, day, "forced_mark_to_market")
                else:
                    exit_px = max(down_cents, _to_cents(slippage.adjust(Side.SELL, closed_px)))
                    _settle_lot(lot, exit_px, day, "max_hold_close_exit")
            else:
                remaining.append(lot)
            continue

        if daily_row is not None:
            # For next_open exits, avoid counting post-exit intraday lows on the exit day.
            if config.exit_policy != "next_open" and _is_finite_positive(daily_row.get("low")):
                _update_lot_mae(lot, float(daily_row["low"]))
            if _is_finite_positive(daily_row.get("close")):
                lot.last_known_price = float(daily_row["close"])
                lot.last_known_day = day

        missing_price_fields = (
            daily_row is None
            or limit is None
            or not _is_finite_positive(daily_row.get("open"))
            or not _is_finite_positive(daily_row.get("close"))
            or not _is_finite_positive(limit.get("limit_up"))
            or not _is_finite_positive(limit.get("limit_down"))
        )
        if missing_price_fields:
            is_susp = bool(st_day is not None and st_day.get("is_suspended") is True)
            # In strict mode, only a true full-day suspension (no daily bar at all) may carry over;
            # an intraday halt that produced a daily bar but lacks limits is incomplete data.
            can_carry_suspended = is_susp and (not config.strict_completeness or daily_row is None)
            if not can_carry_suspended:
                # P0-2: missing bar/limit for a non-suspended stock means warehouse data
                # is incomplete — never skip forward to a later day's price.
                results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                continue
            if held_days >= config.max_hold_sessions:
                lot.sell_blocked = True
                mtm_px = max(0.01, lot.last_known_price * (1.0 - config.forced_mtm_haircut))
                _settle_lot(lot, mtm_px, day, "forced_mark_to_market")
            else:
                remaining.append(lot)
            continue

        up, down = float(limit["limit_up"]), float(limit["limit_down"])
        exit_price: float | None = None
        exit_reason = ""
        if config.exit_policy == "next_open":
            opened = float(daily_row["open"])
            if opened <= down + SEALED_TOLERANCE:
                lot.sell_blocked = True
                if daily_row["low"] is not None:
                    _update_lot_mae(lot, float(daily_row["low"]))
            else:
                _update_lot_mae(lot, opened)
                exit_price = slippage.adjust(Side.SELL, opened)
                exit_reason = "next_open_exit"
        else:
            p1125 = prices_1125.get(lot.symbol)
            p1425 = prices_1425.get(lot.symbol)
            previous = daily_row.get("pre_close")
            if config.strict_completeness:
                # Per-symbol strict checkpoints: require exact 11:25 bar before evaluating 11:25;
                # if 11:25 triggers exit, settle immediately; otherwise require exact 14:25 bar.
                if not minute_partition_present or p1125 is None or previous is None:
                    results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                    results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                    results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                    continue
                if p1125 > float(previous) and p1125 < up - SEALED_TOLERANCE:
                    exit_price = slippage.adjust(Side.SELL, p1125)
                    exit_reason = "two_stage_1125_exit"
                else:
                    if p1425 is None:
                        results[lot.row_index]["outcome_exit_reason"] = "missing_exit_data"
                        results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                        results[lot.row_index]["outcome_mae"] = lot.min_equity_return
                        continue
                    if p1425 < up - SEALED_TOLERANCE:
                        if p1425 <= down + SEALED_TOLERANCE:
                            lot.sell_blocked = True
                        else:
                            exit_price = slippage.adjust(Side.SELL, p1425)
                            exit_reason = "two_stage_1425_exit"
            elif (
                p1125 is not None
                and previous is not None
                and p1125 > float(previous)
                and p1125 < up - SEALED_TOLERANCE
            ):
                exit_price = slippage.adjust(Side.SELL, p1125)
                exit_reason = "two_stage_1125_exit"
            elif p1425 is not None:
                if p1425 < up - SEALED_TOLERANCE:
                    if p1425 <= down + SEALED_TOLERANCE:
                        lot.sell_blocked = True
                    else:
                        exit_price = slippage.adjust(Side.SELL, p1425)
                        exit_reason = "two_stage_1425_exit"
            else:
                closed = float(daily_row["close"])
                if closed < up - SEALED_TOLERANCE:
                    if closed <= down + SEALED_TOLERANCE:
                        lot.sell_blocked = True
                    else:
                        exit_price = slippage.adjust(Side.SELL, closed)
                        exit_reason = "two_stage_daily_close_fallback"

        if exit_price is not None:
            _settle_lot(lot, exit_price, day, exit_reason)
            continue

        # P0-3 + P2 + #797: cap held positions at max_hold_sessions; distinguish limit-down
        # lock-in (including late-day collapse after 14:25 limit-up hold) from tradeable close exit.
        if held_days >= config.max_hold_sessions:
            closed_px = float(daily_row["close"])
            if lot.sell_blocked or closed_px <= down + SEALED_TOLERANCE:
                lot.sell_blocked = True
                base_px = min(closed_px, down)
                mtm_px = max(0.01, base_px * (1.0 - config.forced_mtm_haircut))
                _settle_lot(lot, mtm_px, day, "forced_mark_to_market")
            else:
                _settle_lot(
                    lot,
                    slippage.adjust(Side.SELL, closed_px),
                    day,
                    "max_hold_close_exit",
                )
        else:
            remaining.append(lot)

    if entering is None:
        return remaining

    if is_next_min_policy:
        # #824: Entry-day gating uses ONLY causal bars <= 09:31 (never future >09:31 bars).
        _, corrupt_to_0931 = _intraday_min_low_before_exec(minute, day, ENTRY_AT, limits_by_key)
        causal_entry_bars = _exact_causal_minute_bars(minute, day, ENTRY_AT, require_full_ohlc=True)
        entry_minutes: dict[str, MinuteBar] = {
            sym: MinuteBar(b.open, b.low)
            for sym, b in causal_entry_bars.items()
            if sym not in corrupt_to_0931
        }
    else:
        entry_minutes = _entry_minutes(minute, day, strict=config.strict_completeness)
    effective_entry_cfg = (
        replace(config, require_minute_entry=True, strict_completeness=True)
        if config.strict_completeness and not config.require_minute_entry
        else config
    )
    for row in entering.iter_rows(named=True):
        idx = int(row["row_index"])
        result = results[idx]
        symbol = str(row["symbol"])
        st_row = status_by_key.get((day, symbol))
        st_flag = st_flags_by_key.get((day, symbol))
        daily_row = daily_by_key.get((day, symbol))
        limit = limits_by_key.get((day, symbol))
        if config.strict_completeness:
            if (
                st_row is None
                or st_row.get("is_suspended") is None
                or st_row.get("is_delisting") is None
            ):
                result["outcome_fill_reason"] = "missing_status_or_flags"
                continue
            # Full-day suspension (no daily bar) or delisting without daily bar cannot fill;
            # an intraday halt (is_suspended=True WITH a daily bar) proceeds to normal price checks.
            if daily_row is None and (
                st_row.get("is_suspended") is True or st_row.get("is_delisting") is True
            ):
                result["outcome_fill_reason"] = "suspended_or_delisting"
                continue
            if st_row.get("is_delisting") is True:
                result["outcome_fill_reason"] = "suspended_or_delisting"
                continue
        elif st_row is not None and (
            st_row.get("is_suspended") or st_row.get("is_delisting")
        ):
            result["outcome_fill_reason"] = "suspended_or_delisting"
            continue
        if config.strict_completeness and st_flag is None:
            result["outcome_fill_reason"] = "missing_status_or_flags"
            continue
        if bool(st_flag):
            result["outcome_fill_reason"] = "st_on_target_session"
            continue
        if is_next_min_policy and minute_partition_corrupt:
            result["outcome_fill_reason"] = "missing_entry_minute"
            continue
        is_next_min_auction = is_next_min_policy and effective_entry_cfg.entry_mode == "auction_limit_gate"
        if is_next_min_auction:
            # #824 H-2: Auction entry under next-min policy only requires pre-open / open fields,
            # never entry-day EOD low or close.
            if (
                daily_row is None
                or limit is None
                or not _is_finite_positive(daily_row.get("open"))
                or not _is_finite_positive(daily_row.get("pre_close"))
                or not _is_finite_positive(limit.get("limit_up"))
                or not _is_finite_positive(limit.get("limit_down"))
            ):
                result["outcome_fill_reason"] = "missing_daily_or_limit"
                continue
        elif (
            daily_row is None
            or limit is None
            or not _is_finite_positive(daily_row.get("open"))
            or not _is_finite_positive(daily_row.get("low"))
            or not _is_finite_positive(limit.get("limit_up"))
            or (
                config.strict_completeness
                and (
                    not _is_finite_positive(daily_row.get("close"))
                    or not _is_finite_positive(daily_row.get("pre_close"))
                    or not _is_finite_positive(limit.get("limit_down"))
                )
            )
        ):
            result["outcome_fill_reason"] = "missing_daily_or_limit"
            continue
        limit_up = float(limit["limit_up"])
        if is_next_min_policy:
            ld_raw = limit.get("limit_down")
            op_val = float(daily_row["open"])
            if (
                not _is_finite_positive(ld_raw)
                or float(ld_raw) >= limit_up
                or op_val < float(ld_raw) - 1e-9
                or op_val > limit_up + 1e-9
            ):
                result["outcome_fill_reason"] = "missing_daily_or_limit"
                continue
            ld_val = float(ld_raw)
            if effective_entry_cfg.entry_mode == "overnight_limit_queue":
                hi_raw = daily_row.get("high")
                cl_raw = daily_row.get("close")
                lw_val = float(daily_row["low"])
                if (
                    not _is_finite_positive(hi_raw)
                    or not _is_finite_positive(cl_raw)
                    or not (lw_val <= op_val <= float(hi_raw) and lw_val <= float(cl_raw) <= float(hi_raw))
                    or lw_val < ld_val - 1e-9
                    or float(hi_raw) > limit_up + 1e-9
                ):
                    result["outcome_fill_reason"] = "missing_daily_or_limit"
                    continue
        if effective_entry_cfg.entry_mode == "overnight_limit_queue":
            price, reason = _decide_overnight_queue_entry(
                daily_row, limit_up, queue_open_stress=effective_entry_cfg.queue_open_stress,
            )
            qty = int(effective_entry_cfg.cash_per_slot / limit_up / 100) * 100 if price is not None else 0
            if price is not None and qty <= 0:
                price, reason = None, "position_budget_below_one_lot"
        else:
            if is_next_min_policy:
                if not minute_partition_present or minute_partition_corrupt:
                    result["outcome_fill_reason"] = "missing_entry_minute"
                    continue
                entry_bar = entry_minutes.get(symbol)
                if entry_bar is None:
                    result["outcome_fill_reason"] = "missing_entry_minute"
                    continue
            else:
                entry_bar = entry_minutes.get(symbol) if (not config.strict_completeness or minute_partition_present) else None
            price, qty, reason = _decide_auction_gate_entry(
                idx, symbol, day, daily_row, limit_up, entry_bar,
                config=effective_entry_cfg, slippage=slippage, entry_rule=entry_rule,
            )
        result["outcome_fill_reason"] = reason
        if price is None or qty <= 0:
            continue
        gross = price * qty
        committed = gross + fee_model.fee_for(Side.BUY, gross)
        result.update({
            "outcome_filled": True,
            "outcome_entry_price": float(price),
            "outcome_entry_qty": int(qty),
        })
        entry_last_px = float(daily_row["close"]) if _is_finite_positive(daily_row.get("close")) else float(price)
        lot = _Lot(
            idx, symbol, day, float(price), int(qty), float(committed),
            last_known_price=entry_last_px, last_known_day=day,
        )
        # P1-6: include entry-day intraday low in MAE so broken-board crashes are captured.
        if _is_finite_positive(daily_row.get("low")):
            _update_lot_mae(lot, float(daily_row["low"]))
        remaining.append(lot)

    return remaining


def _finalize_outcomes(
    indexed: pl.DataFrame,
    results: list[dict[str, object]],
    active: list[_Lot],
    sessions: list[date],
    positions: dict[date, int],
    config: OutcomeConfig,
    fee_model: AShareFeeModel,
) -> pl.DataFrame:
    if sessions:
        last_day = sessions[-1]
        for lot in active:
            held_days = positions[last_day] - positions[lot.entry_date]
            if held_days >= config.max_hold_sessions:
                mtm_px = max(0.01, lot.last_known_price * (1.0 - config.forced_mtm_haircut))
                exit_px = _to_cents(mtm_px)
                sell_gross = exit_px * lot.qty
                proceeds = (
                    sell_gross
                    - fee_model.fee_for(Side.SELL, sell_gross)
                    + lot.cash_dividend_net
                )
                result = results[lot.row_index]
                result["outcome_net_return"] = float(proceeds / lot.committed - 1.0)
                result["outcome_exit_date"] = last_day
                result["outcome_exit_price"] = float(exit_px)
                result["outcome_exit_reason"] = "forced_mark_to_market"
                result["outcome_sell_blocked"] = lot.sell_blocked
                result["outcome_holding_days"] = positions[last_day] - positions[lot.entry_date]
                result["outcome_mae"] = lot.min_equity_return
            else:
                results[lot.row_index]["outcome_exit_reason"] = "window_end_unclosed"
                results[lot.row_index]["outcome_sell_blocked"] = lot.sell_blocked
                results[lot.row_index]["outcome_mae"] = lot.min_equity_return

    outcomes_df = pl.DataFrame(results, schema_overrides={
        "outcome_entry_price": pl.Float64,
        "outcome_net_return": pl.Float64,
        "outcome_exit_date": pl.Date,
        "outcome_exit_price": pl.Float64,
        "outcome_holding_days": pl.Int64,
        "outcome_mae": pl.Float64,
    })
    return indexed.join(outcomes_df, on="row_index", how="left", validate="1:1").drop("row_index")


def evaluate_outcome_inputs(
    candidates: pl.DataFrame,
    inputs: PreloadedOutcomeInputs,
    config: OutcomeConfig = OutcomeConfig(),
) -> pl.DataFrame:
    """Pure in-memory outcome simulation using preloaded warehouse inputs (lock-free)."""
    required = {"prediction_date", "target_session", "symbol"}
    if missing := required - set(candidates.columns):
        raise ValueError(f"candidates miss required columns: {sorted(missing)}")
    if candidates.is_empty():
        return _empty_outcomes_frame(candidates)

    indexed = candidates.with_row_index("row_index")
    by_day = {
        key[0]: group
        for key, group in indexed.partition_by(
            "target_session", as_dict=True, maintain_order=True
        ).items()
    }
    results = [{
        "row_index": int(r["row_index"]),
        "outcome_filled": False,
        "outcome_fill_reason": "not_evaluated",
        "outcome_entry_price": None,
        "outcome_entry_qty": 0,
        "outcome_net_return": None,
        "outcome_exit_date": None,
        "outcome_exit_price": None,
        "outcome_exit_reason": "",
        "outcome_sell_blocked": False,
        "outcome_holding_days": None,
        "outcome_mae": None,
    } for r in indexed.iter_rows(named=True)]

    fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )
    slippage = FixedRateSlippage(config.slippage_rate)
    entry_rule = EntryFill(
        EntryFillMode.CONTINUOUS, minute_at=ENTRY_AT,
        price_stress=config.cost_stress, fallback_on_missing=False,
    )
    positions = {day: idx for idx, day in enumerate(inputs.sessions)}
    active: list[_Lot] = []

    if config.exit_policy == "two_stage_limit_hold_next_min" and not inputs.next_min_minutes_loaded:
        for res in results:
            res["outcome_fill_reason"] = "missing_entry_minute"
        return _finalize_outcomes(indexed, results, [], inputs.sessions, positions, config, fee_model)

    for day in inputs.sessions:
        active = _simulate_day(
            day,
            entering=by_day.get(day),
            active=active,
            results=results,
            positions=positions,
            daily_by_key=inputs.daily_by_key,
            limits_by_key=inputs.limits_by_key,
            st_flags_by_key=inputs.st_flags_by_key,
            status_by_key=inputs.status_by_key,
            actions_by_key=inputs.actions_by_key,
            minute=inputs.minute_by_day.get(day, pl.DataFrame()),
            minute_partition_present=(day in inputs.minute_partition_days),
            minute_partition_corrupt=(
                (day in inputs.corrupt_minute_partition_days)
                or (
                    config.exit_policy == "two_stage_limit_hold_next_min"
                    and not inputs.next_min_minutes_loaded
                )
            ),
            has_corporate_actions_table=inputs.has_corporate_actions_table,
            config=config,
            fee_model=fee_model,
            slippage=slippage,
            entry_rule=entry_rule,
        )

    return _finalize_outcomes(indexed, results, active, inputs.sessions, positions, config, fee_model)


def label_counterfactual_outcomes(
    warehouse: Path,
    candidates: pl.DataFrame,
    config: OutcomeConfig = OutcomeConfig(),
) -> pl.DataFrame:
    """Attach counterfactual execution and net-return outcome columns to ``candidates``."""
    required = {"prediction_date", "target_session", "symbol"}
    if missing := required - set(candidates.columns):
        raise ValueError(f"candidates miss required columns: {sorted(missing)}")
    if candidates.is_empty():
        return _empty_outcomes_frame(candidates)

    from qsys.data.query import WarehouseQuery
    from qsys.data.storage import Warehouse

    wh_root = Path(warehouse)
    wh = Warehouse(wh_root)
    query = WarehouseQuery(wh)
    has_ca_table = _has_corporate_actions_table(wh_root)

    indexed = candidates.with_row_index("row_index")
    symbols = sorted(indexed["symbol"].unique().to_list())
    target_dates = set(indexed["target_session"].unique().to_list())
    first_target = min(target_dates)
    last_target = max(target_dates)
    assert isinstance(first_target, date) and isinstance(last_target, date)

    sessions = _resolve_sessions(
        wh_root, first_target, last_target, config, target_dates=target_dates,
    )
    flags_paths = list((wh_root / "daily_flags").glob("year=*/part.parquet"))
    status_paths = list((wh_root / "security_status_daily").glob("year=*/part.parquet"))

    actions = query.corporate_actions(symbols) if has_ca_table else pl.DataFrame()
    actions_by_key = {(r["ex_date"], r["symbol"]): r for r in actions.iter_rows(named=True)}

    # P0-1: canonical two-level bar_minute_1m partition discovery (year=*/date=*/part.parquet).
    has_minutes = bool(minute_bar_files(wh_root))

    by_day = {
        key[0]: group
        for key, group in indexed.partition_by(
            "target_session", as_dict=True, maintain_order=True
        ).items()
    }
    results = [{
        "row_index": int(r["row_index"]),
        "outcome_filled": False,
        "outcome_fill_reason": "not_evaluated",
        "outcome_entry_price": None,
        "outcome_entry_qty": 0,
        "outcome_net_return": None,
        "outcome_exit_date": None,
        "outcome_exit_price": None,
        "outcome_exit_reason": "",
        "outcome_sell_blocked": False,
        "outcome_holding_days": None,
        "outcome_mae": None,
    } for r in indexed.iter_rows(named=True)]

    fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )
    slippage = FixedRateSlippage(config.slippage_rate)
    entry_rule = EntryFill(
        EntryFillMode.CONTINUOUS, minute_at=ENTRY_AT,
        price_stress=config.cost_stress, fallback_on_missing=False,
    )
    positions = {day: idx for idx, day in enumerate(sessions)}
    active: list[_Lot] = []

    # P0-5: stream daily/limit/status/flags in bounded date chunks while keeping ``active``
    # lots across chunk boundaries (zero selection bias, exact key-for-key parity).
    chunk_size = max(1, config.chunk_sessions)
    for chunk_start in range(0, len(sessions), chunk_size):
        chunk_days = sessions[chunk_start : chunk_start + chunk_size]
        chunk_symbols = sorted(
            {lot.symbol for lot in active}
            | {
                sym
                for d in chunk_days
                if (grp := by_day.get(d)) is not None
                for sym in grp["symbol"].to_list()
            }
        )
        if not chunk_symbols:
            continue

        daily_by_key, limits_by_key, st_flags_by_key, status_by_key = _load_chunk_tables(
            wh_root, query, chunk_days, chunk_symbols, flags_paths, status_paths,
        )

        for day in chunk_days:
            entering = by_day.get(day)
            wanted = sorted(
                {lot.symbol for lot in active}
                | (set(entering["symbol"].to_list()) if entering is not None else set())
            )
            part = _minute_partition_path(wh_root, day)
            part_exists, probe_corrupt = _probe_minute_partition(part, wh_root)
            if probe_corrupt:
                minute, minute_corrupt = pl.DataFrame(), True
            else:
                minute_end_time, minute_cols = resolve_minute_query_spec(
                    (config.exit_policy,),
                    strict_completeness=config.strict_completeness,
                )
                read_vis = config.exit_policy == "two_stage_limit_hold_next_min"
                minute, minute_corrupt = (
                    _load_day_minute_bars(
                        wh_root,
                        query,
                        day,
                        wanted,
                        minute_end_time,
                        minute_cols,
                        read_by_visible_at=read_vis,
                    )
                    if ((has_minutes or read_vis) and wanted)
                    else (pl.DataFrame(), False)
                )
            active = _simulate_day(
                day,
                entering=entering,
                active=active,
                results=results,
                positions=positions,
                daily_by_key=daily_by_key,
                limits_by_key=limits_by_key,
                st_flags_by_key=st_flags_by_key,
                status_by_key=status_by_key,
                actions_by_key=actions_by_key,
                minute=minute,
                minute_partition_present=part_exists,
                minute_partition_corrupt=minute_corrupt,
                has_corporate_actions_table=has_ca_table,
                config=config,
                fee_model=fee_model,
                slippage=slippage,
                entry_rule=entry_rule,
            )

    return _finalize_outcomes(indexed, results, active, sessions, positions, config, fee_model)


STAMP_DUTY_HALVING_DATE = date(2023, 8, 28)

_EXIT_REASON_TO_TIME: dict[str, time] = {
    "next_open_exit": time(9, 30),
    "two_stage_1125_exit": CHECK_1125,
    "two_stage_1125_next_min_exit": EXEC_1126,
    "two_stage_1425_exit": CHECK_1425,
    "two_stage_1425_next_min_exit": EXEC_1426,
    "two_stage_daily_close_fallback": time(15, 0),
    "max_hold_close_exit": time(15, 0),
    "forced_mark_to_market": time(15, 0),
}


def simulate_exit_from_entry(
    warehouse: Path,
    entries: pl.DataFrame,
    *,
    exit_policy: ExitPolicy = "two_stage_limit_hold",
    slippage_rate: float = 0.0005,
    max_hold_sessions: int = 15,
    forced_mtm_haircut: float = 0.05,
    strict_completeness: bool = False,
    historical_stamp_duty: bool = True,
) -> pl.DataFrame:
    """Shared exit simulation starting from externally decided filled entries.

    Reuses the exact ``_simulate_day`` / ``_finalize_outcomes`` state machine so
    ``first_board_v2`` and ``limit_up_v2`` share one exit/corporate-action/limit-down
    implementation without divergence.

    Notes on entry-day semantics (#824 H-5):
    - External entries join ``active`` after the entry session ends (T+1), so entry-day
      intraday lows are not folded into ``outcome_mae`` here (unlike
      ``label_counterfactual_outcomes`` which includes entry-day daily low).
    - ``historical_stamp_duty`` defaults to ``True`` here (0.1% pre-2023-08-28).
    """
    required = {
        "prediction_date",
        "target_session",
        "symbol",
        "outcome_entry_price",
        "outcome_entry_qty",
    }
    if missing := required - set(entries.columns):
        raise ValueError(f"entries miss required columns: {sorted(missing)}")
    if entries.is_empty():
        return entries.with_columns(
            pl.lit(None, dtype=pl.Float64).alias("outcome_net_return"),
            pl.lit(None, dtype=pl.Date).alias("outcome_exit_date"),
            pl.lit(None, dtype=pl.Time).alias("outcome_exit_time"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_exit_price"),
            pl.lit("").alias("outcome_exit_reason"),
            pl.lit(False).alias("outcome_sell_blocked"),
            pl.lit(None, dtype=pl.Int64).alias("outcome_holding_days"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_mae"),
        )

    cfg = OutcomeConfig(
        entry_mode="overnight_limit_queue",
        exit_policy=exit_policy,
        slippage_rate=slippage_rate,
        max_hold_sessions=max_hold_sessions,
        forced_mtm_haircut=forced_mtm_haircut,
        strict_completeness=strict_completeness,
    )
    inputs = load_outcome_inputs(
        warehouse,
        entries.select("prediction_date", "target_session", "symbol"),
        cfg,
        need_minutes=exit_policy_requires_minutes(exit_policy),
    )
    indexed = entries.with_row_index("row_index")
    fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )
    fee_model_pre_halving = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
        stamp_duty_rate=0.001,
    )
    slippage = FixedRateSlippage(slippage_rate)
    entry_rule = EntryFill(
        EntryFillMode.CONTINUOUS,
        minute_at=ENTRY_AT,
        price_stress=cfg.cost_stress,
        fallback_on_missing=False,
    )
    positions = {day: idx for idx, day in enumerate(inputs.sessions)}

    results: list[dict[str, object]] = []
    entries_by_day: dict[date, list[_Lot]] = {}
    for row in indexed.iter_rows(named=True):
        idx = int(row["row_index"])
        entry_day: date = row["target_session"]
        sym = str(row["symbol"])
        raw_px = row["outcome_entry_price"]
        qty = int(row["outcome_entry_qty"] or 0)
        valid_entry = _is_finite_positive(raw_px) and qty > 0
        px = float(raw_px) if valid_entry else None
        results.append({
            "row_index": idx,
            "outcome_filled": valid_entry,
            "outcome_fill_reason": str(row.get("outcome_fill_reason") or "external_entry"),
            "outcome_entry_price": px,
            "outcome_entry_qty": qty if valid_entry else 0,
            "outcome_net_return": None,
            "outcome_exit_date": None,
            "outcome_exit_price": None,
            "outcome_exit_reason": "" if valid_entry else "invalid_entry_price",
            "outcome_sell_blocked": False,
            "outcome_holding_days": None,
            "outcome_mae": None,
        })
        if valid_entry and px is not None and entry_day in positions:
            gross = px * qty
            committed = gross + fee_model.fee_for(Side.BUY, gross)
            daily_entry = inputs.daily_by_key.get((entry_day, sym))
            limit_entry = inputs.limits_by_key.get((entry_day, sym))
            if exit_policy == "two_stage_limit_hold_next_min":
                eu = limit_entry.get("limit_up") if limit_entry is not None else None
                ed = limit_entry.get("limit_down") if limit_entry is not None else None
                ec = daily_entry.get("close") if daily_entry is not None else None
                if (
                    not _is_finite_positive(eu)
                    or not _is_finite_positive(ed)
                    or not _is_finite_positive(ec)
                    or float(ed) >= float(eu)
                    or px < float(ed) - 1e-9
                    or px > float(eu) + 1e-9
                    or float(ec) < float(ed) - 1e-9
                    or float(ec) > float(eu) + 1e-9
                ):
                    results[-1]["outcome_exit_reason"] = "missing_exit_data"
                    continue
            close_px = (
                float(daily_entry["close"])
                if (daily_entry is not None and _is_finite_positive(daily_entry.get("close")))
                else px
            )
            lot = _Lot(
                idx, sym, entry_day, px, qty, committed,
                last_known_price=close_px, last_known_day=entry_day,
            )
            entries_by_day.setdefault(entry_day, []).append(lot)

    active: list[_Lot] = []
    for day in inputs.sessions:
        day_fee = (
            fee_model_pre_halving
            if (historical_stamp_duty and day < STAMP_DUTY_HALVING_DATE)
            else fee_model
        )
        active = _simulate_day(
            day,
            entering=None,
            active=active,
            results=results,
            positions=positions,
            daily_by_key=inputs.daily_by_key,
            limits_by_key=inputs.limits_by_key,
            st_flags_by_key=inputs.st_flags_by_key,
            status_by_key=inputs.status_by_key,
            actions_by_key=inputs.actions_by_key,
            minute=inputs.minute_by_day.get(day, pl.DataFrame()),
            minute_partition_present=(day in inputs.minute_partition_days),
            minute_partition_corrupt=(
                (day in inputs.corrupt_minute_partition_days)
                or (
                    cfg.exit_policy == "two_stage_limit_hold_next_min"
                    and not inputs.next_min_minutes_loaded
                )
            ),
            has_corporate_actions_table=inputs.has_corporate_actions_table,
            config=cfg,
            fee_model=day_fee,
            slippage=slippage,
            entry_rule=entry_rule,
        )
        if day in entries_by_day:
            active.extend(entries_by_day[day])

    final_fee = (
        fee_model_pre_halving
        if (historical_stamp_duty and inputs.sessions and inputs.sessions[-1] < STAMP_DUTY_HALVING_DATE)
        else fee_model
    )
    finalized = _finalize_outcomes(
        indexed.select("row_index"),
        results,
        active,
        inputs.sessions,
        positions,
        cfg,
        final_fee,
    )
    exit_times: list[time | None] = []
    for row_out in finalized.iter_rows(named=True):
        reason = str(row_out["outcome_exit_reason"] or "")
        exit_dt = row_out["outcome_exit_date"]
        exit_times.append(_EXIT_REASON_TO_TIME.get(reason) if exit_dt is not None else None)

    return entries.with_columns(
        finalized["outcome_net_return"].alias("outcome_net_return"),
        finalized["outcome_exit_date"].alias("outcome_exit_date"),
        pl.Series("outcome_exit_time", exit_times, dtype=pl.Time),
        finalized["outcome_exit_price"].alias("outcome_exit_price"),
        finalized["outcome_exit_reason"].alias("outcome_exit_reason"),
        finalized["outcome_sell_blocked"].alias("outcome_sell_blocked"),
        finalized["outcome_holding_days"].alias("outcome_holding_days"),
        finalized["outcome_mae"].alias("outcome_mae"),
    )
