"""Offline strictly causal 1-minute intraday backtest engine for Stage 2 (#817).

Drives the shared ``step_intraday_signal_state()`` state machine over historical
``bar_minute_1m`` partitions with vectorized Polars market/L2 LOO context, fills
strictly on ``visible_at == decision_at + 1min``, and delegates exits to
``limit_up_v2.outcomes.simulate_exit_from_entry()``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from qsys.backtest.fees import ACCOUNT_COMMISSION_RATE, ACCOUNT_MIN_COMMISSION, AShareFeeModel
from qsys.backtest.slippage import FixedRateSlippage
from qsys.core.trading import Side
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.research.first_board_v2.funnel import assign_split
from qsys.research.first_board_v2.ignition import _validate_board_limit_band
from qsys.research.first_board_v2.portfolio import EventPortfolioConfig, simulate_event_portfolio
from qsys.research.limit_up_v2.intraday_signals import (
    IntradaySignalConfig,
    IntradaySignalEvent,
    IntradaySignalState,
    IntradayTriggerDecision,
    MORNING_START_VISIBLE,
    step_intraday_signal_state,
)
from qsys.research.limit_up_v2.outcomes import (
    ExitPolicy,
    SEALED_TOLERANCE,
    _to_cents,
    simulate_exit_from_entry,
)


@dataclass(frozen=True)
class IntradayBacktestConfig:
    """Execution and exit settings for offline intraday backtesting.

    Note on exit engine (#824): default ``two_stage_limit_hold`` preserves legacy
    ``limit_up_v2.outcomes.simulate_exit_from_entry`` (same-bar checkpoint close exit);
    pass ``exit_policy="two_stage_limit_hold_next_min"`` for strict causal next-minute
    open execution (11:25->11:26, 14:25->14:26) without EOD close pre-dependency.
    """

    signal: IntradaySignalConfig = IntradaySignalConfig()
    mainboard_only: bool = False
    cash_per_slot: float = 10_000.0
    slippage_rate: float = 0.0005
    max_volume_participation: float = 0.10
    exit_policy: ExitPolicy = "two_stage_limit_hold"
    max_hold_sessions: int = 15
    strict_completeness: bool = True
    historical_stamp_duty: bool = True

    def __post_init__(self) -> None:
        if not math.isfinite(self.cash_per_slot) or self.cash_per_slot <= 0:
            raise ValueError("cash_per_slot must be finite and positive")
        if not math.isfinite(self.slippage_rate) or self.slippage_rate < 0:
            raise ValueError("slippage_rate must be finite and >= 0")
        if (
            not math.isfinite(self.max_volume_participation)
            or self.max_volume_participation <= 0
            or self.max_volume_participation > 1.0
        ):
            raise ValueError("max_volume_participation must be in (0, 1.0]")
        if self.max_hold_sessions < 1:
            raise ValueError("max_hold_sessions must be >= 1")


def _minute_partition(warehouse: Path, day: date) -> Path:
    return (
        Path(warehouse)
        / "bar_minute_1m"
        / f"year={day.year}"
        / f"date={day.strftime('%Y%m%d')}"
        / "part.parquet"
    )


def _load_pit_l2_map(warehouse: Path, target_day: date) -> pl.DataFrame:
    """Load strictly PIT unique L2 industry mapping for ``target_day`` (membership_count == 1)."""
    ind_root = Path(warehouse) / "industry_membership"
    files = sorted(ind_root.glob("part.parquet")) + sorted(ind_root.glob("year=*/part.parquet"))
    if not files:
        return pl.DataFrame(schema={"symbol": pl.String, "l2_code": pl.String})
    lf = pl.scan_parquet(files)
    cols = set(lf.collect_schema().names())
    if not {"symbol", "l2_code", "in_date"}.issubset(cols):
        return pl.DataFrame(schema={"symbol": pl.String, "l2_code": pl.String})
    cond = pl.col("in_date") <= target_day
    if "out_date" in cols:
        cond = cond & (pl.col("out_date").is_null() | (pl.col("out_date") > target_day))
    active = (
        lf.filter(cond)
        .select(
            pl.col("symbol").cast(pl.String),
            pl.col("l2_code").cast(pl.String).str.strip_chars().alias("l2_code"),
        )
        .filter(pl.col("l2_code").is_not_null() & (pl.col("l2_code") != ""))
        .unique()
        .collect()
    )
    if active.is_empty():
        return pl.DataFrame(schema={"symbol": pl.String, "l2_code": pl.String})
    counts = active.group_by("symbol").len().filter(pl.col("len") == 1).select("symbol")
    return active.join(counts, on="symbol", how="inner")


def _load_day_limits_all(warehouse: Path, target_day: date) -> pl.DataFrame:
    """Load all-market price limits for ``target_day`` via WarehouseQuery."""
    query = WarehouseQuery(Warehouse(Path(warehouse)))
    try:
        df = query.price_limit_daily(None, target_day, target_day)
    finally:
        con = getattr(query, "_con", None)
        if con is not None:
            con.close()
    if df.is_empty():
        return pl.DataFrame(
            schema={"symbol": pl.String, "limit_up": pl.Float64, "limit_down": pl.Float64, "pre_close": pl.Float64}
        )
    keep = [c for c in ("symbol", "limit_up", "limit_down", "pre_close") if c in df.columns]
    return df.select(keep).unique(subset=["symbol"], keep="last")


def _load_day_candidate_metadata(
    warehouse: Path,
    target_day: date,
    symbols: list[str],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, bool | None],
    dict[str, bool | None],
]:
    """Load target-day daily bars, price limits, ST flag, and delisting flag (NO is_suspended leak)."""
    wh_root = Path(warehouse)
    query = WarehouseQuery(Warehouse(wh_root))
    try:
        daily = query.bar_daily(
            symbols,
            target_day,
            target_day,
            columns=("symbol", "dt", "open", "high", "low", "close", "pre_close"),
        )
        limits = query.price_limit_daily(symbols, target_day, target_day)
    finally:
        con = getattr(query, "_con", None)
        if con is not None:
            con.close()
    daily_map = {str(r["symbol"]): r for r in daily.iter_rows(named=True)}
    limit_map = {str(r["symbol"]): r for r in limits.iter_rows(named=True)}

    st_map: dict[str, bool | None] = {}
    flg_year = wh_root / "daily_flags" / f"year={target_day.year}" / "part.parquet"
    flg_paths = [flg_year] if flg_year.is_file() else sorted((wh_root / "daily_flags").glob("year=*/part.parquet"))
    if flg_paths:
        f_df = (
            pl.scan_parquet(flg_paths)
            .filter((pl.col("dt") == target_day) & pl.col("symbol").is_in(symbols))
            .select("symbol", "is_st")
            .unique(subset=["symbol"], keep="last")
            .collect()
        )
        st_map = {str(r["symbol"]): r["is_st"] for r in f_df.iter_rows(named=True)}

    delist_map: dict[str, bool | None] = {}
    sts_year = wh_root / "security_status_daily" / f"year={target_day.year}" / "part.parquet"
    sts_paths = [sts_year] if sts_year.is_file() else sorted((wh_root / "security_status_daily").glob("year=*/part.parquet"))
    if sts_paths:
        s_df = (
            pl.scan_parquet(sts_paths)
            .filter((pl.col("dt") == target_day) & pl.col("symbol").is_in(symbols))
            .select("symbol", "is_delisting")
            .unique(subset=["symbol"], keep="last")
            .collect()
        )
        delist_map = {str(r["symbol"]): r["is_delisting"] for r in s_df.iter_rows(named=True)}

    return daily_map, limit_map, st_map, delist_map


def load_ref_daily_amounts(
    warehouse: Path,
    target_day: date,
    symbols: list[str],
) -> dict[str, float]:
    """Load strictly PIT ``max(prev_day_amount, avg5_amount)`` from warehouse ``bar_daily`` (``dt < target_day``)."""
    if not symbols:
        return {}
    query = WarehouseQuery(Warehouse(Path(warehouse)))
    try:
        prev_bars = query.bar_daily(
            symbols,
            target_day - timedelta(days=20),
            target_day - timedelta(days=1),
            columns=("symbol", "dt", "amount"),
        )
    finally:
        con = getattr(query, "_con", None)
        if con is not None:
            con.close()
    if prev_bars.is_empty():
        return {}
    agg = (
        prev_bars.filter(pl.col("amount").is_finite() & (pl.col("amount") > 0))
        .sort(["symbol", "dt"])
        .group_by("symbol")
        .agg(
            pl.col("amount").last().alias("last_amt"),
            pl.col("amount").tail(5).mean().alias("avg5_amt"),
        )
    )
    out: dict[str, float] = {}
    for r in agg.iter_rows(named=True):
        vals = [
            float(v)
            for v in (r["last_amt"], r["avg5_amt"])
            if v is not None and math.isfinite(float(v)) and float(v) > 0
        ]
        if vals:
            out[str(r["symbol"])] = max(vals)
    return out


def _safe_float(val: Any) -> float:
    if val is None:
        return math.nan
    try:
        return float(val)
    except (TypeError, ValueError):
        return math.nan


def _safe_int_score(val: Any) -> int:
    if val is None:
        return 0
    try:
        f = float(val)
    except (TypeError, ValueError):
        return 0
    return int(f) if math.isfinite(f) else 0


def _build_day_minute_frames(
    warehouse: Path,
    target_day: date,
    candidate_symbols: list[str],
    all_limits: pl.DataFrame,
    l2_map: pl.DataFrame,
) -> dict[str, list[dict[str, Any]]]:
    """Vectorized Polars market/L2 LOO context + per-candidate sorted minute bars for ``target_day``."""
    part = _minute_partition(warehouse, target_day)
    if not part.is_file() or all_limits.is_empty():
        return {}

    raw = pl.read_parquet(
        part,
        columns=["symbol", "ts", "visible_at", "open", "high", "low", "close", "volume", "amount"],
    )
    if raw.is_empty():
        return {}

    # Fail-closed causality check on visible_at >= ts
    bad = raw.filter(
        pl.col("ts").is_null()
        | pl.col("visible_at").is_null()
        | (pl.col("visible_at") < pl.col("ts"))
    )
    if bad.height > 0:
        raise ValueError(
            f"non-causal or null visible_at in {part}: {bad.height} offending rows"
        )

    # Cross-source parity (Audit Blocker-1 & High-1 & Medium-1):
    # Include only valid same-day continuous session bars (09:31..11:30, 13:01..15:00).
    vis_t = pl.col("visible_at").dt.time()
    bars = (
        raw.filter(
            (pl.col("ts").dt.date() == target_day)
            & (pl.col("visible_at").dt.date() == target_day)
            & (
                ((vis_t >= MORNING_START_VISIBLE) & (vis_t <= time(11, 30)))
                | ((vis_t >= time(13, 1)) & (vis_t <= time(15, 0)))
            )
        )
        .sort(["symbol", "visible_at", "ts"])
        .unique(subset=["symbol", "visible_at"], keep="last")
    )
    if bars.is_empty():
        return {}

    # Join all-market limit_up and PIT L2 membership for vectorized market & sector counts
    cum_high_expr = (
        pl.when(pl.col("high").is_finite())
        .then(pl.col("high"))
        .otherwise(None)
        .cum_max()
        .forward_fill()
        .over("symbol")
    )
    enriched = (
        bars.join(all_limits.select("symbol", "limit_up"), on="symbol", how="inner")
        .join(l2_map, on="symbol", how="left")
        .sort(["symbol", "visible_at"])
        .with_columns(
            (
                pl.col("close").is_finite()
                & pl.col("limit_up").is_finite()
                & (pl.col("close") >= pl.col("limit_up") - SEALED_TOLERANCE)
            ).fill_null(False).alias("_at_limit_close"),
            (
                pl.col("limit_up").is_finite()
                & cum_high_expr.is_not_null()
                & (cum_high_expr >= pl.col("limit_up") - SEALED_TOLERANCE)
            ).fill_null(False).alias("_ever_touched"),
        )
    )

    mkt_ctx = (
        enriched.group_by("visible_at")
        .agg(
            pl.col("_at_limit_close").sum().cast(pl.Int64).alias("market_sealed_count"),
            pl.col("_ever_touched").sum().cast(pl.Int64).alias("market_touched_count"),
        )
        .with_columns(
            pl.when(pl.col("market_touched_count") > 0)
            .then(pl.col("market_sealed_count") / pl.col("market_touched_count"))
            .otherwise(None)
            .alias("market_seal_rate")
        )
    )

    l2_ctx = (
        enriched.filter(pl.col("l2_code").is_not_null())
        .group_by(["visible_at", "l2_code"])
        .agg(pl.col("_at_limit_close").sum().cast(pl.Int64).alias("_l2_sealed_total"))
    )

    cand = (
        enriched.filter(pl.col("symbol").is_in(candidate_symbols))
        .join(mkt_ctx, on="visible_at", how="left")
        .join(l2_ctx, on=["visible_at", "l2_code"], how="left")
        .sort(["symbol", "visible_at"])
        .with_columns(
            pl.when(pl.col("amount").is_finite() & (pl.col("amount") > 0))
            .then(pl.col("amount"))
            .otherwise(0.0)
            .cum_sum()
            .over("symbol")
            .alias("cum_amount"),
            (
                pl.col("_l2_sealed_total").fill_null(0)
                - pl.col("_at_limit_close").cast(pl.Int64)
            )
            .clip(lower_bound=0)
            .alias("sector_sealed_count"),
            pl.col("market_sealed_count").fill_null(0),
        )
    )

    out: dict[str, list[dict[str, Any]]] = {}
    for row in cand.iter_rows(named=True):
        out.setdefault(str(row["symbol"]), []).append(row)
    return out


def _attempt_causal_fill(
    bars_by_visible: dict[datetime, dict[str, Any]],
    decision: IntradayTriggerDecision,
    *,
    limit_up: float,
    cash_per_slot: float,
    slippage: FixedRateSlippage,
    fee_model: AShareFeeModel,
    max_volume_participation: float = 0.10,
) -> tuple[bool, float | None, int, str, datetime | None, datetime | None]:
    """Fill strictly on exact next minute bar ``visible_at == decision_at + 1min``."""
    expected_vis = decision.decision_at + timedelta(minutes=1)
    exec_bar = bars_by_visible.get(expected_vis)
    if exec_bar is None:
        return False, None, 0, "missing_exec_bar", None, None

    exec_ts = exec_bar["ts"]
    exec_vis = exec_bar["visible_at"]
    if not (decision.decision_at <= exec_ts <= exec_vis):
        return False, None, 0, "non_causal_exec_bar", exec_ts, exec_vis

    raw_open = exec_bar.get("open")
    raw_low = exec_bar.get("low")
    raw_vol = exec_bar.get("volume")
    if (
        raw_open is None
        or raw_low is None
        or raw_vol is None
        or not math.isfinite(float(raw_open))
        or not math.isfinite(float(raw_low))
        or not math.isfinite(float(raw_vol))
        or float(raw_open) <= 0
        or float(raw_low) <= 0
        or float(raw_vol) <= 0
    ):
        return False, None, 0, "zero_volume_or_invalid_exec_bar", exec_ts, exec_vis

    opened = float(raw_open)
    lowed = float(raw_low)
    bar_volume = float(raw_vol)
    # Zero winner's-curse: if next minute opens OR stays locked at limit_up, unfillable.
    if opened >= limit_up - SEALED_TOLERANCE or lowed >= limit_up - SEALED_TOLERANCE:
        return False, None, 0, "exec_bar_sealed_at_limit", exec_ts, exec_vis

    fill_px = _to_cents(slippage.adjust(Side.BUY, opened))
    if fill_px > decision.protect_price + 1e-6 or fill_px > _to_cents(limit_up) + 1e-6:
        return False, None, 0, "exec_open_above_protect", exec_ts, exec_vis

    budget_qty = int(cash_per_slot / fill_px / 100) * 100
    while (
        budget_qty > 0
        and (budget_qty * fill_px + fee_model.fee_for(Side.BUY, budget_qty * fill_px)) > cash_per_slot + 1e-6
    ):
        budget_qty -= 100
    if budget_qty <= 0:
        return False, None, 0, "budget_below_one_lot", exec_ts, exec_vis

    # BAR_MINUTE_1M.volume is in LOTS (1 lot = 100 shares; see schema.py:236).
    # Participation cap in shares = floor(bar_volume_lots * max_volume_participation) * 100.
    max_vol_qty = int(bar_volume * max_volume_participation) * 100
    if max_vol_qty <= 0:
        return False, None, 0, "exec_bar_volume_below_one_lot", exec_ts, exec_vis

    qty = min(budget_qty, max_vol_qty)
    reason = (
        "filled_causal_next_minute_vol_capped"
        if qty < budget_qty
        else "filled_causal_next_minute"
    )
    return True, fill_px, qty, reason, exec_ts, exec_vis


def _resolve_ref_daily_amount(
    row: dict[str, Any],
    warehouse_ref_amt: float | None = None,
) -> float:
    """Authoritative warehouse PIT baseline (dt < target_day) takes strict precedence over candidate columns."""
    if warehouse_ref_amt is not None and math.isfinite(warehouse_ref_amt) and warehouse_ref_amt > 0:
        return warehouse_ref_amt
    vals: list[float] = []
    for key in ("prev_day_amount", "avg_amount_5d_prev"):
        raw = row.get(key)
        if raw is not None:
            f = _safe_float(raw)
            if math.isfinite(f) and f > 0:
                vals.append(f)
    return max(vals) if vals else 0.0


def _resolve_slot_priority_score(row: dict[str, Any], decision: IntradayTriggerDecision) -> int:
    """Deterministic causal integer priority score for ``simulate_event_portfolio``."""
    for key in ("signal_score", "utility", "funnel_score"):
        raw = row.get(key)
        if raw is not None:
            f = float(raw)
            if math.isfinite(f):
                return int(round(f * 10_000)) if key != "funnel_score" else int(f)
    return int(round(decision.bar_vol_ratio * 1_000))


def run_intraday_signal_backtest(
    warehouse: Path,
    candidates: pl.DataFrame,
    config: IntradayBacktestConfig = IntradayBacktestConfig(),
) -> pl.DataFrame:
    """Run strictly causal intraday signal backtest across candidate symbol-days."""
    required = {"prediction_date", "target_session", "symbol"}
    if missing := required - set(candidates.columns):
        raise ValueError(f"candidates miss required columns: {sorted(missing)}")

    # Fail-closed causality & dtype check on candidate table (Audit High-1 & High-3)
    if candidates.schema["prediction_date"] != pl.Date or candidates.schema["target_session"] != pl.Date:
        raise ValueError(
            "non-causal candidates: prediction_date and target_session must be pl.Date "
            f"(got {candidates.schema['prediction_date']} and {candidates.schema['target_session']})"
        )
    if not candidates.is_empty():
        bad_dates = candidates.filter(
            pl.col("prediction_date").is_null()
            | pl.col("target_session").is_null()
            | (pl.col("prediction_date") >= pl.col("target_session"))
        )
        if bad_dates.height > 0:
            raise ValueError(
                f"non-causal candidates: {bad_dates.height} rows have prediction_date >= target_session or null"
            )

    if candidates.is_empty():
        return candidates.with_columns(
            pl.lit(config.signal.mode).alias("signal_mode"),
            pl.lit(False).alias("signal_triggered"),
            pl.lit(None, dtype=pl.Datetime).alias("decision_at"),
            pl.lit(None, dtype=pl.Datetime).alias("exec_bar_start"),
            pl.lit(None, dtype=pl.Datetime).alias("exec_at"),
            pl.lit(0, dtype=pl.Int64).alias("funnel_score"),
            pl.lit(False).alias("outcome_filled"),
            pl.lit("").alias("outcome_fill_reason"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_entry_price"),
            pl.lit(0, dtype=pl.Int64).alias("outcome_entry_qty"),
            pl.lit(None, dtype=pl.Float64).alias("outcome_fill_utilization"),
            pl.lit(None, dtype=pl.Float64).alias("intraday_entry_to_close_ret"),
            pl.lit(None, dtype=pl.Float64).alias("trigger_bar_vol_ratio"),
            pl.lit(None, dtype=pl.Float64).alias("trigger_cum_turnover_ratio"),
            pl.lit(None, dtype=pl.Int64).alias("trigger_sector_sealed_count"),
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
    fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )
    indexed = candidates.with_row_index("_row_idx")
    records: list[dict[str, Any]] = []

    for (target_day,), grp in indexed.partition_by(
        "target_session", as_dict=True, maintain_order=True
    ).items():
        if not isinstance(target_day, date):
            raise ValueError(f"target_session must be a non-null date (got {target_day!r})")
        syms = sorted(grp["symbol"].unique().to_list())
        daily_map, limit_map, st_map, delist_map = _load_day_candidate_metadata(
            warehouse, target_day, syms
        )
        ref_amt_map = load_ref_daily_amounts(warehouse, target_day, syms)
        all_limits = _load_day_limits_all(warehouse, target_day)
        l2_map = _load_pit_l2_map(warehouse, target_day)
        minute_map = _build_day_minute_frames(warehouse, target_day, syms, all_limits, l2_map)

        for row in grp.iter_rows(named=True):
            idx = int(row["_row_idx"])
            sym = str(row["symbol"])
            rec: dict[str, Any] = {
                "_row_idx": idx,
                "signal_mode": config.signal.mode,
                "signal_triggered": False,
                "decision_at": None,
                "exec_bar_start": None,
                "exec_at": None,
                "funnel_score": _safe_int_score(row.get("funnel_score")),
                "outcome_filled": False,
                "outcome_fill_reason": "no_signal",
                "outcome_entry_price": None,
                "outcome_entry_qty": 0,
                "outcome_fill_utilization": None,
                "intraday_entry_to_close_ret": None,
                "trigger_bar_vol_ratio": None,
                "trigger_cum_turnover_ratio": None,
                "trigger_sector_sealed_count": None,
            }

            # Pre-market known eligibility only (Audit Medium-1: NO daily is_suspended leak)
            if st_map.get(sym) is not False or delist_map.get(sym) is not False:
                rec["outcome_fill_reason"] = "ineligible_st_or_delisting"
                records.append(rec)
                continue

            d_row = daily_map.get(sym)
            l_row = limit_map.get(sym)
            if (
                d_row is None
                or l_row is None
                or d_row.get("open") is None
                or d_row.get("pre_close") is None
                or l_row.get("limit_up") is None
                or l_row.get("limit_down") is None
            ):
                rec["outcome_fill_reason"] = "missing_daily_or_limit"
                records.append(rec)
                continue

            day_open = float(d_row["open"])
            day_close = float(d_row["close"]) if d_row.get("close") is not None else None
            pre_close = float(l_row.get("pre_close") or d_row["pre_close"])
            limit_up = float(l_row["limit_up"])
            limit_down = float(l_row["limit_down"])
            valid_band, limit_pct = _validate_board_limit_band(sym, pre_close, limit_up, limit_down)
            if not valid_band:
                rec["outcome_fill_reason"] = "ineligible_limit_band"
                records.append(rec)
                continue
            if config.mainboard_only and abs(limit_pct - 0.10) > 1e-6:
                rec["outcome_fill_reason"] = "excluded_non_mainboard"
                records.append(rec)
                continue

            bars = minute_map.get(sym, [])
            if not bars:
                rec["outcome_fill_reason"] = "missing_minute_bars"
                records.append(rec)
                continue

            ref_daily_amt = _resolve_ref_daily_amount(row, ref_amt_map.get(sym))
            state = IntradaySignalState()
            decision: IntradayTriggerDecision | None = None
            bars_by_visible: dict[datetime, dict[str, Any]] = {}

            for b in bars:
                vis: datetime = b["visible_at"]
                bars_by_visible[vis] = b

            for b in bars:
                ev = IntradaySignalEvent(
                    symbol=sym,
                    ts=b["ts"],
                    visible_at=b["visible_at"],
                    open=_safe_float(b.get("open")),
                    high=_safe_float(b.get("high")),
                    low=_safe_float(b.get("low")),
                    close=_safe_float(b.get("close")),
                    volume=_safe_float(b.get("volume")),
                    bar_amount=_safe_float(b.get("amount")),
                    cum_amount=_safe_float(b.get("cum_amount")),
                    day_open=day_open,
                    pre_close=pre_close,
                    limit_up=limit_up,
                    limit_pct=limit_pct,
                    ref_daily_amount=ref_daily_amt,
                    sector_sealed_count=int(b["sector_sealed_count"]),
                    market_sealed_count=int(b["market_sealed_count"]),
                    market_seal_rate=(
                        _safe_float(b["market_seal_rate"])
                        if b.get("market_seal_rate") is not None
                        else None
                    ),
                )
                state, trig = step_intraday_signal_state(state, ev, config.signal)
                if trig is not None:
                    decision = trig
                    break

            if decision is None:
                records.append(rec)
                continue

            filled, fill_px, qty, reason, exec_ts, exec_vis = _attempt_causal_fill(
                bars_by_visible,
                decision,
                limit_up=limit_up,
                cash_per_slot=config.cash_per_slot,
                slippage=slippage,
                fee_model=fee_model,
                max_volume_participation=config.max_volume_participation,
            )
            eod_ret = (
                round(day_close / fill_px - 1.0, 6)
                if (filled and fill_px is not None and day_close is not None and math.isfinite(day_close))
                else None
            )
            if filled and fill_px is not None and qty > 0:
                committed = qty * fill_px + fee_model.fee_for(Side.BUY, qty * fill_px)
                fill_util: float | None = min(1.0, committed / config.cash_per_slot)
            else:
                fill_util = None
            rec.update({
                "signal_triggered": True,
                "decision_at": decision.decision_at,
                # Align portfolio slot ordering timestamp with exec_vis (when full-bar fillability is known).
                "exec_bar_start": exec_vis,
                "exec_at": exec_vis,
                "funnel_score": _resolve_slot_priority_score(row, decision),
                "outcome_filled": filled,
                "outcome_fill_reason": reason,
                "outcome_entry_price": fill_px,
                "outcome_entry_qty": qty,
                "outcome_fill_utilization": round(fill_util, 6) if fill_util is not None else None,
                "intraday_entry_to_close_ret": eod_ret,
                "trigger_bar_vol_ratio": decision.bar_vol_ratio,
                "trigger_cum_turnover_ratio": decision.cum_turnover_ratio,
                "trigger_sector_sealed_count": decision.sector_sealed_count,
            })
            records.append(rec)

    rec_df = pl.DataFrame(
        records,
        schema_overrides={
            "_row_idx": pl.UInt32,
            "signal_mode": pl.String,
            "signal_triggered": pl.Boolean,
            "decision_at": pl.Datetime,
            "exec_bar_start": pl.Datetime,
            "exec_at": pl.Datetime,
            "funnel_score": pl.Int64,
            "outcome_filled": pl.Boolean,
            "outcome_fill_reason": pl.String,
            "outcome_entry_price": pl.Float64,
            "outcome_entry_qty": pl.Int64,
            "outcome_fill_utilization": pl.Float64,
            "intraday_entry_to_close_ret": pl.Float64,
            "trigger_bar_vol_ratio": pl.Float64,
            "trigger_cum_turnover_ratio": pl.Float64,
            "trigger_sector_sealed_count": pl.Int64,
        },
    )
    drop_existing = [c for c in rec_df.columns if c != "_row_idx" and c in indexed.columns]
    merged = (
        indexed.drop(drop_existing)
        .join(rec_df, on="_row_idx", how="left")
        .sort("_row_idx")
    )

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

    exited = simulate_exit_from_entry(
        warehouse,
        filled_rows.select(
            "_row_idx",
            "prediction_date",
            "target_session",
            "symbol",
            "outcome_entry_price",
            "outcome_entry_qty",
        ),
        exit_policy=config.exit_policy,
        slippage_rate=config.slippage_rate,
        max_hold_sessions=config.max_hold_sessions,
        strict_completeness=config.strict_completeness,
        historical_stamp_duty=config.historical_stamp_duty,
    )
    exit_cols = [
        "_row_idx",
        "outcome_net_return",
        "outcome_exit_date",
        "outcome_exit_time",
        "outcome_exit_price",
        "outcome_exit_reason",
        "outcome_sell_blocked",
        "outcome_holding_days",
        "outcome_mae",
    ]
    drop_old_exit = [c for c in exit_cols if c != "_row_idx" and c in merged.columns]
    return (
        merged.drop(drop_old_exit)
        .join(exited.select(exit_cols), on="_row_idx", how="left")
        .sort("_row_idx")
        .drop("_row_idx")
    )


def _authoritative_split_sessions(
    warehouse: Path,
    trades: pl.DataFrame,
    split_name: str,
) -> list[date]:
    """Authoritative SSE trading_calendar sessions bounded by the evaluated dataset range."""
    sub = trades.filter(pl.col("split") == split_name) if "split" in trades.columns else trades
    if sub.is_empty():
        return []
    targets = sorted(sub["target_session"].unique().to_list())
    min_d, max_d = targets[0], targets[-1]
    cal_paths = sorted((Path(warehouse) / "trading_calendar").glob("year=*/part.parquet"))
    if not cal_paths:
        return targets
    lf = pl.scan_parquet(cal_paths)
    cols = set(lf.collect_schema().names())
    cond = (
        pl.col("is_open").fill_null(False)
        & (pl.col("dt") >= min_d)
        & (pl.col("dt") <= max_d)
    )
    if "market" in cols:
        cond = cond & (pl.col("market") == "SSE")
    elif "exchange" in cols:
        cond = cond & (pl.col("exchange") == "SSE")
    cal_days = sorted(lf.filter(cond).select("dt").unique().collect()["dt"].to_list())
    if "split" in trades.columns:
        merged_days = sorted(set(cal_days) | set(targets))
        return merged_days or targets
    return [d for d in cal_days if assign_split(d) == split_name] or targets


def summarise_intraday_splits(
    warehouse: Path,
    trades: pl.DataFrame,
    portfolio_config: EventPortfolioConfig = EventPortfolioConfig(),
    *,
    splits: tuple[str, ...] = ("VALID", "TEST", "OBS"),
) -> dict[str, dict[str, Any]]:
    """Summarise event-driven portfolio performance across VALID / TEST / OBS."""
    if "split" not in trades.columns:
        trades = trades.with_columns(
            pl.col("target_session").map_elements(assign_split, return_dtype=pl.String).alias("split")
        )
    out: dict[str, dict[str, Any]] = {}
    for sp in splits:
        sub_trades = trades.filter(pl.col("split") == sp)
        if sub_trades.is_empty():
            continue
        sessions = _authoritative_split_sessions(warehouse, sub_trades, sp)
        if not sessions:
            continue
        # Audit R3 High-2: scale ALL filled slot net returns by actual committed-capital utilization
        # (including buy fees, matching outcomes.py denominator) so idle slot cash is never over-credited.
        if "outcome_fill_utilization" in sub_trades.columns and "outcome_net_return" in sub_trades.columns:
            sim_trades = sub_trades.with_columns(
                pl.when(
                    pl.col("outcome_filled").fill_null(False)
                    & pl.col("outcome_fill_utilization").is_finite()
                    & pl.col("outcome_net_return").is_finite()
                )
                .then(pl.col("outcome_net_return") * pl.col("outcome_fill_utilization"))
                .otherwise(pl.col("outcome_net_return"))
                .alias("outcome_net_return")
            )
        else:
            sim_trades = sub_trades
        res = simulate_event_portfolio(sim_trades, sessions, portfolio_config)
        sub_filled = sub_trades.filter(
            pl.col("outcome_filled") & pl.col("intraday_entry_to_close_ret").is_not_null()
        )
        mean_eod = (
            round(float(sub_filled["intraday_entry_to_close_ret"].mean()), 6)
            if not sub_filled.is_empty()
            else None
        )
        out[sp] = {k: v for k, v in res.items() if k not in ("daily_returns", "accepted_keys", "raw_metrics")}
        out[sp]["mean_intraday_entry_to_close_ret"] = mean_eod
    return out
