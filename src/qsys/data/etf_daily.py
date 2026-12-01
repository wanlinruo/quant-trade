"""Isolated broad-based ETF daily dataset access (never mixed into stock bars_daily/instruments)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import polars as pl

MANAGED_ETFS: dict[str, str] = {
    "510300.SH": "沪深300ETF",
    "510500.SH": "中证500ETF",
    "512100.SH": "中证1000ETF",
    "159915.SZ": "创业板ETF",
    "588000.SH": "科创50ETF",
    "510050.SH": "上证50ETF",
    "518880.SH": "黄金ETF",
    "511010.SH": "国债ETF",
}

CORE_BROAD_ETFS: tuple[str, ...] = (
    "510500.SH",
    "510300.SH",
    "512100.SH",
    "159915.SZ",
    "588000.SH",
    "510050.SH",
)

# 20% 涨跌幅 ETF（创业板/科创板宽基）；其余场内标准宽基/黄金/国债 ETF 为 10%。
ETF_LIMIT_20_SYMBOLS: frozenset[str] = frozenset({"159915.SZ", "588000.SH"})


def etf_price_limits(symbol: str, pre_close: float) -> tuple[float, float]:
    """根据交易所规则与前收价计算场内 ETF 当日涨跌停价（最小变动 0.001 元）。"""
    pct = 0.20 if symbol in ETF_LIMIT_20_SYMBOLS else 0.10
    return round(pre_close * (1.0 + pct), 3), round(pre_close * (1.0 - pct), 3)


@dataclass(frozen=True, slots=True)
class EtfBaselineStats:
    """Strictly causal (<= T-1) raw-price baseline stats needed by Route A at 14:50 on day T."""

    symbol: str
    prev_dt: date
    prev_close: float
    prev_ret: float
    avg_amount_20d: float


class EtfDailyStore:
    """Read-only loader for isolated managed warehouse `etf_daily` or standalone parquet."""

    def __init__(self, source_path: Path) -> None:
        self._path = Path(source_path)
        self._frame: pl.DataFrame | None = None

    def load(self) -> pl.DataFrame:
        if self._frame is None:
            self._frame = self._read_source().sort(["symbol", "dt"])
        return self._frame

    def _read_source(self) -> pl.DataFrame:
        if self._path.is_file():
            return pl.read_parquet(self._path)
        # Support either warehouse root (<root>/etf_daily/year=*/part.parquet)
        # or dataset dir (<root>/year=*/part.parquet).
        etf_dir = self._path / "etf_daily" if (self._path / "etf_daily").is_dir() else self._path
        files = sorted(etf_dir.glob("year=*/part.parquet")) if etf_dir.is_dir() else []
        if not files:
            raise FileNotFoundError(f"ETF daily parquet not found: {self._path}")
        return pl.concat([pl.read_parquet(f) for f in files], how="diagonal")

    def baseline_before(
        self,
        symbol: str,
        day: date,
        *,
        expected_prev_session: date | None = None,
    ) -> EtfBaselineStats | None:
        """Return strictly prior (< day) raw close, prev_ret and 20-day mean amount for symbol.

        Uses unadjusted `close` (never `adj_close`) so intraday raw quote comparison
        `q.price / prev_close - 1` stays in the same price basis (#771).
        When `expected_prev_session` is supplied, fails closed (returns None) if
        the latest available `prev_dt` does not match `expected_prev_session`.
        """
        df = (
            self.load()
            .filter((pl.col("symbol") == symbol) & (pl.col("dt") < day))
            .sort("dt")
        )
        if df.height < 21:
            return None
        tail = df.tail(21)
        prev_dt = tail["dt"][-1]
        if expected_prev_session is not None and prev_dt != expected_prev_session:
            return None

        raw_closes = tail["close"].to_list()
        amounts = tail["amount"].to_list()
        prev_close = float(raw_closes[-1])
        if prev_close <= 0:
            return None

        # Prefer direct exchange `pre_close` for T-1 return (handles ex-dividend cleanly);
        # fall back to raw close[T-2] when pre_close is absent.
        prev_pre_close: float | None = None
        if "pre_close" in tail.columns:
            val = tail["pre_close"][-1]
            if val is not None and float(val) > 0:
                prev_pre_close = float(val)
        if prev_pre_close is None:
            cand = float(raw_closes[-2])
            if cand <= 0:
                return None
            prev_pre_close = cand

        prev_ret = prev_close / prev_pre_close - 1.0
        avg_amt_20d = sum(float(a) for a in amounts[-20:]) / 20.0
        if avg_amt_20d <= 0:
            return None
        return EtfBaselineStats(
            symbol=symbol,
            prev_dt=prev_dt,
            prev_close=prev_close,
            prev_ret=prev_ret,
            avg_amount_20d=avg_amt_20d,
        )
