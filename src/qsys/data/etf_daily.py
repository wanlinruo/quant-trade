"""Isolated broad-based ETF daily dataset access (never mixed into stock bars_daily/instruments)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import polars as pl

CORE_BROAD_ETFS: tuple[str, ...] = (
    "510500.SH",
    "510300.SH",
    "512100.SH",
    "159915.SZ",
    "588000.SH",
    "510050.SH",
)


@dataclass(frozen=True, slots=True)
class EtfBaselineStats:
    """Strictly causal (<= T-1) baseline stats needed by Route A at 14:50 on day T."""

    symbol: str
    prev_dt: date
    prev_close: float
    prev_ret: float
    avg_amount_20d: float


class EtfDailyStore:
    """Read-only loader for isolated etf_daily.parquet."""

    def __init__(self, parquet_path: Path) -> None:
        self._path = Path(parquet_path)
        self._frame: pl.DataFrame | None = None

    def load(self) -> pl.DataFrame:
        if self._frame is None:
            if not self._path.exists():
                raise FileNotFoundError(f"ETF daily parquet not found: {self._path}")
            self._frame = pl.read_parquet(self._path).sort(["symbol", "dt"])
        return self._frame

    def baseline_before(self, symbol: str, day: date) -> EtfBaselineStats | None:
        """Return strictly prior (< day) close, prev_ret and 20-day mean amount for symbol."""
        df = (
            self.load()
            .filter((pl.col("symbol") == symbol) & (pl.col("dt") < day))
            .sort("dt")
        )
        if df.height < 21:
            return None
        tail = df.tail(21)
        closes = tail["adj_close"].to_list() if "adj_close" in tail.columns else tail["close"].to_list()
        amounts = tail["amount"].to_list()
        prev_close = float(closes[-1])
        pre_prev_close = float(closes[-2])
        if pre_prev_close <= 0:
            return None
        prev_ret = prev_close / pre_prev_close - 1.0
        avg_amt_20d = sum(float(a) for a in amounts[-20:]) / 20.0
        if avg_amt_20d <= 0:
            return None
        return EtfBaselineStats(
            symbol=symbol,
            prev_dt=tail["dt"][-1],
            prev_close=prev_close,
            prev_ret=prev_ret,
            avg_amount_20d=avg_amt_20d,
        )
