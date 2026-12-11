"""Stage 4 (#819) event-ledger portfolio simulator, PIT dynamic sizing & paired MBB.

Pure offline research module (strictly isolated from production Arena / Freeze / Web).
Enforces all #819 causal & statistical invariants:
- Strict event ordering (B1): intraday sell proceeds become spendable ONLY on the next
  trading session; pre-open drawdown & exposure snapshots never peek at same-day exits;
  same-day order reservations never backfill unfilled picks in the same opening batch.
- Real cash & lot ledger (B2): whole-lot (100-share) sizing from actual budget, real
  AShareFeeModel commissions (5 CNY min), partial-exit cash release, and non-spendable
  forced_mtm / missing_data accounting.
- True daily close MTM NAV (B4): continuous daily equity curve across authoritative
  trading sessions for Sharpe, Calmar, MaxDD <= 15%, and paired Moving Block Bootstrap.
- Null-centered paired MBB (H6): synchronized block indices across candidate & baseline,
  signed Calmar = CAGR / MaxDD, degenerate-sample tracking, and multi-block sensitivity.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import hashlib
import json
import math
import random
from typing import Any, Literal

import numpy as np
import polars as pl

from qsys.backtest.fees import (
    ACCOUNT_COMMISSION_RATE,
    ACCOUNT_MIN_COMMISSION,
    AShareFeeModel,
)
from qsys.core.trading import Side
from qsys.research.limit_up_v2.outcomes import PreloadedOutcomeInputs, _is_finite_positive
from qsys.research.limit_up_v2.stage4_exit import (
    Stage4ExitConfig,
    Stage4LotResult,
    _is_valid_status_row,
    simulate_stage4_lot_exit,
    validate_entry_price_band,
    validate_strict_increasing_sessions,
)


SizingPolicy = Literal["equal_weight_10pct", "regime_confidence_dd_sizing"]
VALID_SIZING_POLICIES: tuple[SizingPolicy, ...] = (
    "equal_weight_10pct",
    "regime_confidence_dd_sizing",
)
ANNUALISATION_DAYS = 244.0


@dataclass(frozen=True)
class DynamicSizingConfig:
    sizing_policy: SizingPolicy = "equal_weight_10pct"
    base_weight: float = 0.10
    max_single_weight: float = 0.20
    min_single_weight: float = 0.02
    max_total_exposure: float = 1.00
    max_picks_per_day: int = 3
    # Regime multipliers (strictly T-day known sentiment_regime)
    mult_strong: float = 1.40
    mult_neutral: float = 1.00
    mult_weak: float = 0.60
    mult_freezing: float = 0.00
    # Confidence tier multipliers (strictly T-day known gate_rank & utility)
    high_utility_threshold: float = 0.03
    low_utility_threshold: float = 0.01
    mult_conf_high: float = 1.25
    mult_conf_normal: float = 1.00
    mult_conf_low: float = 0.75
    # PIT realized-drawdown throttle thresholds (strictly prior-settled NAV only)
    dd_warn_threshold: float = 0.05
    dd_severe_threshold: float = 0.10
    mult_dd_warn: float = 0.50
    mult_dd_severe: float = 0.25

    def __post_init__(self) -> None:
        if self.sizing_policy not in VALID_SIZING_POLICIES:
            raise ValueError(f"unsupported sizing_policy: {self.sizing_policy!r}")
        float_fields = (
            "base_weight", "max_single_weight", "min_single_weight", "max_total_exposure",
            "mult_strong", "mult_neutral", "mult_weak", "mult_freezing",
            "high_utility_threshold", "low_utility_threshold",
            "mult_conf_high", "mult_conf_normal", "mult_conf_low",
            "dd_warn_threshold", "dd_severe_threshold", "mult_dd_warn", "mult_dd_severe",
        )
        for fname in float_fields:
            fval = getattr(self, fname)
            if isinstance(fval, bool) or not isinstance(fval, (int, float)) or not math.isfinite(float(fval)):
                raise ValueError(f"{fname} must be a finite number (got {fval!r})")
        for mname in (
            "mult_strong", "mult_neutral", "mult_weak", "mult_freezing",
            "mult_conf_high", "mult_conf_normal", "mult_conf_low",
            "mult_dd_warn", "mult_dd_severe",
        ):
            if float(getattr(self, mname)) < 0.0:
                raise ValueError(f"{mname} must be >= 0")
        if self.low_utility_threshold > self.high_utility_threshold:
            raise ValueError("low_utility_threshold must be <= high_utility_threshold")
        if not (0.0 < self.base_weight <= self.max_single_weight <= self.max_total_exposure <= 1.0):
            raise ValueError("weights must satisfy 0 < base_weight <= max_single_weight <= max_total_exposure <= 1.0")
        if not (0.0 < self.min_single_weight <= self.base_weight):
            raise ValueError("min_single_weight must be in (0, base_weight]")
        if isinstance(self.max_picks_per_day, bool) or not isinstance(self.max_picks_per_day, int) or self.max_picks_per_day < 1:
            raise ValueError("max_picks_per_day must be an integer >= 1")
        if not (0.0 < self.dd_warn_threshold < self.dd_severe_threshold < 1.0):
            raise ValueError("dd thresholds must satisfy 0 < warn < severe < 1")

    def config_hash(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class PortfolioRunResult:
    exit_policy: str
    sizing_policy: str
    initial_capital: float
    sessions: tuple[date, ...]
    daily_nav: tuple[float, ...]
    daily_returns: tuple[float, ...]
    pit_realized_dd_series: tuple[float, ...]
    mtm_dd_series: tuple[float, ...]
    lot_results: tuple[Stage4LotResult, ...]
    counters: dict[str, int]
    metrics: dict[str, Any]


def compute_pit_target_weight(
    *,
    sentiment_regime: str | None,
    utility: float | None,
    day_rank: int,
    pit_realized_dd: float,
    config: DynamicSizingConfig,
) -> float:
    """Compute strictly PIT single-position target weight before cash/exposure capping."""
    if config.sizing_policy == "equal_weight_10pct":
        return config.base_weight

    # Unknown/missing sentiment_regime fails closed to weak multiplier (never inflates).
    regime_map = {
        "strong": config.mult_strong,
        "neutral": config.mult_neutral,
        "weak": config.mult_weak,
        "freezing": config.mult_freezing,
    }
    regime_mult = regime_map.get(str(sentiment_regime or "").lower(), config.mult_weak)
    if regime_mult <= 0.0:
        return 0.0

    u_val = float(utility) if (utility is not None and math.isfinite(float(utility))) else 0.0
    if day_rank == 1 and u_val >= config.high_utility_threshold:
        conf_mult = config.mult_conf_high
    elif u_val < config.low_utility_threshold:
        conf_mult = config.mult_conf_low
    else:
        conf_mult = config.mult_conf_normal

    if pit_realized_dd >= config.dd_severe_threshold:
        dd_mult = config.mult_dd_severe
    elif pit_realized_dd >= config.dd_warn_threshold:
        dd_mult = config.mult_dd_warn
    else:
        dd_mult = 1.0

    raw = config.base_weight * regime_mult * conf_mult * dd_mult
    return min(config.max_single_weight, max(0.0, raw))


def _series_max_drawdown(daily_returns: list[float] | tuple[float, ...]) -> float:
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in daily_returns:
        if not math.isfinite(r):
            return float("nan")
        equity *= 1.0 + r
        if equity <= 0.0:
            return 1.0
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _series_sharpe(daily_returns: list[float] | tuple[float, ...]) -> float | None:
    if len(daily_returns) < 2:
        return None
    arr = np.asarray(daily_returns, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        return None
    std = float(np.std(arr, ddof=1))
    if std <= 1e-12:
        return None
    return float(np.mean(arr) / std * math.sqrt(ANNUALISATION_DAYS))


def _series_signed_calmar(daily_returns: list[float] | tuple[float, ...]) -> float | None:
    """Signed Calmar = CAGR / MaxDD (retains negative sign for losing windows; None if degenerate)."""
    n = len(daily_returns)
    if n < 2:
        return None
    equity = 1.0
    for r in daily_returns:
        if not math.isfinite(r):
            return None
        equity *= 1.0 + r
    if equity <= 0.0:
        return None
    cagr = equity ** (ANNUALISATION_DAYS / float(n)) - 1.0
    mdd = _series_max_drawdown(daily_returns)
    if not math.isfinite(mdd) or mdd <= 1e-12:
        return None
    return float(cagr / mdd)


def validate_stage4_candidates(candidates: pl.DataFrame) -> None:
    """Shared fail-closed candidate contract validator (#819 B-01/H-01)."""
    if candidates.is_empty() and not candidates.columns:
        return
    req_cols = {"prediction_date", "target_session", "symbol", "outcome_filled"}
    if miss := req_cols - set(candidates.columns):
        raise ValueError(f"candidates missing required columns: {sorted(miss)}")
    # #819 H-01: Enforce strict column dtypes so ISO strings or ints never silently misalign or
    # raise unwrapped Polars ComputeError.
    for dcol in ("prediction_date", "target_session"):
        if candidates[dcol].dtype != pl.Date:
            raise ValueError(f"candidates column {dcol!r} must have dtype Date (got {candidates[dcol].dtype})")
    if candidates["symbol"].dtype not in (pl.Utf8, pl.String):
        raise ValueError(f"candidates column 'symbol' must have string dtype (got {candidates['symbol'].dtype})")
    if candidates["outcome_filled"].dtype != pl.Boolean:
        raise ValueError(
            f"candidates column 'outcome_filled' must have dtype Boolean (got {candidates['outcome_filled'].dtype})"
        )
    if "selected_for_trade" in candidates.columns and candidates["selected_for_trade"].dtype != pl.Boolean:
        raise ValueError(
            f"candidates column 'selected_for_trade' must have dtype Boolean (got {candidates['selected_for_trade'].dtype})"
        )
    if "gate_rank" in candidates.columns:
        gr_dtype = candidates["gate_rank"].dtype
        if not gr_dtype.is_integer():
            raise ValueError(f"candidates column 'gate_rank' must have integer dtype (got {gr_dtype})")
    if candidates.is_empty():
        return
    for col in ("prediction_date", "target_session", "symbol", "outcome_filled"):
        if candidates[col].null_count() > 0:
            raise ValueError(f"candidates contain null values in required column {col!r}")
    if "gate_rank" in candidates.columns:
        if candidates["gate_rank"].null_count() > 0 or candidates.filter(pl.col("gate_rank") < 1).height > 0:
            raise ValueError("candidates column 'gate_rank' must contain only integers >= 1 without nulls")
    dup_cnt = (
        candidates.group_by(["target_session", "symbol"])
        .len()
        .filter(pl.col("len") > 1)
        .height
    )
    if dup_cnt > 0:
        raise ValueError("candidates contain duplicate (target_session, symbol) keys")
    bad_order = candidates.filter(pl.col("prediction_date") >= pl.col("target_session")).height
    if bad_order > 0:
        raise ValueError("candidates violate strict prediction_date < target_session causality")
    filled_mask = pl.col("outcome_filled").fill_null(False)
    has_filled = candidates.filter(filled_mask).height > 0
    if has_filled:
        if "outcome_entry_price" not in candidates.columns:
            raise ValueError(
                "candidates contain outcome_filled=True rows but lack required "
                "'outcome_entry_price' column (#819 B-01)"
            )
        px_dtype = candidates["outcome_entry_price"].dtype
        if not px_dtype.is_numeric():
            raise ValueError(
                f"outcome_entry_price must be numeric (got {px_dtype})"
            )
        bad_px = candidates.filter(
            filled_mask
            & (
                pl.col("outcome_entry_price").is_null()
                | (~pl.col("outcome_entry_price").cast(pl.Float64).is_finite())
                | (pl.col("outcome_entry_price") <= 0)
            )
        ).height
        if bad_px > 0:
            raise ValueError(
                "candidates contain outcome_filled=True rows with invalid outcome_entry_price"
            )


def simulate_stage4_portfolio(
    candidates: pl.DataFrame,
    inputs: PreloadedOutcomeInputs,
    all_sessions: list[date],
    *,
    exit_config: Stage4ExitConfig = Stage4ExitConfig(),
    sizing_config: DynamicSizingConfig = DynamicSizingConfig(),
    initial_capital: float = 100_000.0,
) -> PortfolioRunResult:
    """Run strictly causal event-ledger portfolio simulation across ``all_sessions``."""
    if initial_capital <= 0.0 or not math.isfinite(initial_capital):
        raise ValueError("initial_capital must be finite and positive")
    # #819 B-02/H-02: Enforce strictly increasing unique sessions and contiguous slice alignment
    # against inputs.sessions so T+1 settlement days can never be silently skipped.
    validate_strict_increasing_sessions(all_sessions, "all_sessions")
    validate_strict_increasing_sessions(inputs.sessions, "inputs.sessions")
    try:
        slice_start = inputs.sessions.index(all_sessions[0])
    except ValueError as exc:
        raise ValueError(
            f"all_sessions start {all_sessions[0]} not found in inputs.sessions"
        ) from exc
    if list(inputs.sessions[slice_start : slice_start + len(all_sessions)]) != list(all_sessions):
        raise ValueError(
            "all_sessions must be a contiguous slice of authoritative inputs.sessions (#819 H-02)"
        )

    fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )

    validate_stage4_candidates(candidates)

    by_target_day: dict[date, list[dict[str, Any]]] = {}
    if not candidates.is_empty():
        # #819 M-05: Prefer frozen upstream gate_rank when present; fallback to (utility DESC, symbol ASC).
        if "gate_rank" in candidates.columns:
            sort_cols = ["target_session", "gate_rank", "symbol"]
            descending = [False, False, False]
        elif "utility" in candidates.columns:
            sort_cols = ["target_session", "utility", "symbol"]
            descending = [False, True, False]
        else:
            sort_cols = ["target_session", "symbol"]
            descending = [False, False]
        ordered = candidates.sort(sort_cols, descending=descending, nulls_last=True)
        for row in ordered.iter_rows(named=True):
            t_day = row["target_session"]
            by_target_day.setdefault(t_day, []).append(row)

    session_set = set(all_sessions)
    if not candidates.is_empty():
        out_of_axis = [d for d in by_target_day if d not in session_set]
        if out_of_axis:
            raise ValueError(
                f"candidates contain target_session outside all_sessions: {sorted(out_of_axis)[:5]}"
            )
    available_cash = float(initial_capital)
    # Pending sell proceeds, exposure releases & realized P&L strictly released on
    # cash_available_session (next session pre-open; B1 & H-03).
    pending_cash_releases: dict[date, float] = {}
    pending_exposure_releases: dict[date, float] = {}
    pending_realized_pnl: dict[date, float] = {}
    realized_equity = float(initial_capital)
    realized_peak = float(initial_capital)
    active_exposure = 0.0

    entered_lots: list[Stage4LotResult] = []

    daily_nav: list[float] = []
    daily_returns: list[float] = []
    pit_dd_series: list[float] = []
    mtm_dd_series: list[float] = []
    prev_close_nav = float(initial_capital)
    mtm_peak = float(initial_capital)

    counters: dict[str, int] = {
        "signals_seen": 0,
        "rejected_zero_weight": 0,
        "rejected_capital_or_exposure": 0,
        "rejected_below_one_lot": 0,
        "orders_reserved": 0,
        "unfilled_reserved": 0,
        "filled_entries": 0,
        "closed_lots": 0,
        "forced_mtm_lots": 0,
        "missing_data_lots": 0,
        "missing_entry_evidence_lots": 0,
        "window_end_unclosed_lots": 0,
        "sell_blocked_lots": 0,
        "partial_exit_lots": 0,
        "vwap_exit_lots": 0,
        "nuclear_exit_lots": 0,
    }

    for day in all_sessions:
        # 1. Pre-open settlement: release ONLY proceeds/exposure/PnL from strictly prior trade dates.
        if day in pending_cash_releases:
            available_cash += pending_cash_releases.pop(day)
        if day in pending_exposure_releases:
            active_exposure = max(0.0, active_exposure - pending_exposure_releases.pop(day))
        if day in pending_realized_pnl:
            realized_equity += pending_realized_pnl.pop(day)
            if realized_equity > realized_peak:
                realized_peak = realized_equity
        pit_realized_dd = (
            max(0.0, (realized_peak - realized_equity) / realized_peak)
            if realized_peak > 0.0
            else 0.0
        )
        pit_dd_series.append(pit_realized_dd)

        # 2. Pre-open entry batch (shares frozen pre-open NAV, exposure & PIT realized DD; B1/H2).
        day_candidates = by_target_day.get(day, [])[: sizing_config.max_picks_per_day]
        pre_batch_exposure = active_exposure
        batch_reserved_cash = 0.0
        batch_reserved_exposure = 0.0
        batch_committed_exposure = 0.0
        batch_refunds = 0.0

        for rank_idx, row in enumerate(day_candidates, start=1):
            counters["signals_seen"] += 1
            sym = str(row["symbol"])
            filled = bool(row.get("outcome_filled"))

            # #819 H5-02: Detect upstream missing entry evidence (using canonical outcome_fill_reason
            # and outcome_status) BEFORE weight/budget/lot gates so contaminated entries can never
            # masquerade as normal unfilled/rejected orders and pass data_quality_clean=True.
            if not filled:
                raw_status = str(row.get("outcome_status") or "").lower()
                raw_reason = str(
                    row.get("outcome_fill_reason")
                    or row.get("outcome_entry_reason")
                    or row.get("outcome_exit_reason")
                    or ""
                ).lower()
                if raw_status == "missing_data" or "missing" in raw_reason or raw_reason == "not_evaluated":
                    counters["missing_entry_evidence_lots"] += 1
                    continue

            # #819 H-01/H-06/H6-02: Validate entry limit band & entry-day status BEFORE budget/lot
            # gates so out-of-band filled prices fail closed and missing entry limits/status always
            # propagate to data_quality_clean=False.
            lim_row = inputs.limits_by_key.get((day, sym))
            raw_lu = lim_row.get("limit_up") if lim_row is not None else None
            raw_ld = lim_row.get("limit_down") if lim_row is not None else None
            if not _is_finite_positive(raw_lu) or not _is_finite_positive(raw_ld) or float(raw_ld) >= float(raw_lu):
                counters["missing_entry_evidence_lots"] += 1
                continue
            ref_px = float(raw_lu)
            lim_down = float(raw_ld)
            if filled:
                st_entry = inputs.status_by_key.get((day, sym))
                if (
                    not _is_valid_status_row(st_entry)
                    or st_entry["is_delisting"] is True
                    or st_entry["is_suspended"] is True
                ):
                    counters["missing_entry_evidence_lots"] += 1
                    continue
                entry_px = float(row["outcome_entry_price"])
                validate_entry_price_band(
                    entry_px, lim_down, ref_px, symbol=sym, entry_date=day,
                )

            # #819 M-03: Preserve validated integer upstream gate_rank for Top-1 sizing boost.
            eff_rank = int(row["gate_rank"]) if "gate_rank" in row else rank_idx

            w = compute_pit_target_weight(
                sentiment_regime=row.get("sentiment_regime"),
                utility=row.get("utility"),
                day_rank=eff_rank,
                pit_realized_dd=pit_realized_dd,
                config=sizing_config,
            )
            if w <= 0.0:
                counters["rejected_zero_weight"] += 1
                continue

            target_budget = w * prev_close_nav
            rem_exposure = max(
                0.0,
                sizing_config.max_total_exposure * prev_close_nav
                - (pre_batch_exposure + batch_reserved_exposure),
            )
            rem_cash = max(0.0, available_cash - batch_reserved_cash)
            alloc_budget = min(target_budget, rem_exposure, rem_cash)
            if alloc_budget < sizing_config.min_single_weight * prev_close_nav - 1e-9:
                counters["rejected_capital_or_exposure"] += 1
                continue

            # Account for buy fee when computing affordable whole lots (100 shares).
            qty = int(alloc_budget / ref_px / 100.0) * 100
            while qty >= 100:
                est_gross = qty * ref_px
                est_total = est_gross + fee_model.fee_for(Side.BUY, est_gross)
                if est_total <= alloc_budget + 1e-9:
                    break
                qty -= 100
            if qty < 100:
                counters["rejected_below_one_lot"] += 1
                continue

            reserved_amt = qty * ref_px + fee_model.fee_for(Side.BUY, qty * ref_px)
            batch_reserved_cash += reserved_amt
            batch_reserved_exposure += reserved_amt
            counters["orders_reserved"] += 1

            if not filled:
                counters["unfilled_reserved"] += 1
                batch_refunds += reserved_amt
                continue

            entry_px = float(row["outcome_entry_price"])
            actual_gross = entry_px * qty
            actual_committed = actual_gross + fee_model.fee_for(Side.BUY, actual_gross)
            if actual_committed > reserved_amt + 1e-9:
                raise ValueError(
                    f"actual_committed {actual_committed} exceeds reserved_amt {reserved_amt}"
                )
            # Refund unused price improvement (limit_up vs actual open fill) after batch.
            batch_refunds += reserved_amt - actual_committed
            counters["filled_entries"] += 1

            lot_res = simulate_stage4_lot_exit(
                inputs,
                symbol=sym,
                entry_date=day,
                entry_price=entry_px,
                initial_qty=qty,
                committed=actual_committed,
                config=exit_config,
                max_exit_session=all_sessions[-1],
            )
            entered_lots.append(lot_res)
            batch_committed_exposure += actual_committed

            if lot_res.status == "closed":
                counters["closed_lots"] += 1
            elif lot_res.status == "forced_mtm":
                counters["forced_mtm_lots"] += 1
            elif lot_res.status == "missing_data":
                counters["missing_data_lots"] += 1
            else:
                counters["window_end_unclosed_lots"] += 1
            if lot_res.sell_blocked:
                counters["sell_blocked_lots"] += 1
            if any(f.reason == "partial_1125_next_min_exit" for f in lot_res.fills):
                counters["partial_exit_lots"] += 1
            if any(f.reason == "vwap_trail_stop_next_min_exit" for f in lot_res.fills):
                counters["vwap_exit_lots"] += 1
            if any(f.reason == "nuclear_open_stop_0931_exit" for f in lot_res.fills):
                counters["nuclear_exit_lots"] += 1

            # #819 B-01 & H-03 & H-06: Consume frozen execution-time allocated_cost from each
            # ExitFillEvent so future stock splits never rewrite prior realized P&L / PIT DD.
            for ev in lot_res.fills:
                avail_sess = ev.cash_available_session
                if avail_sess is not None and avail_sess in session_set:
                    pending_cash_releases[avail_sess] = (
                        pending_cash_releases.get(avail_sess, 0.0) + ev.net_proceeds
                    )
                    pending_exposure_releases[avail_sess] = (
                        pending_exposure_releases.get(avail_sess, 0.0) + ev.allocated_cost
                    )
                    pending_realized_pnl[avail_sess] = (
                        pending_realized_pnl.get(avail_sess, 0.0) + (ev.net_proceeds - ev.allocated_cost)
                    )

        # Deduct actual committed cash & add actual committed exposure after batch completes (#819 H-02).
        available_cash = available_cash - batch_reserved_cash + batch_refunds
        active_exposure = pre_batch_exposure + batch_committed_exposure

        # 3. Daily close MTM NAV (B-02, B-03, B-04):
        # Strictly causal: in_transit_cash includes ONLY fills with trade_date <= day
        # whose cash has not yet been released into available_cash on or before day.
        in_transit_cash = sum(
            ev.net_proceeds
            for lr in entered_lots
            for ev in lr.fills
            if ev.trade_date <= day
            and (
                ev.cash_available_session is None
                or ev.cash_available_session not in session_set
                or ev.cash_available_session > day
            )
        )
        pos_mtm_total = 0.0
        rec_div_total = 0.0
        for lr in entered_lots:
            if lr.entry_date > day:
                continue
            if day in lr.daily_position_value:
                pos_mtm_total += lr.daily_position_value[day]
                rec_div_total += lr.daily_receivable_dividends.get(day, 0.0)
            elif lr.status in ("forced_mtm", "window_end_unclosed", "missing_data") and (
                lr.exit_date is None or day >= lr.exit_date
            ):
                # #819 B-03: missing_data uses remaining-qty mtm_terminal_value + receivable_dividends
                # (never double-counts already-sold shares via full committed).
                pos_mtm_total += lr.mtm_terminal_value
                rec_div_total += lr.receivable_dividends
            elif lr.status == "closed" and lr.exit_date is not None and day > lr.exit_date:
                rec_div_total += lr.receivable_dividends

        nav_today = available_cash + in_transit_cash + pos_mtm_total + rec_div_total
        day_ret = (nav_today / prev_close_nav - 1.0) if prev_close_nav > 0.0 else 0.0
        daily_nav.append(nav_today)
        daily_returns.append(day_ret)
        prev_close_nav = nav_today

        if nav_today > mtm_peak:
            mtm_peak = nav_today
        mtm_dd = max(0.0, (mtm_peak - nav_today) / mtm_peak) if mtm_peak > 0.0 else 0.0
        mtm_dd_series.append(mtm_dd)

    cum_return = daily_nav[-1] / initial_capital - 1.0
    max_dd = _series_max_drawdown(daily_returns)
    sharpe = _series_sharpe(daily_returns)
    calmar = _series_signed_calmar(daily_returns)
    closed_only_rets = [lr.net_return for lr in entered_lots if lr.status == "closed" and lr.net_return is not None]
    incl_mtm_rets = [lr.net_return for lr in entered_lots if lr.net_return is not None]

    def _win_payoff(rets: list[float]) -> tuple[float, float | None]:
        w_list = [r for r in rets if r > 0.0]
        l_list = [r for r in rets if r <= 0.0]
        wr = len(w_list) / len(rets) if rets else 0.0
        aw = sum(w_list) / len(w_list) if w_list else 0.0
        al = abs(sum(l_list) / len(l_list)) if l_list else 0.0
        pr = (aw / al) if al > 1e-12 else (float("inf") if aw > 0 else 0.0)
        return round(wr, 4), (round(pr, 4) if math.isfinite(pr) else None)

    closed_wr, closed_pr = _win_payoff(closed_only_rets)
    incl_wr, incl_pr = _win_payoff(incl_mtm_rets)
    dd_lag_max = max(
        (abs(m - p) for m, p in zip(mtm_dd_series, pit_dd_series, strict=True)),
        default=0.0,
    )

    metrics: dict[str, Any] = {
        "sessions": len(all_sessions),
        "annualisation_days": ANNUALISATION_DAYS,
        "initial_capital": initial_capital,
        "final_nav": round(daily_nav[-1], 2),
        "cum_return": round(cum_return, 6),
        "annualised_sharpe": round(sharpe, 4) if sharpe is not None else None,
        "signed_calmar": round(calmar, 4) if calmar is not None else None,
        "max_drawdown": round(max_dd, 6),
        "max_drawdown_within_15pct": bool(math.isfinite(max_dd) and max_dd <= 0.15),
        "win_rate": closed_wr,
        "payoff_ratio": closed_pr,
        "closed_only_count": len(closed_only_rets),
        "including_forced_mtm_win_rate": incl_wr,
        "including_forced_mtm_payoff_ratio": incl_pr,
        "including_forced_mtm_count": len(incl_mtm_rets),
        "max_mtm_vs_pit_realized_dd_lag": round(dd_lag_max, 6),
        "data_quality_clean": (
            counters["missing_data_lots"] == 0
            and counters["missing_entry_evidence_lots"] == 0
        ),
    }

    return PortfolioRunResult(
        exit_policy=exit_config.exit_policy,
        sizing_policy=sizing_config.sizing_policy,
        initial_capital=initial_capital,
        sessions=tuple(all_sessions),
        daily_nav=tuple(daily_nav),
        daily_returns=tuple(daily_returns),
        pit_realized_dd_series=tuple(pit_dd_series),
        mtm_dd_series=tuple(mtm_dd_series),
        lot_results=tuple(entered_lots),
        counters=counters,
        metrics=metrics,
    )


def paired_block_bootstrap_comparison(
    cand_returns: list[float] | tuple[float, ...],
    base_returns: list[float] | tuple[float, ...],
    *,
    block_sizes: tuple[int, ...] = (5, 10, 15),
    samples: int = 2_000,
    seed: int = 260,
) -> dict[str, Any]:
    """Paired Moving Block Bootstrap for ``ΔSharpe`` and ``ΔCalmar`` on a common day axis (#819 H6).

    - Draws synchronized non-circular blocks so cross-sectional day correlation is preserved.
    - Reports point estimates, 95% percentile CIs, null-centered one-sided p-values
      (``H0: delta <= 0`` with ``+1`` correction), and explicit degenerate-sample counts.
    """
    if samples < 10:
        raise ValueError("bootstrap samples must be >= 10")
    n = len(cand_returns)
    if n != len(base_returns):
        raise ValueError(f"paired bootstrap requires equal length series ({n} vs {len(base_returns)})")
    if n < 2:
        return {"insufficient_data": True, "sessions": n, "by_block_size": {}}

    obs_s_c = _series_sharpe(cand_returns)
    obs_s_b = _series_sharpe(base_returns)
    obs_c_c = _series_signed_calmar(cand_returns)
    obs_c_b = _series_signed_calmar(base_returns)

    obs_delta_sharpe = (obs_s_c - obs_s_b) if (obs_s_c is not None and obs_s_b is not None) else None
    obs_delta_calmar = (obs_c_c - obs_c_b) if (obs_c_c is not None and obs_c_b is not None) else None
    cand_mdd = _series_max_drawdown(cand_returns)
    base_mdd = _series_max_drawdown(base_returns)

    by_block: dict[str, Any] = {}
    for b_size in block_sizes:
        if int(b_size) < 1:
            raise ValueError(f"block_size must be >= 1 (got {b_size})")
        eff_b = min(int(b_size), n)
        max_start = n - eff_b
        n_starts = max_start + 1
        n_non_overlapping = n // eff_b
        # #819 H-08/M-01: Require both >= 5 distinct starts AND >= 5 non-overlapping blocks.
        if n_starts < 5 or n_non_overlapping < 5:
            by_block[str(b_size)] = {
                "effective_block_size": eff_b,
                "distinct_block_starts": n_starts,
                "non_overlapping_blocks": n_non_overlapping,
                "insufficient_blocks": True,
                "delta_sharpe": {
                    "observed_delta": round(obs_delta_sharpe, 4) if obs_delta_sharpe is not None else None,
                    "ci95_low": None,
                    "ci95_high": None,
                    "one_sided_p_value": None,
                    "valid_replicates": 0,
                    "degenerate_replicates": 0,
                },
                "delta_calmar": {
                    "observed_delta": round(obs_delta_calmar, 4) if obs_delta_calmar is not None else None,
                    "ci95_low": None,
                    "ci95_high": None,
                    "one_sided_p_value": None,
                    "valid_replicates": 0,
                    "degenerate_replicates": 0,
                },
            }
            continue
        rng = random.Random(seed + eff_b * 1009)
        sharpe_deltas: list[float] = []
        calmar_deltas: list[float] = []
        deg_sharpe = 0
        deg_calmar = 0

        for _ in range(samples):
            c_sample: list[float] = []
            b_sample: list[float] = []
            while len(c_sample) < n:
                start = rng.randint(0, max_start)
                c_sample.extend(cand_returns[start : start + eff_b])
                b_sample.extend(base_returns[start : start + eff_b])
            c_sample = c_sample[:n]
            b_sample = b_sample[:n]

            sc = _series_sharpe(c_sample)
            sb = _series_sharpe(b_sample)
            if sc is not None and sb is not None:
                sharpe_deltas.append(sc - sb)
            else:
                deg_sharpe += 1

            cc = _series_signed_calmar(c_sample)
            cb = _series_signed_calmar(b_sample)
            if cc is not None and cb is not None:
                calmar_deltas.append(cc - cb)
            else:
                deg_calmar += 1

        def _summarise_delta(
            deltas: list[float], obs_delta: float | None, degenerate: int,
        ) -> dict[str, Any]:
            valid_n = len(deltas)
            if valid_n == 0 or obs_delta is None:
                return {
                    "observed_delta": round(obs_delta, 4) if obs_delta is not None else None,
                    "ci95_low": None,
                    "ci95_high": None,
                    "one_sided_p_value": None,
                    "valid_replicates": valid_n,
                    "degenerate_replicates": degenerate,
                }
            arr = np.asarray(deltas, dtype=np.float64)
            if float(np.std(arr)) <= 1e-12:
                return {
                    "observed_delta": round(obs_delta, 4),
                    "ci95_low": None,
                    "ci95_high": None,
                    "one_sided_p_value": None,
                    "valid_replicates": valid_n,
                    "degenerate_replicates": degenerate,
                    "zero_variance_replicates": True,
                }
            ci_lo = float(np.quantile(arr, 0.025))
            ci_hi = float(np.quantile(arr, 0.975))
            # Null-centered one-sided p-value: under H0 (delta=0), shift bootstrap distribution
            # by -obs_delta and measure P(centered_delta >= obs_delta) with +1 correction.
            centered = arr - obs_delta
            ge_count = int(np.sum(centered >= obs_delta))
            p_val = (ge_count + 1) / (valid_n + 1)
            return {
                "observed_delta": round(obs_delta, 4),
                "ci95_low": round(ci_lo, 4),
                "ci95_high": round(ci_hi, 4),
                "one_sided_p_value": round(float(p_val), 4),
                "valid_replicates": valid_n,
                "degenerate_replicates": degenerate,
            }

        by_block[str(b_size)] = {
            "effective_block_size": eff_b,
            "insufficient_blocks": False,
            "delta_sharpe": _summarise_delta(sharpe_deltas, obs_delta_sharpe, deg_sharpe),
            "delta_calmar": _summarise_delta(calmar_deltas, obs_delta_calmar, deg_calmar),
        }

    return {
        "insufficient_data": False,
        "sessions": n,
        "samples": samples,
        "seed": seed,
        "candidate_max_drawdown": round(cand_mdd, 6),
        "baseline_max_drawdown": round(base_mdd, 6),
        "candidate_mdd_within_15pct": bool(math.isfinite(cand_mdd) and cand_mdd <= 0.15),
        "by_block_size": by_block,
    }
