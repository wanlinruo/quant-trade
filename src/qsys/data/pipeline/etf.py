"""Managed ETF daily (Tushare fund_daily+fund_adj) and 1m minute (QMT) ingestion (#771)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from pathlib import Path

import polars as pl
import pyarrow as pa
import structlog

from qsys.data import schema
from qsys.data.etf_daily import MANAGED_ETFS
from qsys.data.storage import Warehouse

log = structlog.get_logger(__name__)


def _fetch_chunked(
    fetch_fn, ts_code: str, start: date, end: date,
) -> pl.DataFrame:
    """Fetch Tushare per-symbol history in <= 2-year chunks to stay under per-call row cap."""
    frames: list[pl.DataFrame] = []
    y0 = start.year
    while y0 <= end.year:
        y1 = min(y0 + 1, end.year)
        lo = max(start, date(y0, 1, 1))
        hi = min(end, date(y1, 12, 31))
        df = fetch_fn(ts_code, lo, hi)
        if df.height > 0:
            frames.append(df)
        y0 = y1 + 1
    if not frames:
        return pl.DataFrame()
    return pl.concat(frames, how="diagonal").unique(subset=["ts_code", "trade_date"])


def ingest_etf_daily(
    provider,
    warehouse: Warehouse,
    start: date,
    end: date,
    *,
    symbols: Mapping[str, str] = MANAGED_ETFS,
) -> int:
    """Fetch managed ETF daily bars + adj_factor from Tushare and upsert into `etf_daily`."""
    incoming_parts: list[pl.DataFrame] = []
    for sym, name in symbols.items():
        daily = _fetch_chunked(provider.fund_daily, sym, start, end)
        if daily.height == 0:
            continue
        adj = _fetch_chunked(provider.fund_adj, sym, start, end)
        norm = daily.with_columns(
            pl.col("trade_date").str.strptime(pl.Date, "%Y%m%d").alias("dt"),
            pl.col("open").cast(pl.Float64),
            pl.col("high").cast(pl.Float64),
            pl.col("low").cast(pl.Float64),
            pl.col("close").cast(pl.Float64),
            pl.col("pre_close").cast(pl.Float64),
            # Tushare fund_daily vol is in lots (100 shares); amount is in thousand yuan.
            (pl.col("vol").cast(pl.Float64) * 100.0).alias("volume"),
            (pl.col("amount").cast(pl.Float64) * 1000.0).alias("amount"),
        ).select(
            pl.col("ts_code").alias("symbol"),
            pl.lit(name).alias("name"),
            "dt",
            "open",
            "high",
            "low",
            "close",
            "pre_close",
            "volume",
            "amount",
        )
        if adj.height > 0:
            adj_norm = adj.with_columns(
                pl.col("trade_date").str.strptime(pl.Date, "%Y%m%d").alias("dt"),
                pl.col("adj_factor").cast(pl.Float64),
            ).select(pl.col("ts_code").alias("symbol"), "dt", "adj_factor")
            norm = norm.join(adj_norm, on=["symbol", "dt"], how="left")
        else:
            norm = norm.with_columns(pl.lit(None, dtype=pl.Float64).alias("adj_factor"))
        incoming_parts.append(norm)

    if not incoming_parts:
        log.info("etf_daily.empty", start=str(start), end=str(end))
        return 0

    incoming = pl.concat(incoming_parts, how="vertical").sort(["symbol", "dt"])
    written = 0
    for (year,), chunk in incoming.group_by(pl.col("dt").dt.year()):
        path = warehouse.path_for("etf_daily", int(year))
        if path.exists():
            existing = pl.read_parquet(path)
            merged = (
                pl.concat([existing, chunk], how="vertical")
                .unique(subset=["symbol", "dt"], keep="last")
                .sort(["symbol", "dt"])
            )
        else:
            merged = chunk.sort(["symbol", "dt"])
        table = merged.select(schema.ETF_DAILY.names).to_arrow().cast(schema.ETF_DAILY)
        warehouse.write("etf_daily", table, year=int(year))
        written += chunk.height
    log.info("etf_daily.ingested", rows=written, start=str(start), end=str(end))
    return written


def strip_leading_zero_volume(frame: pl.DataFrame) -> pl.DataFrame:
    """Drop QMT range-query leading zero-volume padding rows per (symbol, day).

    Rule from docs/reference/qmt-range-query-padding.md:
    - Remove all rows strictly before the first bar with `volume > 0` for each (symbol, day).
    - Drop the entire (symbol, day) if no bar has `volume > 0`.
    - Keep genuine mid-day zero-volume bars occurring after the first trade.
    """
    if frame.height == 0:
        return frame
    with_day = frame.sort(["symbol", "dt"]).with_columns(
        pl.col("dt").dt.date().alias("_day"),
    )
    first_trade = (
        with_day.filter(pl.col("volume") > 0)
        .group_by(["symbol", "_day"])
        .agg(pl.col("dt").min().alias("_first_dt"))
    )
    return (
        with_day.join(first_trade, on=["symbol", "_day"], how="inner")
        .filter(pl.col("dt") >= pl.col("_first_dt"))
        .drop(["_day", "_first_dt"])
        .sort(["symbol", "dt"])
    )


def reconcile_etf_minute_against_daily(
    minute_df: pl.DataFrame,
    daily_df: pl.DataFrame,
    *,
    tol_lots: float = 1.0,
) -> list[str]:
    """Compare summed minute volume (lots) against daily volume (shares / 100)."""
    if minute_df.height == 0 or daily_df.height == 0:
        return []
    m_agg = (
        minute_df.with_columns(pl.col("dt").dt.date().alias("dt"))
        .group_by(["symbol", "dt"])
        .agg(pl.col("volume").sum().cast(pl.Float64).alias("min_lots"))
    )
    d_agg = daily_df.select(
        "symbol", "dt", (pl.col("volume").cast(pl.Float64) / 100.0).alias("day_lots"),
    )
    joined = m_agg.join(d_agg, on=["symbol", "dt"], how="inner")
    errors: list[str] = []
    for row in joined.iter_rows(named=True):
        diff = abs(float(row["min_lots"]) - float(row["day_lots"]))
        if diff > tol_lots:
            errors.append(
                f"{row['symbol']} {row['dt']}: minute_lots={row['min_lots']:.1f} "
                f"vs daily_lots={row['day_lots']:.1f} (diff={diff:.1f} > {tol_lots})"
            )
    return errors


def ingest_etf_minute_frame(
    raw: pl.DataFrame,
    warehouse: Warehouse,
) -> int:
    """Clean QMT padding and atomically upsert day partitions in `etf_minute_bars`."""
    if raw.height == 0:
        return 0
    cleaned = strip_leading_zero_volume(raw)
    if cleaned.height == 0:
        return 0
    cleaned = cleaned.with_columns(
        pl.col("symbol").cast(pl.Utf8),
        pl.col("dt").cast(pl.Datetime("us")),
        pl.col("open").cast(pl.Float64),
        pl.col("high").cast(pl.Float64),
        pl.col("low").cast(pl.Float64),
        pl.col("close").cast(pl.Float64),
        pl.col("volume").cast(pl.Int64),
        pl.col("amount").cast(pl.Float64),
    ).select(schema.ETF_MINUTE_BARS.names)

    written = 0
    for (day,), chunk in cleaned.group_by(pl.col("dt").dt.date()):
        path = warehouse.day_path("etf_minute_bars", day)
        if path.exists():
            existing = pl.read_parquet(path)
            merged = (
                pl.concat([existing, chunk], how="vertical")
                .unique(subset=["symbol", "dt"], keep="last")
                .sort(["symbol", "dt"])
            )
        else:
            merged = chunk.sort(["symbol", "dt"])
        table: pa.Table = merged.select(schema.ETF_MINUTE_BARS.names).to_arrow().cast(schema.ETF_MINUTE_BARS)
        warehouse.write_day("etf_minute_bars", table, day=day)
        written += chunk.height
    log.info("etf_minute_bars.ingested", rows=written)
    return written


def ingest_etf_minute_parquet(
    parquet_path: Path,
    warehouse: Warehouse,
    *,
    reconcile_daily: bool = True,
) -> tuple[int, list[str]]:
    """Ingest a QMT minute parquet exported by win_download_minutes.py into `etf_minute_bars`."""
    raw = pl.read_parquet(parquet_path)
    cleaned = strip_leading_zero_volume(raw)
    mismatches: list[str] = []
    if reconcile_daily and cleaned.height > 0:
        from qsys.data.query import WarehouseQuery

        days = cleaned["dt"].dt.date()
        syms = cleaned["symbol"].unique().to_list()
        daily = WarehouseQuery(warehouse).etf_daily(syms, days.min(), days.max())
        mismatches = reconcile_etf_minute_against_daily(cleaned, daily)
    written = ingest_etf_minute_frame(cleaned, warehouse)
    return written, mismatches
