"""Stage B: Dual-path strictly causal ignition simulation for First-Board v2 (#795).

Enforces strict causal timeline separation:
  bar_end (ts) -> available_at (visible_at >= ts) -> decision_at -> order_arrival_at -> exact next bar open
Never back-fills a bar's own open from a signal computed on that bar's close/volume.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import polars as pl

from qsys.backtest.fees import ACCOUNT_COMMISSION_RATE, ACCOUNT_MIN_COMMISSION, AShareFeeModel
from qsys.backtest.slippage import FixedRateSlippage
from qsys.core.trading import Side
from qsys.research.limit_up_v2.outcomes import (
    SEALED_TOLERANCE,
    _to_cents,
    simulate_exit_from_entry,
)


def _round_cents(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _validate_board_limit_band(
    symbol: str,
    pre_close: float,
    limit_up: float,
    limit_down: float,
) -> tuple[bool, float]:
    """Verify A-share limit_up & limit_down match exact Mainboard 10% or GEM 20% cents band."""
    if symbol.startswith("30") and symbol.endswith(".SZ"):
        nominal_pct = 0.20
    elif (symbol.startswith("60") and symbol.endswith(".SH")) or (
        symbol.startswith("00") and symbol.endswith(".SZ")
    ):
        nominal_pct = 0.10
    else:
        return False, 0.0
    if not (
        math.isfinite(pre_close)
        and math.isfinite(limit_up)
        and math.isfinite(limit_down)
        and pre_close > 0
        and limit_up > 0
        and limit_down > 0
    ):
        return False, 0.0
    exp_up = _round_cents(pre_close * (1.0 + nominal_pct))
    exp_down = _round_cents(pre_close * (1.0 - nominal_pct))
    if abs(limit_up - exp_up) <= 0.015 and abs(limit_down - exp_down) <= 0.015:
        return True, nominal_pct
    return False, 0.0


def _in_half_open_limit_frac(
    price: float,
    pre_close: float,
    limit_pct: float,
    min_frac: float,
    max_frac: float,
) -> bool:
    """Exact Decimal half-open range check ``min_frac <= (price/pre_close - 1)/limit_pct < max_frac``.

    Prevents IEEE-754 rounding drift on exact cent boundaries (e.g. 10.00 -> 11.20 on 20% GEM
    producing 0.5999999999999995 < 0.60).
    """
    if not (
        math.isfinite(price)
        and math.isfinite(pre_close)
        and math.isfinite(limit_pct)
        and math.isfinite(min_frac)
        and math.isfinite(max_frac)
    ):
        return False
    d_price = Decimal(str(price))
    d_pre = Decimal(str(pre_close))
    d_lim = Decimal(str(limit_pct))
    if d_pre <= 0 or d_lim <= 0:
        return False
    frac = (d_price - d_pre) / (d_pre * d_lim)
    return Decimal(str(min_frac)) <= frac < Decimal(str(max_frac))


@dataclass(frozen=True)
class IgnitionConfig:
    """Parameters for Path A (early momentum) and Path B (intraday breakout) ignition.

    Thresholds are expressed as fractions of the stock's daily limit band (``limit_pct``)
    so 10% Mainboard and 20% ChiNext/GEM share consistent economic semantics.
    """

    # Path A: early first-minute momentum (consumes ts=09:31 at its visible_at, fills at exact next bar open)
    # 0.15..0.60 of limit_pct -> +1.5%..+6.0% on 10% mainboard, +3.0%..+12.0% on 20% GEM
    path_a_gap_min_limit_frac: float = 0.15
    path_a_gap_max_limit_frac: float = 0.60
    path_a_min_vol_ratio: float = 3.0       # 09:31 amount / (T-day avg per-minute amount)
    path_a_protect_buffer: float = 0.02     # max willing price above signal bar close

    # Path B: intraday breakout (ts >= 09:31, decision_at <= 09:59, exec_bar ts <= 10:00)
    # 0.50..0.85 of limit_pct -> +5.0%..+8.5% on 10% mainboard, +10.0%..+17.0% on 20% GEM
    path_b_min_limit_frac: float = 0.50
    path_b_max_limit_frac: float = 0.85
    path_b_min_vol_ratio: float = 3.0       # trigger-minute amount / (T-day avg per-minute amount)
    path_b_protect_buffer: float = 0.02
    path_b_last_decision: time = time(9, 59)
    path_b_last_exec: time = time(10, 0)

    # Shared execution & exit
    cash_per_slot: float = 10_000.0
    slippage_rate: float = 0.0005
    exit_policy: str = "two_stage_limit_hold"
    max_hold_sessions: int = 15
    strict_completeness: bool = True
    historical_stamp_duty: bool = True

    def __post_init__(self) -> None:
        if not (0.0 < self.path_a_gap_min_limit_frac < self.path_a_gap_max_limit_frac < 1.0):
            raise ValueError("invalid path_a gap limit fraction bounds")
        if not (0.0 < self.path_b_min_limit_frac < self.path_b_max_limit_frac < 1.0):
            raise ValueError("invalid path_b limit fraction bounds")


def _minute_partition(warehouse: Path, day: date) -> Path:
    return warehouse / "bar_minute_1m" / f"year={day.year}" / f"date={day:%Y%m%d}" / "part.parquet"


def _causal_exec_bar(
    sym_bars: list[dict[str, Any]],
    order_arrival_at: datetime,
    *,
    last_exec: datetime,
) -> dict[str, Any] | None:
    """Return the exact next 1-minute bar ``ts == order_arrival_at + 1min`` (zero look-ahead, no skipping)."""
    expected_exec_ts = order_arrival_at + timedelta(minutes=1)
    if expected_exec_ts > last_exec:
        return None
    for bar in sym_bars:
        if bar["ts"] == expected_exec_ts:
            return bar
    return None


def _attempt_fill_on_exec_bar(
    exec_bar: dict[str, Any] | None,
    *,
    limit_up: float,
    protect_price: float,
    cash_per_slot: float,
    slippage: FixedRateSlippage,
    fee_model: AShareFeeModel,
) -> tuple[bool, float | None, int, str]:
    if exec_bar is None:
        return False, None, 0, "missing_exec_bar"
    raw_open = exec_bar.get("open")
    raw_vol = exec_bar.get("volume")
    if (
        raw_open is None
        or raw_vol is None
        or not math.isfinite(float(raw_open))
        or not math.isfinite(float(raw_vol))
        or float(raw_open) <= 0
        or float(raw_vol) <= 0
    ):
        return False, None, 0, "zero_volume_or_invalid_exec_bar"
    opened = float(raw_open)
    if opened >= limit_up - SEALED_TOLERANCE:
        return False, None, 0, "exec_open_sealed_at_limit"
    fill_px = _to_cents(slippage.adjust(Side.BUY, opened))
    if fill_px > protect_price + 1e-6 or fill_px > _to_cents(limit_up) + 1e-6:
        return False, None, 0, "exec_open_above_protect"
    # H8: ensure qty * fill_px + buy_fee <= cash_per_slot (no budget overrun on high-priced stocks).
    qty = int(cash_per_slot / fill_px / 100) * 100
    while qty > 0 and (qty * fill_px + fee_model.fee_for(Side.BUY, qty * fill_px)) > cash_per_slot + 1e-6:
        qty -= 100
    if qty <= 0:
        return False, None, 0, "budget_below_one_lot"
    return True, fill_px, qty, "filled_causal_future_open"


def _load_target_day_context(
    warehouse: Path,
    target_day: date,
    symbols: list[str],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
]:
    from qsys.data.query import WarehouseQuery
    from qsys.data.storage import Warehouse

    wh_root = Path(warehouse)
    query = WarehouseQuery(Warehouse(wh_root))
    daily = query.bar_daily(
        symbols, target_day, target_day,
        columns=("symbol", "dt", "open", "high", "low", "close", "pre_close"),
    )
    limits = query.price_limit_daily(symbols, target_day, target_day)
    daily_map = {str(r["symbol"]): r for r in daily.iter_rows(named=True)}
    limit_map = {str(r["symbol"]): r for r in limits.iter_rows(named=True)}

    flags_map: dict[str, dict[str, Any]] = {}
    flg_paths = list((wh_root / "daily_flags").glob("year=*/part.parquet"))
    if flg_paths:
        f_df = (
            pl.scan_parquet(flg_paths)
            .filter((pl.col("dt") == target_day) & pl.col("symbol").is_in(symbols))
            .select("symbol", "is_st")
            .collect()
        )
        flags_map = {str(r["symbol"]): r for r in f_df.iter_rows(named=True)}

    status_map: dict[str, dict[str, Any]] = {}
    sts_paths = list((wh_root / "security_status_daily").glob("year=*/part.parquet"))
    if sts_paths:
        s_df = (
            pl.scan_parquet(sts_paths)
            .filter((pl.col("dt") == target_day) & pl.col("symbol").is_in(symbols))
            .select("symbol", "is_suspended", "is_delisting")
            .collect()
        )
        status_map = {str(r["symbol"]): r for r in s_df.iter_rows(named=True)}

    minute_map: dict[str, list[dict[str, Any]]] = {}
    part = _minute_partition(wh_root, target_day)
    if part.is_file():
        m_df = query.bar_minute_1m(
            symbols,
            datetime.combine(target_day, time(9, 30)),
            datetime.combine(target_day, time(10, 5)),
            columns=("symbol", "ts", "open", "high", "low", "close", "volume", "amount", "visible_at"),
        ).sort(["symbol", "ts"])
        for r in m_df.iter_rows(named=True):
            ts_val = r.get("ts")
            vis_val = r.get("visible_at")
            if not isinstance(ts_val, datetime) or not isinstance(vis_val, datetime):
                # H-R2-5: fail-closed skip bars with missing ts or visible_at
                continue
            if vis_val < ts_val:
                raise ValueError(f"non-causal minute bar: visible_at {vis_val} < ts {ts_val}")
            minute_map.setdefault(str(r["symbol"]), []).append(r)
    return daily_map, limit_map, flags_map, status_map, minute_map


def _simulate_ignition_entries(
    warehouse: Path,
    candidates: pl.DataFrame,
    config: IgnitionConfig,
    *,
    path_kind: str,
) -> pl.DataFrame:
    """Simulate strictly causal entries for Path A or Path B, then delegate exits to shared engine."""
    required = {"prediction_date", "target_session", "symbol", "amount"}
    if missing := required - set(candidates.columns):
        raise ValueError(f"candidates miss required columns: {sorted(missing)}")
    if candidates.is_empty():
        return candidates.with_columns(
            pl.lit(path_kind).alias("path_kind"),
            pl.lit(False).alias("signal_triggered"),
            pl.lit(None, dtype=pl.Datetime).alias("decision_at"),
            pl.lit(None, dtype=pl.Datetime).alias("exec_bar_start"),
            pl.lit(None, dtype=pl.Datetime).alias("exec_at"),
            pl.lit(False).alias("outcome_filled"),
            pl.lit("").alias("outcome_fill_reason"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_entry_price"),
            pl.lit(0, dtype=pl.Int64).alias("outcome_entry_qty"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_net_return"),
            pl.lit(None, dtype=pl.Date).alias("outcome_exit_date"),
            pl.lit(None, dtype=pl.Time).alias("outcome_exit_time"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_exit_price"),
            pl.lit("").alias("outcome_exit_reason"),
            pl.lit(False).alias("outcome_sell_blocked"),
            pl.lit(None, dtype=pl.Int64).alias("outcome_holding_days"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_mae"),
        )

    slippage = FixedRateSlippage(config.slippage_rate)
    buy_fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )
    indexed = candidates.with_row_index("_row_idx")
    records: list[dict[str, Any]] = []

    for (target_day,), grp in indexed.partition_by("target_session", as_dict=True, maintain_order=True).items():
        assert isinstance(target_day, date)
        syms = sorted(grp["symbol"].unique().to_list())
        daily_map, limit_map, flags_map, status_map, minute_map = _load_target_day_context(
            warehouse, target_day, syms,
        )
        last_exec_dt = datetime.combine(target_day, config.path_b_last_exec)
        last_dec_dt = datetime.combine(target_day, config.path_b_last_decision)
        t0931 = datetime.combine(target_day, time(9, 31))

        for row in grp.iter_rows(named=True):
            idx = int(row["_row_idx"])
            sym = str(row["symbol"])
            t_amt = float(row["amount"] or 0.0)
            avg_min_amt = t_amt / 240.0 if t_amt > 0 else 0.0
            d_row = daily_map.get(sym)
            l_row = limit_map.get(sym)
            f_row = flags_map.get(sym)
            s_row = status_map.get(sym)
            bars = minute_map.get(sym, [])

            base_rec: dict[str, Any] = {
                "_row_idx": idx,
                "path_kind": path_kind,
                "signal_triggered": False,
                "decision_at": None,
                "exec_bar_start": None,
                "exec_at": None,
                "outcome_filled": False,
                "outcome_fill_reason": "no_signal",
                "outcome_entry_price": None,
                "outcome_entry_qty": 0,
            }
            # H5: re-verify target-day eligibility (non-ST, non-suspended, non-delisting, 10%/20% band).
            if (
                f_row is None
                or f_row.get("is_st") is not False
                or s_row is None
                or s_row.get("is_suspended") is not False
                or s_row.get("is_delisting") is not False
            ):
                base_rec["outcome_fill_reason"] = "ineligible_target_status"
                records.append(base_rec)
                continue
            if (
                d_row is None
                or l_row is None
                or d_row.get("pre_close") is None
                or l_row.get("limit_up") is None
                or l_row.get("limit_down") is None
                or not math.isfinite(float(d_row["pre_close"]))
                or not math.isfinite(float(l_row["limit_up"]))
                or not math.isfinite(float(l_row["limit_down"]))
                or float(d_row["pre_close"]) <= 0
                or not bars
            ):
                base_rec["outcome_fill_reason"] = "missing_intraday_or_limit"
                records.append(base_rec)
                continue

            pre_close = float(d_row["pre_close"])
            limit_up = float(l_row["limit_up"])
            limit_down = float(l_row["limit_down"])
            valid_band, limit_pct = _validate_board_limit_band(sym, pre_close, limit_up, limit_down)
            if not valid_band:
                base_rec["outcome_fill_reason"] = "ineligible_target_limit_band"
                records.append(base_rec)
                continue

            if path_kind == "path_a_early_ignition":
                bar_0931 = next((b for b in bars if b["ts"] == t0931), None)
                if bar_0931 is None:
                    base_rec["outcome_fill_reason"] = "missing_0931_bar"
                    records.append(base_rec)
                    continue
                raw_open = bar_0931.get("open")
                raw_close = bar_0931.get("close")
                raw_amt = bar_0931.get("amount")
                if (
                    raw_open is None or raw_close is None or raw_amt is None
                    or not math.isfinite(float(raw_open))
                    or not math.isfinite(float(raw_close))
                    or not math.isfinite(float(raw_amt))
                    or float(raw_open) <= 0 or float(raw_close) <= 0 or float(raw_amt) <= 0
                ):
                    base_rec["outcome_fill_reason"] = "invalid_0931_bar"
                    records.append(base_rec)
                    continue
                opened = float(raw_open)
                closed = float(raw_close)
                bar_amt = float(raw_amt)
                vol_ratio = (bar_amt / avg_min_amt) if avg_min_amt > 0 else 0.0
                if not _in_half_open_limit_frac(
                    opened,
                    pre_close,
                    limit_pct,
                    config.path_a_gap_min_limit_frac,
                    config.path_a_gap_max_limit_frac,
                ):
                    base_rec["outcome_fill_reason"] = "gap_outside_range"
                    records.append(base_rec)
                    continue
                if not math.isfinite(vol_ratio) or vol_ratio < config.path_a_min_vol_ratio:
                    base_rec["outcome_fill_reason"] = "low_0931_volume_ratio"
                    records.append(base_rec)
                    continue
                decision_at: datetime = bar_0931["visible_at"]
                exec_bar = _causal_exec_bar(
                    bars, decision_at, last_exec=datetime.combine(target_day, time(9, 35)),
                )
                protect = min(
                    _to_cents(closed * (1.0 + config.path_a_protect_buffer)),
                    _to_cents(limit_up),
                )
                filled, fill_px, qty, reason = _attempt_fill_on_exec_bar(
                    exec_bar,
                    limit_up=limit_up,
                    protect_price=protect,
                    cash_per_slot=config.cash_per_slot,
                    slippage=slippage,
                    fee_model=buy_fee_model,
                )
                exec_ts = exec_bar["ts"] if exec_bar is not None else None
                base_rec.update({
                    "signal_triggered": True,
                    "decision_at": decision_at,
                    "exec_bar_start": (exec_ts - timedelta(minutes=1)) if exec_ts is not None else None,
                    "exec_at": exec_ts,
                    "outcome_filled": filled,
                    "outcome_fill_reason": reason,
                    "outcome_entry_price": fill_px,
                    "outcome_entry_qty": qty,
                })
                records.append(base_rec)
            else:
                # Path B: strictly continuous trading bars ts >= 09:31 (exclude 09:30 auction bar),
                # visible_at <= 09:59, ordered by (visible_at, ts); first trigger wins.
                triggered_bar: dict[str, Any] | None = None
                for b in sorted(bars, key=lambda x: (x["visible_at"], x["ts"])):
                    if b["ts"] < t0931:
                        continue
                    vis: datetime = b["visible_at"]
                    if vis > last_dec_dt:
                        continue
                    raw_close = b.get("close")
                    raw_amt = b.get("amount")
                    if (
                        raw_close is None or raw_amt is None
                        or not math.isfinite(float(raw_close))
                        or not math.isfinite(float(raw_amt))
                        or float(raw_close) <= 0 or float(raw_amt) <= 0
                    ):
                        continue
                    vol_ratio = (float(raw_amt) / avg_min_amt) if avg_min_amt > 0 else 0.0
                    if (
                        math.isfinite(vol_ratio)
                        and _in_half_open_limit_frac(
                            float(raw_close),
                            pre_close,
                            limit_pct,
                            config.path_b_min_limit_frac,
                            config.path_b_max_limit_frac,
                        )
                        and vol_ratio >= config.path_b_min_vol_ratio
                    ):
                        triggered_bar = b
                        break
                if triggered_bar is None:
                    records.append(base_rec)
                    continue
                decision_at = triggered_bar["visible_at"]
                exec_bar = _causal_exec_bar(bars, decision_at, last_exec=last_exec_dt)
                protect = min(
                    _to_cents(float(triggered_bar["close"]) * (1.0 + config.path_b_protect_buffer)),
                    _to_cents(limit_up),
                )
                filled, fill_px, qty, reason = _attempt_fill_on_exec_bar(
                    exec_bar,
                    limit_up=limit_up,
                    protect_price=protect,
                    cash_per_slot=config.cash_per_slot,
                    slippage=slippage,
                    fee_model=buy_fee_model,
                )
                exec_ts = exec_bar["ts"] if exec_bar is not None else None
                base_rec.update({
                    "signal_triggered": True,
                    "decision_at": decision_at,
                    "exec_bar_start": (exec_ts - timedelta(minutes=1)) if exec_ts is not None else None,
                    "exec_at": exec_ts,
                    "outcome_filled": filled,
                    "outcome_fill_reason": reason,
                    "outcome_entry_price": fill_px,
                    "outcome_entry_qty": qty,
                })
                records.append(base_rec)

    entry_df = pl.DataFrame(records, schema_overrides={
        "decision_at": pl.Datetime,
        "exec_bar_start": pl.Datetime,
        "exec_at": pl.Datetime,
        "outcome_entry_price": pl.Float64,
        "outcome_entry_qty": pl.Int64,
    })
    merged = indexed.join(entry_df, on="_row_idx", how="left", validate="1:1")

    filled_rows = merged.filter(pl.col("outcome_filled"))
    if filled_rows.is_empty():
        return merged.drop("_row_idx").with_columns(
            pl.lit(None, dtype=pl.Float64).alias("outcome_net_return"),
            pl.lit(None, dtype=pl.Date).alias("outcome_exit_date"),
            pl.lit(None, dtype=pl.Time).alias("outcome_exit_time"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_exit_price"),
            pl.lit("").alias("outcome_exit_reason"),
            pl.lit(False).alias("outcome_sell_blocked"),
            pl.lit(None, dtype=pl.Int64).alias("outcome_holding_days"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_mae"),
        )

    exits = simulate_exit_from_entry(
        warehouse,
        filled_rows.select(
            "_row_idx",
            "prediction_date",
            "target_session",
            "symbol",
            "outcome_fill_reason",
            "outcome_entry_price",
            "outcome_entry_qty",
        ),
        exit_policy=config.exit_policy,  # type: ignore[arg-type]
        slippage_rate=config.slippage_rate,
        max_hold_sessions=config.max_hold_sessions,
        strict_completeness=config.strict_completeness,
        historical_stamp_duty=config.historical_stamp_duty,
    ).select(
        "_row_idx",
        "outcome_net_return",
        "outcome_exit_date",
        "outcome_exit_time",
        "outcome_exit_price",
        "outcome_exit_reason",
        "outcome_sell_blocked",
        "outcome_holding_days",
        "outcome_mae",
    )
    return (
        merged.join(exits, on="_row_idx", how="left", validate="1:1")
        .drop("_row_idx")
        .with_columns(
            pl.col("outcome_exit_reason").fill_null(""),
            pl.col("outcome_sell_blocked").fill_null(False),
        )
    )


def simulate_path_a_early_ignition(
    warehouse: Path,
    candidates: pl.DataFrame,
    config: IgnitionConfig = IgnitionConfig(),
) -> pl.DataFrame:
    """Path A: early 09:31 momentum ignition with strictly future exec_bar open fill."""
    return _simulate_ignition_entries(
        warehouse, candidates, config, path_kind="path_a_early_ignition",
    )


def simulate_path_b_intraday_breakout(
    warehouse: Path,
    candidates: pl.DataFrame,
    config: IgnitionConfig = IgnitionConfig(),
) -> pl.DataFrame:
    """Path B: 09:31-10:00 intraday breakout ignition with strictly future exec_bar open fill."""
    return _simulate_ignition_entries(
        warehouse, candidates, config, path_kind="path_b_intraday_breakout",
    )
