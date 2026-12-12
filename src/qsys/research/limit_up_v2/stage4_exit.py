"""Stage 4 (#819) differentiated causal next-minute exit engine for limit-up v2.

Pure offline research module (strictly isolated from production Arena / Freeze / Web).
Builds directly on #824's fail-closed minute loaders, price-band checks, and causal
validation invariants, while supporting multi-fill event ledgers (partial exits,
VWAP trailing stops, and nuclear-open stops) and per-day mark-to-market tracking.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import math
from pathlib import Path
from typing import Literal

import polars as pl

from qsys.backtest.fees import (
    ACCOUNT_COMMISSION_RATE,
    ACCOUNT_MIN_COMMISSION,
    AShareFeeModel,
)
from qsys.backtest.slippage import FixedRateSlippage
from qsys.core.trading import Side
from qsys.research.limit_up_v2.outcomes import (
    AFTERNOON_START,
    CHECK_1125,
    CHECK_1425,
    ENTRY_AT,
    EXEC_1126,
    EXEC_1426,
    OutcomeConfig,
    PreloadedOutcomeInputs,
    SEALED_TOLERANCE,
    SHORT_TERM_DIVIDEND_TAX_RATE,
    STAMP_DUTY_HALVING_DATE,
    _CausalMinuteBar,
    _exact_causal_minute_bars,
    _intraday_min_low_before_exec,
    _is_finite_positive,
    _resolve_sessions,
    _to_cents,
    load_outcome_inputs,
)


Stage4ExitPolicy = Literal[
    "two_stage_limit_hold_next_min",
    "two_stage_partial_hold_next_min",
    "vwap_trail_stop_next_min",
    "nuclear_open_stop_next_min",
]

VALID_STAGE4_EXIT_POLICIES: tuple[Stage4ExitPolicy, ...] = (
    "two_stage_limit_hold_next_min",
    "two_stage_partial_hold_next_min",
    "vwap_trail_stop_next_min",
    "nuclear_open_stop_next_min",
)

SHARES_PER_LOT = 100.0
VWAP_START_TIME = time(9, 35)
VWAP_END_TIME = time(14, 24)


def _build_continuous_minute_grid(end_time: time) -> tuple[time, ...]:
    """Explicit A-share continuous trading bar completion labels (visible_at)."""
    grid: list[time] = []
    cur = datetime(2000, 1, 1, 9, 31)
    morning_end = datetime(2000, 1, 1, 11, 30)
    while cur <= morning_end and cur.time() <= end_time:
        grid.append(cur.time())
        cur += timedelta(minutes=1)
    cur = datetime(2000, 1, 1, 13, 1)
    end_dt = datetime.combine(date(2000, 1, 1), end_time)
    while cur <= end_dt:
        grid.append(cur.time())
        cur += timedelta(minutes=1)
    return tuple(grid)


CONTINUOUS_GRID_TO_1425: tuple[time, ...] = _build_continuous_minute_grid(CHECK_1425)
_NEXT_TRADING_MINUTE: dict[time, time] = {
    CONTINUOUS_GRID_TO_1425[i]: CONTINUOUS_GRID_TO_1425[i + 1]
    for i in range(len(CONTINUOUS_GRID_TO_1425) - 1)
}
_NEXT_TRADING_MINUTE[CHECK_1425] = EXEC_1426


def next_trading_minute(t: time) -> time | None:
    """Map bar completion label ``t`` to the next continuous trading bar label (11:30 -> 13:01)."""
    return _NEXT_TRADING_MINUTE.get(t)


@dataclass(frozen=True)
class Stage4ExitConfig:
    exit_policy: Stage4ExitPolicy = "two_stage_limit_hold_next_min"
    slippage_rate: float = 0.0005
    max_hold_sessions: int = 15
    forced_mtm_haircut: float = 0.05
    nuclear_gap_threshold: float = 0.05
    historical_stamp_duty: bool = True

    def __post_init__(self) -> None:
        if self.exit_policy not in VALID_STAGE4_EXIT_POLICIES:
            raise ValueError(f"unsupported stage4 exit_policy: {self.exit_policy!r}")
        for fname in ("slippage_rate", "forced_mtm_haircut", "nuclear_gap_threshold"):
            fval = getattr(self, fname)
            if isinstance(fval, bool) or not isinstance(fval, (int, float)) or not math.isfinite(float(fval)):
                raise ValueError(f"{fname} must be a finite number (got {fval!r})")
        if float(self.slippage_rate) < 0.0:
            raise ValueError("slippage_rate must be finite and >= 0")
        if isinstance(self.max_hold_sessions, bool) or not isinstance(self.max_hold_sessions, int) or self.max_hold_sessions < 1:
            raise ValueError("max_hold_sessions must be an integer >= 1")
        if not (0.0 <= float(self.forced_mtm_haircut) < 1.0):
            raise ValueError("forced_mtm_haircut must be in [0, 1)")
        if not (0.0 < float(self.nuclear_gap_threshold) < 0.25):
            raise ValueError("nuclear_gap_threshold must be in (0, 0.25)")


@dataclass(frozen=True)
class ExitFillEvent:
    """Single realized sell fill event in a position's lifecycle."""

    trade_date: date
    decision_at: datetime
    exec_visible_at: datetime
    fill_price: float
    fill_qty: int
    fee: float
    net_proceeds: float
    allocated_cost: float
    reason: str
    cash_available_session: date | None


@dataclass(frozen=True)
class Stage4LotResult:
    """Complete multi-fill lifecycle and daily MTM record for one entered position."""

    symbol: str
    entry_date: date
    entry_price: float
    initial_qty: int
    committed: float
    status: Literal["closed", "forced_mtm", "missing_data", "window_end_unclosed"]
    exit_reason: str
    exit_date: date | None
    holding_days: int | None
    remaining_qty: int
    realized_proceeds: float
    receivable_dividends: float
    mtm_terminal_value: float
    net_return: float | None
    mae: float | None
    sell_blocked: bool
    fills: tuple[ExitFillEvent, ...]
    daily_position_value: dict[date, float]
    daily_receivable_dividends: dict[date, float]
    daily_realized_cash: dict[date, float]


@dataclass(slots=True)
class _ActiveLot:
    symbol: str
    entry_date: date
    entry_price: float
    initial_qty: int
    remaining_qty: int
    committed: float
    remaining_cost_basis: float = 0.0
    realized_proceeds: float = 0.0
    receivable_dividends: float = 0.0
    sell_blocked: bool = False
    min_equity_return: float | None = None
    last_known_price: float = 0.0
    last_known_day: date | None = None
    fills: list[ExitFillEvent] | None = None


def _update_segmented_mae(lot: _ActiveLot, price: float | None) -> None:
    """Update corporate-action & partial-exit aware equity MAE (#819 H1)."""
    if price is None or not math.isfinite(price) or price <= 0.0 or lot.committed <= 0.0:
        return
    equity = lot.realized_proceeds + lot.remaining_qty * price + lot.receivable_dividends
    eq_ret = equity / lot.committed - 1.0
    if lot.min_equity_return is None or eq_ret < lot.min_equity_return:
        lot.min_equity_return = float(eq_ret)


def validate_strict_increasing_sessions(sessions: Sequence[date], name: str = "sessions") -> None:
    """Enforce non-empty strictly increasing unique ``datetime.date`` objects (#819 B-02/H-02)."""
    if not sessions:
        raise ValueError(f"{name} must be non-empty")
    for idx, d in enumerate(sessions):
        if type(d) is not date:
            raise ValueError(f"{name}[{idx}] must be datetime.date (got {type(d).__name__})")
    for i in range(1, len(sessions)):
        if sessions[i] <= sessions[i - 1]:
            raise ValueError(f"{name} must be strictly increasing without duplicates")


def validate_entry_price_band(
    entry_price: float,
    limit_down: float,
    limit_up: float,
    *,
    symbol: str = "",
    entry_date: date | None = None,
) -> None:
    """Fail-closed entry price band validation shared by lot & portfolio engines (#819 H-01)."""
    if not (_is_finite_positive(entry_price) and _is_finite_positive(limit_down) and _is_finite_positive(limit_up)):
        raise ValueError(f"invalid entry/limit prices for {symbol} on {entry_date}")
    if limit_down >= limit_up:
        raise ValueError(f"invalid limit band [{limit_down}, {limit_up}] for {symbol} on {entry_date}")
    if entry_price < limit_down - 1e-9 or entry_price > limit_up + 1e-9:
        raise ValueError(
            f"entry price {entry_price} outside [{limit_down}, {limit_up}] for {symbol} on {entry_date}"
        )


def _is_valid_status_row(st_row: dict[str, object] | None) -> bool:
    """Require complete security_status_daily row with strict bool flags (#819 H-05)."""
    if st_row is None:
        return False
    return isinstance(st_row.get("is_suspended"), bool) and isinstance(
        st_row.get("is_delisting"), bool
    )


def _has_null_ts_or_visible_at(
    frame: pl.DataFrame,
    symbol: str,
    *,
    up_to: datetime | None = None,
) -> bool:
    """Strictly causal detector for null visible_at or null ts at/before ``up_to`` (#819 H5-04).

    - Any row with ``visible_at IS NULL`` has no causal timestamp and fails closed.
    - Any row with ``ts IS NULL`` is checked ONLY when ``visible_at <= up_to`` (if ``up_to`` is
      given) so future afternoon corrupt rows never retroactively erase earlier valid fills.
    """
    if frame.is_empty():
        return False
    if not {"symbol", "ts", "visible_at"}.issubset(frame.columns):
        return True
    if up_to is None:
        null_cond = pl.col("ts").is_null() | pl.col("visible_at").is_null()
    else:
        null_cond = pl.col("visible_at").is_null() | (
            (pl.col("visible_at") <= up_to) & pl.col("ts").is_null()
        )
    bad = frame.filter((pl.col("symbol") == symbol) & null_cond).height
    return bad > 0


def _validate_single_vwap_minute_bar(
    frame: pl.DataFrame,
    day: date,
    symbol: str,
    target_t: time,
    down: float,
    up: float,
    *,
    prev_moment: datetime | None = None,
    is_exec_bar: bool = False,
) -> tuple[_CausalMinuteBar | None, float, float, bool]:
    """Validate one continuous-session minute bar incrementally (strictly causal; #819 H-01/H-03/H-05).

    Returns ``(bar_or_none, volume_lots, amount_cny, corrupt)``.
    - Never inspects bars after ``target_t`` so afternoon gaps cannot retroactively erase
      earlier morning fills.
    - Rejects any extra/off-grid/subsecond bars in ``(prev_moment, moment]``.
    - Enforces full OHLC consistency (``low <= open/close <= high``), price-band bounds,
      and implied per-share price within ``[low, high]`` on BOTH signal and execution bars.
    - Allows flat zero-volume/zero-amount bars (``o == h == l == c``) without marking corrupt.
    """
    required_cols = {"symbol", "ts", "open", "high", "low", "close", "volume", "amount", "visible_at"}
    if frame.is_empty() or not required_cols.issubset(frame.columns):
        return None, 0.0, 0.0, True

    moment = datetime.combine(day, target_t)
    if _has_null_ts_or_visible_at(frame, symbol, up_to=moment):
        return None, 0.0, 0.0, True
    valid_ts = {moment - timedelta(minutes=1), moment}

    # #819 H-03: Check causal incremental window (prev_moment, moment] for any off-grid/extra rows.
    if prev_moment is not None:
        win_rows = frame.filter(
            (pl.col("symbol") == symbol)
            & (pl.col("visible_at") > prev_moment)
            & (pl.col("visible_at") <= moment)
        )
        if win_rows.height != 1:
            return None, 0.0, 0.0, True
        rows = win_rows.filter(pl.col("visible_at") == moment)
    else:
        rows = frame.filter((pl.col("symbol") == symbol) & (pl.col("visible_at") == moment))
    if rows.height != 1:
        return None, 0.0, 0.0, True
    row = rows.row(0, named=True)
    if row.get("_ts_subsec_nonzero"):
        return None, 0.0, 0.0, True
    ts_val = row.get("ts")
    if not isinstance(ts_val, datetime) or ts_val not in valid_ts:
        return None, 0.0, 0.0, True
    # Causal (symbol, ts) uniqueness strictly within visible_at <= moment.
    ts_dup = frame.filter(
        (pl.col("symbol") == symbol)
        & (pl.col("visible_at") <= moment)
        & (pl.col("ts") == ts_val)
    ).height
    if ts_dup != 1:
        return None, 0.0, 0.0, True

    raw_o, raw_h, raw_l, raw_c = row.get("open"), row.get("high"), row.get("low"), row.get("close")
    raw_v, raw_a = row.get("volume"), row.get("amount")
    if raw_v is None or raw_a is None:
        return None, 0.0, 0.0, True
    v_f, a_f = float(raw_v), float(raw_a)
    if not (math.isfinite(v_f) and math.isfinite(a_f)) or v_f < 0.0 or a_f < 0.0:
        return None, 0.0, 0.0, True

    if not (
        _is_finite_positive(raw_o)
        and _is_finite_positive(raw_h)
        and _is_finite_positive(raw_l)
        and _is_finite_positive(raw_c)
    ):
        return None, 0.0, 0.0, True
    o, h, l, c = float(raw_o), float(raw_h), float(raw_l), float(raw_c)
    if not (l <= o <= h and l <= c <= h):
        return None, 0.0, 0.0, True
    if l < down - 1e-9 or h > up + 1e-9:
        return None, 0.0, 0.0, True
    if v_f == 0.0:
        if a_f != 0.0 or not (o == h == l == c):
            return None, 0.0, 0.0, True
        bar = _CausalMinuteBar(open=o, high=o, low=o, close=o) if is_exec_bar else _CausalMinuteBar(open=o, high=h, low=l, close=c)
        return bar, 0.0, 0.0, False
    if a_f <= 0.0:
        return None, 0.0, 0.0, True
    implied_px = a_f / (v_f * SHARES_PER_LOT)
    # Allow realistic A-share odd-lot rounding / 3s-snapshot tolerance (max(0.02 CNY, 0.5%))
    # while still catching 100x lot/share unit errors or corrupted prices.
    implied_tol = max(0.02, 0.005 * h)
    if not (l - implied_tol <= implied_px <= h + implied_tol):
        return None, 0.0, 0.0, True
    bar = _CausalMinuteBar(open=o, high=o, low=o, close=o) if is_exec_bar else _CausalMinuteBar(open=o, high=h, low=l, close=c)
    return bar, v_f, a_f, False


def _segment_min_low_between(
    minute: pl.DataFrame,
    day: date,
    symbol: str,
    start_inclusive: time,
    end_inclusive: time,
    down: float,
    up: float,
) -> tuple[float | None, bool]:
    """Return ``(min_low, corrupt)`` in ``[start_inclusive, end_inclusive]`` for post-partial MAE (#819 H-04)."""
    if minute.is_empty() or not {"symbol", "low", "high", "volume", "visible_at"}.issubset(minute.columns):
        return None, False
    s_dt = datetime.combine(day, start_inclusive)
    e_dt = datetime.combine(day, end_inclusive)
    sub = minute.filter(
        (pl.col("symbol") == symbol)
        & (pl.col("visible_at") >= s_dt)
        & (pl.col("visible_at") <= e_dt)
    )
    if sub.is_empty():
        return None, False
    min_l: float | None = None
    for row in sub.iter_rows(named=True):
        rv = row.get("volume")
        if rv is None or not math.isfinite(float(rv)) or float(rv) < 0.0:
            return None, True
        if float(rv) == 0.0:
            continue
        rl, rh = row.get("low"), row.get("high")
        if not (_is_finite_positive(rl) and _is_finite_positive(rh)):
            return None, True
        lf, hf = float(rl), float(rh)
        if lf < down - 1e-9 or hf > up + 1e-9 or lf > hf:
            return None, True
        if min_l is None or lf < min_l:
            min_l = lf
    return min_l, False


def simulate_stage4_lot_exit(
    inputs: PreloadedOutcomeInputs,
    *,
    symbol: str,
    entry_date: date,
    entry_price: float,
    initial_qty: int,
    committed: float,
    config: Stage4ExitConfig,
    max_exit_session: date | None = None,
) -> Stage4LotResult:
    """Simulate a single entered position's multi-fill exit lifecycle & daily MTM curve.

    Strictly causal (#819 B1/B2/B3/H1/H2/H3/H4):
    - Entry occurs on ``entry_date`` (T+1); A-share T+1 prohibits selling on ``entry_date``.
    - Each sell fill records ``decision_at``, ``exec_visible_at``, and
      ``cash_available_session`` (strictly the NEXT trading session after trade_date,
      preventing same-day intraday proceeds from funding same-day 09:30 entries).
    - ``forced_mtm`` and ``missing_data`` never generate spendable cash.
    """
    # #819 B-03: Preserve initial_qty * entry_price as conservative terminal MTM on any early
    # missing_data exit so confirmed filled entries are never zeroed out (-100% cliff).
    fallback_entry_mtm = (
        float(initial_qty) * float(entry_price)
        if (initial_qty > 0 and _is_finite_positive(entry_price))
        else 0.0
    )

    def _early_missing(reason: str = "missing_exit_data") -> Stage4LotResult:
        return Stage4LotResult(
            symbol=symbol,
            entry_date=entry_date,
            entry_price=entry_price,
            initial_qty=initial_qty,
            committed=committed,
            status="missing_data",
            exit_reason=reason,
            exit_date=None,
            holding_days=None,
            remaining_qty=initial_qty,
            realized_proceeds=0.0,
            receivable_dividends=0.0,
            mtm_terminal_value=fallback_entry_mtm,
            net_return=None,
            mae=None,
            sell_blocked=False,
            fills=(),
            daily_position_value={},
            daily_receivable_dividends={},
            daily_realized_cash={},
        )

    validate_strict_increasing_sessions(inputs.sessions, "inputs.sessions")
    positions = {d: idx for idx, d in enumerate(inputs.sessions)}
    if max_exit_session is not None:
        if type(max_exit_session) is not date:
            raise ValueError(f"max_exit_session must be datetime.date (got {type(max_exit_session).__name__})")
        if max_exit_session not in positions:
            raise ValueError(f"max_exit_session {max_exit_session} not present in inputs.sessions")
        if max_exit_session < entry_date:
            raise ValueError(
                f"max_exit_session {max_exit_session} precedes entry_date {entry_date}"
            )
    if (
        entry_date not in positions
        or initial_qty <= 0
        or not _is_finite_positive(entry_price)
        or not _is_finite_positive(committed)
        or not inputs.next_min_minutes_loaded
        or not inputs.has_corporate_actions_table
    ):
        return _early_missing("missing_corporate_action" if not inputs.has_corporate_actions_table else "missing_exit_data")

    fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )
    fee_model_pre_halving = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
        stamp_duty_rate=0.001,
    )
    slippage = FixedRateSlippage(config.slippage_rate)

    # Validate entry-day close, price band & security status (#819 H-01/H-05).
    daily_entry = inputs.daily_by_key.get((entry_date, symbol))
    limit_entry = inputs.limits_by_key.get((entry_date, symbol))
    status_entry = inputs.status_by_key.get((entry_date, symbol))
    if (
        daily_entry is None
        or limit_entry is None
        or not _is_valid_status_row(status_entry)
        or status_entry["is_delisting"] is True
        or status_entry["is_suspended"] is True
        or not _is_finite_positive(daily_entry.get("close"))
        or not _is_finite_positive(limit_entry.get("limit_up"))
        or not _is_finite_positive(limit_entry.get("limit_down"))
    ):
        return _early_missing()

    entry_close = float(daily_entry["close"])
    eu_e, ed_e = float(limit_entry["limit_up"]), float(limit_entry["limit_down"])
    validate_entry_price_band(
        entry_price, ed_e, eu_e, symbol=symbol, entry_date=entry_date,
    )
    if ed_e >= eu_e or not (ed_e - 1e-9 <= entry_close <= eu_e + 1e-9):
        return _early_missing()

    lot = _ActiveLot(
        symbol=symbol,
        entry_date=entry_date,
        entry_price=entry_price,
        initial_qty=initial_qty,
        remaining_qty=initial_qty,
        committed=committed,
        remaining_cost_basis=committed,
        last_known_price=entry_close,
        last_known_day=entry_date,
        fills=[],
    )

    daily_pos_val: dict[date, float] = {entry_date: lot.remaining_qty * entry_close}
    daily_rec_div: dict[date, float] = {entry_date: 0.0}
    daily_real_cash: dict[date, float] = {entry_date: 0.0}

    start_idx = positions[entry_date]
    sessions = inputs.sessions

    def _next_session(idx: int) -> date | None:
        return sessions[idx + 1] if (idx + 1) < len(sessions) else None

    def _execute_sell(
        day: date,
        day_idx: int,
        sell_qty: int,
        raw_exec_open: float,
        down_cents: float,
        decision_time: time,
        exec_time: time,
        reason: str,
        day_fee: AShareFeeModel,
    ) -> ExitFillEvent:
        fill_px = max(down_cents, _to_cents(slippage.adjust(Side.SELL, raw_exec_open)))
        gross = fill_px * sell_qty
        fee = day_fee.fee_for(Side.SELL, gross)
        net_proc = gross - fee
        # #819 B-01: Freeze pro-rata allocated_cost at execution time using current remaining_qty
        # & remaining_cost_basis so future stock splits never rewrite historical cost/DD.
        if sell_qty >= lot.remaining_qty:
            alloc_cost = lot.remaining_cost_basis
        else:
            alloc_cost = lot.remaining_cost_basis * (sell_qty / float(lot.remaining_qty))
        lot.remaining_cost_basis = max(0.0, lot.remaining_cost_basis - alloc_cost)
        ev = ExitFillEvent(
            trade_date=day,
            decision_at=datetime.combine(day, decision_time),
            exec_visible_at=datetime.combine(day, exec_time),
            fill_price=fill_px,
            fill_qty=sell_qty,
            fee=fee,
            net_proceeds=net_proc,
            allocated_cost=alloc_cost,
            reason=reason,
            cash_available_session=_next_session(day_idx),
        )
        assert lot.fills is not None
        lot.fills.append(ev)
        lot.realized_proceeds += net_proc
        lot.remaining_qty -= sell_qty
        return ev

    def _build_result(
        status: Literal["closed", "forced_mtm", "missing_data", "window_end_unclosed"],
        reason: str,
        exit_day: date | None,
        mtm_val: float,
        net_ret: float | None,
    ) -> Stage4LotResult:
        assert lot.fills is not None
        # #819 B-03: Preserve remaining-qty MTM value on missing_data (never double-count sold qty).
        eff_mtm = (
            (lot.remaining_qty * lot.last_known_price)
            if (status == "missing_data" and mtm_val == 0.0 and lot.remaining_qty > 0 and lot.last_known_price > 0.0)
            else mtm_val
        )
        return Stage4LotResult(
            symbol=lot.symbol,
            entry_date=lot.entry_date,
            entry_price=lot.entry_price,
            initial_qty=lot.initial_qty,
            committed=lot.committed,
            status=status,
            exit_reason=reason,
            exit_date=exit_day,
            holding_days=(positions[exit_day] - start_idx) if exit_day is not None else None,
            remaining_qty=lot.remaining_qty,
            realized_proceeds=lot.realized_proceeds,
            receivable_dividends=lot.receivable_dividends,
            mtm_terminal_value=eff_mtm,
            net_return=net_ret,
            mae=lot.min_equity_return,
            sell_blocked=lot.sell_blocked,
            fills=tuple(lot.fills),
            daily_position_value=daily_pos_val,
            daily_receivable_dividends=daily_rec_div,
            daily_realized_cash=daily_real_cash,
        )

    def _finalize_forced_mtm(
        maturity_day: date,
        maturity_idx: int,
        base_px: float,
    ) -> Stage4LotResult:
        """Mark remaining forced_mtm position at maturity and continue daily MTM through window end.

        Shared by both suspension-maturity and limit-down-maturity paths (#819 H5-03/M5-04):
        - Applies subsequent corporate actions (splits/dividends) & strict status checks.
        - Fails closed to ``missing_data`` if any post-maturity non-suspended session lacks valid close.
        - Uses the window-terminal valuation for both portfolio NAV and lot ``net_return``.
        """
        lot.sell_blocked = True
        mtm_px = _to_cents(max(0.01, base_px * (1.0 - config.forced_mtm_haircut)))
        last_mtm_px = mtm_px
        prev_raw_close = base_px
        lot.last_known_price = last_mtm_px
        last_mtm_val = mtm_px * lot.remaining_qty
        daily_pos_val[maturity_day] = last_mtm_val
        daily_rec_div[maturity_day] = lot.receivable_dividends
        daily_real_cash[maturity_day] = lot.realized_proceeds

        for fut_idx in range(maturity_idx + 1, end_loop_idx):
            fut_day = sessions[fut_idx]
            fut_st = inputs.status_by_key.get((fut_day, symbol))
            if not _is_valid_status_row(fut_st):
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            fut_daily = inputs.daily_by_key.get((fut_day, symbol))
            fut_action = inputs.actions_by_key.get((fut_day, symbol))
            if fut_action is not None:
                raw_cash = fut_action.get("cash_per_share")
                raw_stock = fut_action.get("stock_per_share")
                raw_rights = fut_action.get("rights_per_share")
                if raw_cash is None or raw_stock is None or raw_rights is None:
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
                cash_ps, stock_ps, rights_ps = float(raw_cash), float(raw_stock), float(raw_rights)
                if (
                    not (math.isfinite(cash_ps) and math.isfinite(stock_ps) and math.isfinite(rights_ps))
                    or cash_ps < 0.0
                    or stock_ps < 0.0
                    or rights_ps != 0.0
                    or (1.0 + stock_ps) <= 0.0
                ):
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
                delta_f = lot.remaining_qty * stock_ps
                if not math.isfinite(delta_f) or abs(delta_f) > 1e15:
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
                new_qty = lot.remaining_qty + int(math.floor(delta_f + 1e-9))
                if new_qty <= 0:
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
                adj_raw = (prev_raw_close - cash_ps) / (1.0 + stock_ps)
                adj_ref = (last_mtm_px - cash_ps) / (1.0 + stock_ps)
                if not math.isfinite(adj_ref) or adj_ref <= 0.0 or not math.isfinite(adj_raw) or adj_raw <= 0.0:
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
                if fut_daily is not None and _is_finite_positive(fut_daily.get("pre_close")):
                    tol = (0.005 + 1e-9) if (cash_ps == 0.0 and stock_ps == 0.0) else 0.015
                    if abs(float(fut_daily["pre_close"]) - adj_raw) > tol:
                        return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
                gross_div = lot.remaining_qty * cash_ps
                if not math.isfinite(gross_div):
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
                lot.receivable_dividends += gross_div * (1.0 - SHORT_TERM_DIVIDEND_TAX_RATE)
                lot.remaining_qty = new_qty
                last_mtm_px = max(0.01, adj_ref)
                prev_raw_close = max(0.01, adj_raw)
                lot.last_known_price = last_mtm_px
                last_mtm_val = lot.remaining_qty * last_mtm_px
            elif fut_daily is not None and prev_raw_close > 0.0:
                # #819 H6-01: Reconcile pre_close on post-maturity sessions to catch missing splits/dividends.
                raw_pre = fut_daily.get("pre_close")
                if not _is_finite_positive(raw_pre) or abs(float(raw_pre) - prev_raw_close) > (0.005 + 1e-9):
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)

            fut_susp = fut_st["is_suspended"] is True
            if fut_daily is None:
                if not fut_susp:
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            else:
                if not _is_finite_positive(fut_daily.get("close")):
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                last_mtm_px = float(fut_daily["close"])
                prev_raw_close = last_mtm_px
                lot.last_known_price = last_mtm_px
                last_mtm_val = lot.remaining_qty * last_mtm_px

            daily_pos_val[fut_day] = last_mtm_val
            daily_rec_div[fut_day] = lot.receivable_dividends
            daily_real_cash[fut_day] = lot.realized_proceeds

        net_ret = (lot.realized_proceeds + last_mtm_val + lot.receivable_dividends) / lot.committed - 1.0
        return _build_result("forced_mtm", "forced_mark_to_market", maturity_day, last_mtm_val, net_ret)

    end_loop_idx = (
        positions[max_exit_session] + 1
        if max_exit_session is not None
        else len(sessions)
    )
    for idx in range(start_idx + 1, end_loop_idx):
        day = sessions[idx]
        held_days = idx - start_idx
        day_fee = (
            fee_model_pre_halving
            if (config.historical_stamp_duty and day < STAMP_DUTY_HALVING_DATE)
            else fee_model
        )
        daily_row = inputs.daily_by_key.get((day, symbol))
        limit = inputs.limits_by_key.get((day, symbol))
        st_day = inputs.status_by_key.get((day, symbol))
        action = inputs.actions_by_key.get((day, symbol))
        minute = inputs.minute_by_day.get(day, pl.DataFrame())
        part_present = day in inputs.minute_partition_days
        part_corrupt = day in inputs.corrupt_minute_partition_days

        # 0. #819 H-05: Require complete security_status_daily row with strict bool flags.
        if not _is_valid_status_row(st_day):
            return _build_result("missing_data", "missing_exit_data", None, 0.0, None)

        # 1. Corporate action handling (applies only to remaining_qty at ex_date open; #819 H1).
        if action is not None:
            raw_cash = action.get("cash_per_share")
            raw_stock = action.get("stock_per_share")
            raw_rights = action.get("rights_per_share")
            if raw_cash is None or raw_stock is None or raw_rights is None:
                return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
            cash_ps, stock_ps, rights_ps = float(raw_cash), float(raw_stock), float(raw_rights)
            if (
                not (math.isfinite(cash_ps) and math.isfinite(stock_ps) and math.isfinite(rights_ps))
                or cash_ps < 0.0
                or stock_ps < 0.0
                or rights_ps != 0.0
                or (1.0 + stock_ps) <= 0.0
            ):
                return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
            delta_f = lot.remaining_qty * stock_ps
            if not math.isfinite(delta_f) or abs(delta_f) > 1e15:
                return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
            # #819 M-02: Avoid IEEE-754 floor underflow (e.g. 100 * 0.29 = 28.999999999999996).
            new_qty = lot.remaining_qty + int(math.floor(delta_f + 1e-9))
            if new_qty <= 0:
                return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
            adj_ref = (lot.last_known_price - cash_ps) / (1.0 + stock_ps)
            if not math.isfinite(adj_ref) or adj_ref <= 0.0:
                return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
            if daily_row is not None and _is_finite_positive(daily_row.get("pre_close")):
                tol = (0.005 + 1e-9) if (cash_ps == 0.0 and stock_ps == 0.0) else 0.015
                if abs(float(daily_row["pre_close"]) - adj_ref) > tol:
                    return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
            gross_div = lot.remaining_qty * cash_ps
            if not math.isfinite(gross_div):
                return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)
            # Record dividend as receivable (never spendable cash without settlement-date proof).
            lot.receivable_dividends += gross_div * (1.0 - SHORT_TERM_DIVIDEND_TAX_RATE)
            lot.remaining_qty = new_qty
            lot.last_known_price = max(0.01, adj_ref)
        elif daily_row is not None and lot.last_known_price > 0.0:
            raw_pre = daily_row.get("pre_close")
            if not _is_finite_positive(raw_pre):
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            if abs(float(raw_pre) - lot.last_known_price) > (0.005 + 1e-9):
                return _build_result("missing_data", "missing_corporate_action", None, 0.0, None)

        # 2. Full-day suspension check (same coarse fail-closed invariant as #824).
        is_susp = bool(st_day is not None and st_day.get("is_suspended") is True)
        has_any_min_row = (
            not minute.is_empty()
            and "symbol" in minute.columns
            and symbol in set(str(s) for s in minute["symbol"].to_list())
        )
        if daily_row is None:
            if not is_susp or part_corrupt or has_any_min_row:
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            if held_days >= config.max_hold_sessions:
                return _finalize_forced_mtm(day, idx, lot.last_known_price)
            daily_pos_val[day] = lot.remaining_qty * lot.last_known_price
            daily_rec_div[day] = lot.receivable_dividends
            daily_real_cash[day] = lot.realized_proceeds
            continue

        # 3. Pre-open price limit & pre_close validation.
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
            or not part_present
            or part_corrupt
        ):
            return _build_result("missing_data", "missing_exit_data", None, 0.0, None)

        pre_c_val = float(pre_c_raw)
        limit_pre_val = float(limit_pre_raw)
        up, down = float(up_raw), float(down_raw)
        if (
            not (down <= pre_c_val <= up)
            or not (down <= limit_pre_val <= up)
            or abs(limit_pre_val - pre_c_val) > (0.005 + 1e-9)
        ):
            return _build_result("missing_data", "missing_exit_data", None, 0.0, None)

        down_cents = _to_cents(down)

        def _in_band(px: float) -> bool:
            return (down - 1e-9) <= px <= (up + 1e-9)

        low_to_1125, corrupt_to_1125 = _intraday_min_low_before_exec(
            minute, day, CHECK_1125, inputs.limits_by_key, allow_flat_intraday_zero_vol=True,
        )
        low_to_1425, corrupt_to_1425 = _intraday_min_low_before_exec(
            minute, day, CHECK_1425, inputs.limits_by_key, allow_flat_intraday_zero_vol=True,
        )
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

        # 4. Policy-specific intraday exit evaluation.
        # 4a. Candidate C: Nuclear-open stop (09:25 auction gap trigger -> 09:31 next-min open fill).
        # #819 H6-03: Require explicit 09:30 auction bar PIT evidence (matching daily open) so a
        # continuous-session first trade never leaks backward as a 09:25 auction decision.
        if config.exit_policy == "nuclear_open_stop_next_min":
            raw_open = daily_row.get("open")
            if not _is_finite_positive(raw_open) or not _in_band(float(raw_open)):
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            auction_open = float(raw_open)
            causal_0930 = _exact_causal_minute_bars(minute, day, time(9, 30), require_full_ohlc=False)
            b0930 = causal_0930.get(symbol)
            has_pit_auction = (
                b0930 is not None
                and _in_band(b0930.open)
                and abs(b0930.open - auction_open) <= 0.015
            )
            gap_ret = auction_open / pre_c_val - 1.0
            if has_pit_auction and gap_ret <= -config.nuclear_gap_threshold and auction_open > down + SEALED_TOLERANCE:
                causal_0931 = _exact_causal_minute_bars(minute, day, ENTRY_AT, require_full_ohlc=False)
                b0931 = causal_0931.get(symbol)
                if b0931 is None or not _in_band(b0931.open):
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                if b0931.open <= down + SEALED_TOLERANCE:
                    lot.sell_blocked = True
                else:
                    _update_segmented_mae(lot, auction_open)
                    _update_segmented_mae(lot, b0931.open)
                    _execute_sell(
                        day, idx, lot.remaining_qty, b0931.open, down_cents,
                        time(9, 25), ENTRY_AT, "nuclear_open_stop_0931_exit", day_fee,
                    )
                    daily_pos_val[day] = 0.0
                    daily_rec_div[day] = lot.receivable_dividends
                    daily_real_cash[day] = lot.realized_proceeds
                    net_ret = (lot.realized_proceeds + lot.receivable_dividends) / lot.committed - 1.0
                    return _build_result("closed", "nuclear_open_stop_0931_exit", day, 0.0, net_ret)

        # 4b. Candidate B: VWAP trailing stop (strictly incremental prefix validation; #819 H-01/H-03/H-05).
        did_partial_1126 = False
        vwap_prefix_validated = False
        if config.exit_policy == "vwap_trail_stop_next_min":
            cum_vol_shares = 0.0
            cum_amount = 0.0
            running_min_low: float | None = None
            vwap_settled = False
            prev_moment = datetime.combine(day, time(9, 30))
            b1425_vw: _CausalMinuteBar | None = None
            v1425: float = 0.0

            for t_cur in CONTINUOUS_GRID_TO_1425:
                bar_cur, vol_lots, amt_cny, cur_corrupt = _validate_single_vwap_minute_bar(
                    minute, day, symbol, t_cur, down, up, prev_moment=prev_moment, is_exec_bar=False,
                )
                if cur_corrupt or bar_cur is None:
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                prev_moment = datetime.combine(day, t_cur)
                if t_cur == CHECK_1425:
                    b1425_vw = bar_cur
                    v1425 = vol_lots
                if vol_lots > 0.0:
                    cum_vol_shares += vol_lots * SHARES_PER_LOT
                    cum_amount += amt_cny
                    if running_min_low is None or bar_cur.low < running_min_low:
                        running_min_low = bar_cur.low
                else:
                    # #819 H-03: Zero-volume flat bar never triggers a new sell signal.
                    continue

                if t_cur < VWAP_START_TIME or t_cur > VWAP_END_TIME:
                    continue
                if cum_vol_shares <= 0.0:
                    continue
                vwap_val = cum_amount / cum_vol_shares
                if (
                    bar_cur.close > pre_c_val
                    and bar_cur.close < up - SEALED_TOLERANCE
                    and bar_cur.close < vwap_val
                ):
                    t_next = next_trading_minute(t_cur)
                    assert t_next is not None
                    bar_next, next_vol_lots, _, next_corrupt = _validate_single_vwap_minute_bar(
                        minute, day, symbol, t_next, down, up, prev_moment=prev_moment, is_exec_bar=True,
                    )
                    if next_corrupt or bar_next is None:
                        return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                    if next_vol_lots == 0.0 or bar_next.open <= down + SEALED_TOLERANCE:
                        # Unfillable execution bar (zero volume or limit-down open): expire order & continue.
                        lot.sell_blocked = True
                    else:
                        _update_segmented_mae(lot, running_min_low)
                        _update_segmented_mae(lot, bar_next.open)
                        _execute_sell(
                            day, idx, lot.remaining_qty, bar_next.open, down_cents,
                            t_cur, t_next, "vwap_trail_stop_next_min_exit", day_fee,
                        )
                        daily_pos_val[day] = 0.0
                        daily_rec_div[day] = lot.receivable_dividends
                        daily_real_cash[day] = lot.realized_proceeds
                        net_ret = (lot.realized_proceeds + lot.receivable_dividends) / lot.committed - 1.0
                        vwap_settled = True
                        return _build_result("closed", "vwap_trail_stop_next_min_exit", day, 0.0, net_ret)

            vwap_prefix_validated = True
            if not vwap_settled:
                # 14:25 fallback checkpoint -> 14:26 open execution (reuses VWAP-validated 14:25 bar
                # and enforces identical zero-vol non-trigger & off-grid bar guards; #819 H-03).
                if b1425_vw is None:
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                if v1425 > 0.0 and b1425_vw.close < up - SEALED_TOLERANCE:
                    b1426_vw, v1426, _, c1426 = _validate_single_vwap_minute_bar(
                        minute, day, symbol, EXEC_1426, down, up,
                        prev_moment=datetime.combine(day, CHECK_1425),
                        is_exec_bar=True,
                    )
                    if c1426 or b1426_vw is None:
                        return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                    if v1426 == 0.0 or b1426_vw.open <= down + SEALED_TOLERANCE:
                        lot.sell_blocked = True
                    else:
                        _update_segmented_mae(lot, running_min_low)
                        _update_segmented_mae(lot, b1426_vw.open)
                        _execute_sell(
                            day, idx, lot.remaining_qty, b1426_vw.open, down_cents,
                            CHECK_1425, EXEC_1426, "two_stage_1425_next_min_exit", day_fee,
                        )
                        daily_pos_val[day] = 0.0
                        daily_rec_div[day] = lot.receivable_dividends
                        daily_real_cash[day] = lot.realized_proceeds
                        net_ret = (lot.realized_proceeds + lot.receivable_dividends) / lot.committed - 1.0
                        return _build_result("closed", "two_stage_1425_next_min_exit", day, 0.0, net_ret)

        else:
            # 4c. Baseline (two_stage_limit_hold_next_min), Candidate A (partial), and Candidate C fallback.
            b1125 = causal_1125.get(symbol)
            if b1125 is None or not _in_band(b1125.close):
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)

            did_partial_1126 = False
            if b1125.close > pre_c_val and b1125.close < up - SEALED_TOLERANCE:
                b1126 = causal_1126.get(symbol)
                if b1126 is None or not _in_band(b1126.open) or symbol in corrupt_to_1125:
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                if b1126.open <= down + SEALED_TOLERANCE:
                    lot.sell_blocked = True
                else:
                    _update_segmented_mae(lot, low_to_1125.get(symbol))
                    _update_segmented_mae(lot, b1126.open)
                    if (
                        config.exit_policy == "two_stage_partial_hold_next_min"
                        and not lot.fills
                        and lot.remaining_qty >= 200
                    ):
                        half_lots = (lot.remaining_qty // 2) // 100
                        sell_qty = half_lots * 100
                        if sell_qty >= 100 and (lot.remaining_qty - sell_qty) >= 100:
                            _execute_sell(
                                day, idx, sell_qty, b1126.open, down_cents,
                                CHECK_1125, EXEC_1126, "partial_1125_next_min_exit", day_fee,
                            )
                            did_partial_1126 = True
                        else:
                            _execute_sell(
                                day, idx, lot.remaining_qty, b1126.open, down_cents,
                                CHECK_1125, EXEC_1126, "two_stage_1125_next_min_exit", day_fee,
                            )
                    else:
                        _execute_sell(
                            day, idx, lot.remaining_qty, b1126.open, down_cents,
                            CHECK_1125, EXEC_1126, "two_stage_1125_next_min_exit", day_fee,
                        )
                    if lot.remaining_qty == 0:
                        daily_pos_val[day] = 0.0
                        daily_rec_div[day] = lot.receivable_dividends
                        daily_real_cash[day] = lot.realized_proceeds
                        net_ret = (lot.realized_proceeds + lot.receivable_dividends) / lot.committed - 1.0
                        return _build_result("closed", "two_stage_1125_next_min_exit", day, 0.0, net_ret)

            # Checkpoint 2: 14:25 -> 14:26 (handles full position or remaining half after partial_1126).
            b1425 = causal_1425.get(symbol)
            if b1425 is None or not _in_band(b1425.close):
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            if b1425.close < up - SEALED_TOLERANCE:
                b1426 = causal_1426.get(symbol)
                if b1426 is None or not _in_band(b1426.open) or symbol in corrupt_to_1425:
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                if b1426.open <= down + SEALED_TOLERANCE:
                    lot.sell_blocked = True
                else:
                    if did_partial_1126:
                        # #819 H-04: Segmented MAE includes 11:26 execution bar low through 14:25.
                        post_low, post_corrupt = _segment_min_low_between(
                            minute, day, symbol, EXEC_1126, CHECK_1425, down, up,
                        )
                        if post_corrupt:
                            return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
                        _update_segmented_mae(lot, post_low)
                    else:
                        _update_segmented_mae(lot, low_to_1425.get(symbol))
                    _update_segmented_mae(lot, b1426.open)
                    reason_1426 = (
                        "partial_1425_remainder_next_min_exit"
                        if did_partial_1126
                        else "two_stage_1425_next_min_exit"
                    )
                    _execute_sell(
                        day, idx, lot.remaining_qty, b1426.open, down_cents,
                        CHECK_1425, EXEC_1426, reason_1426, day_fee,
                    )
                    daily_pos_val[day] = 0.0
                    daily_rec_div[day] = lot.receivable_dividends
                    daily_real_cash[day] = lot.realized_proceeds
                    net_ret = (lot.realized_proceeds + lot.receivable_dividends) / lot.committed - 1.0
                    return _build_result("closed", reason_1426, day, 0.0, net_ret)

        # 5. Held through intraday checkpoints (full or remainder): EOD close & MTM required.
        if (not vwap_prefix_validated and symbol in corrupt_to_1425) or not _is_finite_positive(daily_row.get("close")):
            return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
        closed_px = float(daily_row["close"])
        raw_daily_low = daily_row.get("low")
        if (
            not _in_band(closed_px)
            or not _is_finite_positive(raw_daily_low)
            or not _in_band(float(raw_daily_low))
            or float(raw_daily_low) > closed_px + 1e-9
        ):
            return _build_result("missing_data", "missing_exit_data", None, 0.0, None)

        # #819 H-04: Use today's actual partial-exit flag (never remaining_qty == initial_qty,
        # which breaks on subsequent days or stock-split days).
        if not did_partial_1126:
            _update_segmented_mae(lot, float(raw_daily_low))
        else:
            post_low, post_corrupt = _segment_min_low_between(
                minute, day, symbol, EXEC_1126, time(15, 0), down, up,
            )
            if post_corrupt:
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            _update_segmented_mae(lot, post_low if post_low is not None else closed_px)

        lot.last_known_price = closed_px
        lot.last_known_day = day

        if held_days >= config.max_hold_sessions:
            # #819 H-04/H5-04: Strictly causal check up to 15:00:00 (never inspect > 15:00:00),
            # reject null visible_at or null ts <= 15:00:00, validate uniqueness & exact 15:00:00
            # alignment, and fail closed to missing_data when non-limit-down day lacks 15:00 bar.
            exact_1500 = datetime.combine(day, time(15, 0))
            if _has_null_ts_or_visible_at(minute, symbol, up_to=exact_1500):
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            raw_1500_rows = (
                minute.filter(
                    (pl.col("symbol") == symbol)
                    & (pl.col("visible_at") > datetime.combine(day, time(14, 59)))
                    & (pl.col("visible_at") <= exact_1500)
                )
                if (not minute.is_empty() and {"symbol", "visible_at"}.issubset(minute.columns))
                else pl.DataFrame()
            )
            if raw_1500_rows.height > 1:
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            if raw_1500_rows.height == 1:
                r1500 = raw_1500_rows.row(0, named=True)
                if r1500.get("visible_at") != exact_1500 or r1500.get("_ts_subsec_nonzero"):
                    return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            b1500 = causal_1500.get(symbol)
            if not raw_1500_rows.is_empty() and b1500 is None:
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            if b1500 is not None and (
                not (_in_band(b1500.low) and _in_band(b1500.high))
                or abs(b1500.close - closed_px) > 0.015
            ):
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            is_limit_down_close = closed_px <= down + SEALED_TOLERANCE or (
                b1500 is not None and b1500.close <= down + SEALED_TOLERANCE
            )
            if not is_limit_down_close and b1500 is None:
                # Non-limit-down maturity day missing its 15:00 minute bar is missing data (H-04).
                return _build_result("missing_data", "missing_exit_data", None, 0.0, None)
            if is_limit_down_close:
                return _finalize_forced_mtm(day, idx, min(closed_px, down))
            _execute_sell(
                day, idx, lot.remaining_qty, closed_px, down_cents,
                time(15, 0), time(15, 0), "max_hold_close_exit", day_fee,
            )
            daily_pos_val[day] = 0.0
            daily_rec_div[day] = lot.receivable_dividends
            daily_real_cash[day] = lot.realized_proceeds
            net_ret = (lot.realized_proceeds + lot.receivable_dividends) / lot.committed - 1.0
            return _build_result("closed", "max_hold_close_exit", day, 0.0, net_ret)

        daily_pos_val[day] = lot.remaining_qty * closed_px
        daily_rec_div[day] = lot.receivable_dividends
        daily_real_cash[day] = lot.realized_proceeds

    # Window ended with unclosed remaining position (#819 M-02: compute valid MTM net_return).
    mtm_end = lot.remaining_qty * lot.last_known_price
    net_ret_end = (
        (lot.realized_proceeds + mtm_end + lot.receivable_dividends) / lot.committed - 1.0
        if (lot.committed > 0.0 and lot.last_known_price > 0.0)
        else None
    )
    return _build_result("window_end_unclosed", "window_end_unclosed", None, mtm_end, net_ret_end)


def resolve_authoritative_sessions(
    warehouse: Path,
    start_date: date,
    end_date: date,
    *,
    strict_completeness: bool = True,
) -> list[date]:
    """Resolve complete authoritative trading calendar slice ``[start_date, end_date]`` (#819 H5-01).

    Reads ``trading_calendar`` directly across ``[start_date, end_date]`` (supporting weekend or
    holiday endpoints without truncation) and fails closed if required daily table watermarks do
    not cover the last open trading session in ``[start_date, end_date]``.
    """
    if type(start_date) is not date or type(end_date) is not date:
        raise ValueError("start_date and end_date must be datetime.date")
    if end_date < start_date:
        raise ValueError(f"end_date {end_date} < start_date {start_date}")
    wh_root = Path(warehouse)
    if strict_completeness:
        from qsys.research.limit_up_v2.outcomes import _STRICT_REQUIRED_DAILY_TABLES

        cal_paths = list((wh_root / "trading_calendar").glob("year=*/part.parquet"))
        if not cal_paths:
            raise FileNotFoundError("authoritative trading_calendar is required for strict session resolution")
        cal_scan = pl.scan_parquet(cal_paths)
        cal_cols = set(cal_scan.collect_schema().names())
        if "market" in cal_cols:
            cal_scan = cal_scan.filter(pl.col("market") == "SSE")
        elif "exchange" in cal_cols:
            cal_scan = cal_scan.filter(pl.col("exchange") == "SSE")
        cal_df = (
            cal_scan
            .filter(pl.col("dt").is_between(start_date, end_date))
            .select("dt", "is_open")
            .sort("dt")
            .collect()
        )
        cal_map: dict[date, bool | None] = {}
        for r in cal_df.iter_rows(named=True):
            dt_val = r["dt"]
            open_val = r["is_open"]
            if dt_val in cal_map and cal_map[dt_val] != open_val:
                raise ValueError(f"conflicting trading_calendar status at {dt_val.isoformat()}")
            cal_map[dt_val] = open_val
        sessions: list[date] = []
        cur = start_date
        while cur <= end_date:
            if cur not in cal_map or cal_map[cur] is None:
                raise ValueError(
                    f"incomplete trading_calendar coverage at {cur.isoformat()} (missing or null is_open)"
                )
            if bool(cal_map[cur]):
                sessions.append(cur)
            cur += timedelta(days=1)
        if not sessions:
            return []
        last_open = sessions[-1]
        for table in _STRICT_REQUIRED_DAILY_TABLES:
            t_paths = list((wh_root / table).glob("year=*/part.parquet"))
            if not t_paths:
                raise ValueError(f"required warehouse table {table!r} has no partitions")
            df_max = pl.scan_parquet(t_paths).select(pl.col("dt").max().alias("m")).collect()
            val = df_max["m"][0] if df_max.height else None
            if not isinstance(val, date) or val < last_open:
                raise ValueError(
                    f"warehouse table {table!r} watermark {val} precedes last open session {last_open}"
                )
        return sessions

    cfg = OutcomeConfig(
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold_next_min",
        max_hold_sessions=1,
        strict_completeness=False,
    )
    full = _resolve_sessions(
        wh_root,
        start_date,
        end_date,
        cfg,
        target_dates={start_date, end_date},
    )
    return [d for d in full if start_date <= d <= end_date]


def preload_stage4_inputs(
    warehouse: Path,
    candidates: pl.DataFrame,
    *,
    max_hold_sessions: int = 15,
    strict_completeness: bool = True,
    calendar_start: date | None = None,
    calendar_end: date | None = None,
    max_session: date | None = None,
) -> PreloadedOutcomeInputs:
    """Load warehouse inputs once using #824's full-day partition loader & authoritative calendar."""
    full_sessions: list[date] | None = None
    eff_max_hold = max_hold_sessions
    eff_min_session = calendar_start
    eff_max_session = max_session
    if calendar_start is not None and calendar_end is not None:
        span_end = min(calendar_end, max_session) if max_session is not None else calendar_end
        full_sessions = resolve_authoritative_sessions(
            warehouse, calendar_start, span_end, strict_completeness=strict_completeness,
        )
        # Ensure daily bars remain loaded through the full split window so forced_mtm lots
        # continue marking to actual daily close on post-maturity sessions (#819 H5-03).
        eff_max_hold = max(max_hold_sessions, len(full_sessions))
        if eff_max_session is None and full_sessions:
            eff_max_session = full_sessions[-1]
    elif not candidates.is_empty() and "target_session" in candidates.columns:
        c_min = candidates["target_session"].min()
        if isinstance(c_min, date):
            eff_min_session = c_min
    cfg = OutcomeConfig(
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold_next_min",
        max_hold_sessions=eff_max_hold,
        strict_completeness=strict_completeness,
    )
    loaded = load_outcome_inputs(
        warehouse,
        candidates.select("prediction_date", "target_session", "symbol"),
        cfg,
        need_minutes=True,
        minute_exit_policies=("two_stage_limit_hold_next_min",),
        min_session=eff_min_session,
        max_session=eff_max_session,
        strict_unique_keys=True,
    )
    if full_sessions is not None:
        loaded = replace(loaded, sessions=full_sessions)
    return loaded
