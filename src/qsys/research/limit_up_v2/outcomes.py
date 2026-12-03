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

And two exit policies with full A-share fees, slippage, corporate actions (with
20% short-term dividend tax), equity-based MAE, limit-down sell-block carryover,
and explicit ``forced_mark_to_market`` valuation for positions still locked at
``max_hold_sessions`` so extreme left-tail losses are never silently dropped.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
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
ExitPolicy = Literal["next_open", "two_stage_limit_hold"]
VALID_ENTRY_MODES: tuple[EntryMode, ...] = ("overnight_limit_queue", "auction_limit_gate")
VALID_EXIT_POLICIES: tuple[ExitPolicy, ...] = ("next_open", "two_stage_limit_hold")

ENTRY_AT = time(9, 31)
CHECK_1125 = time(11, 25)
AFTERNOON_START = time(13, 0)
CHECK_1425 = time(14, 25)
SEALED_TOLERANCE = 0.005
SHORT_TERM_DIVIDEND_TAX_RATE = 0.20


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
    entry_price_buffer: float = 0.03
    require_minute_entry: bool = False
    max_hold_sessions: int = 15
    forced_mtm_haircut: float = 0.05
    chunk_sessions: int = 20

    def __post_init__(self) -> None:
        if self.entry_mode not in VALID_ENTRY_MODES:
            raise ValueError(f"unsupported entry_mode: {self.entry_mode!r}")
        if self.exit_policy not in VALID_EXIT_POLICIES:
            raise ValueError(f"unsupported exit_policy: {self.exit_policy!r}")
        if self.gap_min >= self.gap_max:
            raise ValueError("gap_min must be below gap_max")
        if self.cash_per_slot <= 0:
            raise ValueError("cash_per_slot must be positive")
        if self.chunk_sessions < 1:
            raise ValueError("chunk_sessions must be positive")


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
        if row["close"] is not None and float(row["close"]) > 0
    }


def _entry_minutes(frame: pl.DataFrame, day: date) -> dict[str, MinuteBar]:
    if frame.is_empty():
        return {}
    moment = datetime.combine(day, ENTRY_AT)
    rows = (
        frame.filter(pl.col("visible_at") == moment)
        .sort(["symbol", "ts"])
        .group_by("symbol", maintain_order=True)
        .last()
    )
    return {
        row["symbol"]: MinuteBar(float(row["open"]), float(row["low"]))
        for row in rows.iter_rows(named=True)
        if row["open"] is not None and row["low"] is not None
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
    protect = min(_to_cents(opened * (1.0 + config.entry_price_buffer)), _to_cents(limit_up))
    qty = int(config.cash_per_slot / protect / 100) * 100
    if qty <= 0:
        return None, 0, "position_budget_below_one_lot"
    if minute_bar is not None:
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

    from qsys.data.query import WarehouseQuery
    from qsys.data.storage import Warehouse

    wh = Warehouse(Path(warehouse))
    query = WarehouseQuery(wh)

    indexed = candidates.with_row_index("row_index")
    symbols = sorted(indexed["symbol"].unique().to_list())
    first_target = indexed["target_session"].min()
    last_target = indexed["target_session"].max()
    assert isinstance(first_target, date) and isinstance(last_target, date)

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
    sessions = all_sessions[: end_idx + 1]

    flags_paths = list((Path(warehouse) / "daily_flags").glob("year=*/part.parquet"))
    status_paths = list((Path(warehouse) / "security_status_daily").glob("year=*/part.parquet"))

    actions = query.corporate_actions(symbols)
    actions_by_key = {(r["ex_date"], r["symbol"]): r for r in actions.iter_rows(named=True)}

    # P0-1: canonical two-level bar_minute_1m partition discovery (year=*/date=*/part.parquet).
    has_minutes = bool(minute_bar_files(Path(warehouse)))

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

    def _settle_lot(
        lot: _Lot,
        exit_price: float,
        exit_day: date,
        exit_reason: str,
    ) -> None:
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

    # P0-5: stream daily/limit/status/flags in bounded date chunks while keeping ``active``
    # lots across chunk boundaries (zero selection bias, exact key-for-key parity).
    chunk_size = max(1, config.chunk_sessions)
    for chunk_start in range(0, len(sessions), chunk_size):
        chunk_days = sessions[chunk_start : chunk_start + chunk_size]
        c_first, c_last = chunk_days[0], chunk_days[-1]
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

        daily = query.bar_daily(
            chunk_symbols, c_first, c_last,
            columns=("symbol", "dt", "open", "high", "low", "close", "pre_close"),
        )
        daily_by_key = {(r["dt"], r["symbol"]): r for r in daily.iter_rows(named=True)}

        limits = query.price_limit_daily(chunk_symbols, c_first, c_last)
        limits_by_key = {(r["dt"], r["symbol"]): r for r in limits.iter_rows(named=True)}

        st_flags_by_key: dict[tuple[date, str], bool] = {}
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
                (r["dt"], r["symbol"]): bool(r["is_st"]) for r in fl_df.iter_rows(named=True)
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
            status_by_key = {(r["dt"], r["symbol"]): r for r in st_df.iter_rows(named=True)}

        for day in chunk_days:
            entering = by_day.get(day)
            wanted = sorted(
                {lot.symbol for lot in active}
                | (set(entering["symbol"].to_list()) if entering is not None else set())
            )
            minute = (
                query.bar_minute_1m(
                    wanted,
                    datetime.combine(day, time(9, 30)),
                    datetime.combine(day, CHECK_1425),
                    columns=("symbol", "ts", "open", "low", "close", "visible_at"),
                )
                if (has_minutes and wanted)
                else pl.DataFrame()
            )
            prices_1125 = _latest_prices(minute, day, CHECK_1125)
            # P1-6: 14:25 checkpoint requires an afternoon bar (>= 13:00); never reuse 11:30.
            prices_1425 = _latest_prices(minute, day, CHECK_1425, min_time=AFTERNOON_START)

            remaining: list[_Lot] = []
            for lot in active:
                daily_row = daily_by_key.get((day, lot.symbol))
                limit = limits_by_key.get((day, lot.symbol))
                action = actions_by_key.get((day, lot.symbol))
                if action is not None:
                    # P1-5: 20% short-term dividend tax for holding period <= 1 month.
                    gross_div = lot.qty * float(action.get("cash_per_share") or 0.0)
                    lot.cash_dividend_net += gross_div * (1.0 - SHORT_TERM_DIVIDEND_TAX_RATE)
                    lot.qty += int(lot.qty * float(action.get("stock_per_share") or 0.0))
                if daily_row is not None:
                    # For next_open exits, avoid counting post-exit intraday lows on the exit day.
                    if config.exit_policy != "next_open" and daily_row["low"] is not None:
                        _update_lot_mae(lot, float(daily_row["low"]))
                    if daily_row["close"] is not None and float(daily_row["close"]) > 0:
                        lot.last_known_price = float(daily_row["close"])
                        lot.last_known_day = day

                held_days = positions[day] - positions[lot.entry_date]
                missing_price_fields = (
                    daily_row is None
                    or limit is None
                    or daily_row.get("open") is None
                    or daily_row.get("close") is None
                    or limit.get("limit_up") is None
                    or limit.get("limit_down") is None
                )
                if missing_price_fields:
                    st_day = status_by_key.get((day, lot.symbol))
                    is_susp = bool(st_day and st_day.get("is_suspended"))
                    if not is_susp:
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
                    if (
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

                # P0-3 + P2: cap held positions at max_hold_sessions; distinguish limit-down
                # lock-in (conservative haircut) from continuous limit-up hold (close mark).
                if held_days >= config.max_hold_sessions:
                    if lot.sell_blocked:
                        base_px = min(float(daily_row["close"]), down)
                        mtm_px = max(0.01, base_px * (1.0 - config.forced_mtm_haircut))
                        _settle_lot(lot, mtm_px, day, "forced_mark_to_market")
                    else:
                        _settle_lot(
                            lot,
                            slippage.adjust(Side.SELL, float(daily_row["close"])),
                            day,
                            "max_hold_close_exit",
                        )
                else:
                    remaining.append(lot)
            active = remaining

            if entering is None:
                continue
            entry_minutes = _entry_minutes(minute, day)
            for row in entering.iter_rows(named=True):
                idx = int(row["row_index"])
                result = results[idx]
                symbol = str(row["symbol"])
                st_row = status_by_key.get((day, symbol))
                if st_row is not None and (
                    st_row.get("is_suspended") or st_row.get("is_delisting")
                ):
                    result["outcome_fill_reason"] = "suspended_or_delisting"
                    continue
                if st_flags_by_key.get((day, symbol), False):
                    result["outcome_fill_reason"] = "st_on_target_session"
                    continue
                daily_row = daily_by_key.get((day, symbol))
                limit = limits_by_key.get((day, symbol))
                if daily_row is None or limit is None:
                    result["outcome_fill_reason"] = "missing_daily_or_limit"
                    continue
                limit_up = float(limit["limit_up"])
                if config.entry_mode == "overnight_limit_queue":
                    price, reason = _decide_overnight_queue_entry(
                        daily_row, limit_up, queue_open_stress=config.queue_open_stress,
                    )
                    qty = int(config.cash_per_slot / limit_up / 100) * 100 if price is not None else 0
                    if price is not None and qty <= 0:
                        price, reason = None, "position_budget_below_one_lot"
                else:
                    price, qty, reason = _decide_auction_gate_entry(
                        idx, symbol, day, daily_row, limit_up, entry_minutes.get(symbol),
                        config=config, slippage=slippage, entry_rule=entry_rule,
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
                lot = _Lot(
                    idx, symbol, day, float(price), int(qty), float(committed),
                    last_known_price=float(daily_row["close"]), last_known_day=day,
                )
                # P1-6: include entry-day intraday low in MAE so broken-board crashes are captured.
                if daily_row["low"] is not None:
                    _update_lot_mae(lot, float(daily_row["low"]))
                active.append(lot)

    # P0-2 & P0-3: only force mark-to-market if the position truly reached max_hold_sessions.
    # Positions truncated by the end of available warehouse data stay window_end_unclosed
    # so Arena backfill never freezes premature outcomes.
    last_day = sessions[-1]
    for lot in active:
        held_days = positions[last_day] - positions[lot.entry_date]
        if held_days >= config.max_hold_sessions:
            mtm_px = max(0.01, lot.last_known_price * (1.0 - config.forced_mtm_haircut))
            _settle_lot(lot, mtm_px, last_day, "forced_mark_to_market")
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
