"""TDD tests for managed ETF daily & minute data layer (#771)."""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path

import polars as pl
import pytest

from qsys.data import schema
from qsys.data.cutover import CutoverConfig, CutoverMarketData, FacadeMode
from qsys.data.etf_daily import MANAGED_ETFS, EtfDailyStore
from qsys.data.pipeline.etf import (
    ingest_etf_daily,
    ingest_etf_minute_frame,
    reconcile_etf_minute_against_daily,
    strip_leading_zero_volume,
)
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse


class _FakeTushareProvider:
    def __init__(self, daily_rows: dict[str, list[dict]], adj_rows: dict[str, list[dict]]) -> None:
        self._daily = daily_rows
        self._adj = adj_rows
        self.calls: list[tuple[str, str, date, date]] = []

    def fund_daily(self, ts_code: str, start: date, end: date) -> pl.DataFrame:
        self.calls.append(("fund_daily", ts_code, start, end))
        rows = [
            r for r in self._daily.get(ts_code, [])
            if start <= date.fromisoformat(f"{r['trade_date'][:4]}-{r['trade_date'][4:6]}-{r['trade_date'][6:]}") <= end
        ]
        if not rows:
            return pl.DataFrame(schema={
                "ts_code": pl.Utf8, "trade_date": pl.Utf8, "open": pl.Float64,
                "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
                "pre_close": pl.Float64, "vol": pl.Float64, "amount": pl.Float64,
            })
        return pl.DataFrame(rows)

    def fund_adj(self, ts_code: str, start: date, end: date) -> pl.DataFrame:
        self.calls.append(("fund_adj", ts_code, start, end))
        rows = [
            r for r in self._adj.get(ts_code, [])
            if start <= date.fromisoformat(f"{r['trade_date'][:4]}-{r['trade_date'][4:6]}-{r['trade_date'][6:]}") <= end
        ]
        if not rows:
            return pl.DataFrame(schema={"ts_code": pl.Utf8, "trade_date": pl.Utf8, "adj_factor": pl.Float64})
        return pl.DataFrame(rows)


def test_managed_etf_universe_has_all_8_approved_symbols():
    assert set(MANAGED_ETFS) == {
        "510300.SH", "510500.SH", "512100.SH", "159915.SZ",
        "588000.SH", "510050.SH", "518880.SH", "511010.SH",
    }
    assert "etf_daily" in schema.PARTITIONED
    assert "etf_minute_bars" in schema.PARTITIONED


def test_ingest_etf_daily_converts_units_and_upserts_idempotently(tmp_path: Path):
    wh = Warehouse(tmp_path)
    provider = _FakeTushareProvider(
        daily_rows={
            "510500.SH": [
                {
                    "ts_code": "510500.SH", "trade_date": "20261126",
                    "open": 5.98, "high": 6.02, "low": 5.83, "close": 5.888,
                    "pre_close": 5.90, "vol": 10000.0, "amount": 58880.0,
                },
                {
                    "ts_code": "510500.SH", "trade_date": "20261127",
                    "open": 5.91, "high": 6.428, "low": 5.907, "close": 6.404,
                    "pre_close": 5.888, "vol": 20000.0, "amount": 128080.0,
                },
            ],
        },
        adj_rows={
            "510500.SH": [
                {"ts_code": "510500.SH", "trade_date": "20261126", "adj_factor": 0.3401},
                {"ts_code": "510500.SH", "trade_date": "20261127", "adj_factor": 0.3401},
            ],
        },
    )

    # First ingest day 1
    written1 = ingest_etf_daily(
        provider, wh, date(2026, 11, 26), date(2026, 11, 26),
        symbols={"510500.SH": "中证500ETF"},
    )
    assert written1 == 1

    # Second ingest day 2 should preserve day 1 in the same year partition
    written2 = ingest_etf_daily(
        provider, wh, date(2026, 11, 27), date(2026, 11, 27),
        symbols={"510500.SH": "中证500ETF"},
    )
    assert written2 == 1

    q = WarehouseQuery(wh)
    df = q.etf_daily(["510500.SH"], date(2026, 11, 26), date(2026, 11, 27))
    assert df.height == 2
    row = df.filter(pl.col("dt") == date(2026, 11, 27)).row(0, named=True)
    assert row["close"] == pytest.approx(6.404)
    assert row["volume"] == pytest.approx(2_000_000.0)  # 20000 lots * 100 shares
    assert row["amount"] == pytest.approx(128_080_000.0)  # 128080 thousand yuan * 1000
    assert row["adj_factor"] == pytest.approx(0.3401)


def test_strip_leading_zero_volume_matches_padding_rule():
    df = pl.DataFrame({
        "symbol": ["510500.SH"] * 4 + ["510300.SH"] * 2,
        "dt": [
            datetime(2026, 11, 27, 9, 30),
            datetime(2026, 11, 27, 9, 31),
            datetime(2026, 11, 27, 9, 32),
            datetime(2026, 11, 27, 9, 33),
            datetime(2026, 11, 27, 9, 30),
            datetime(2026, 11, 27, 9, 31),
        ],
        "open": [5.888, 5.91, 5.92, 5.93, 4.0, 4.0],
        "high": [5.888, 5.92, 5.92, 5.94, 4.0, 4.0],
        "low": [5.888, 5.90, 5.92, 5.92, 4.0, 4.0],
        "close": [5.888, 5.915, 5.92, 5.935, 4.0, 4.0],
        # 510500 has 09:30 padded (0), 09:31 traded (100), 09:32 mid-day quiet (0 -> must keep!), 09:33 traded (50)
        # 510300 has all zero -> entire day must be dropped
        "volume": [0, 100, 0, 50, 0, 0],
        "amount": [0.0, 59150.0, 0.0, 29675.0, 0.0, 0.0],
    })
    cleaned = strip_leading_zero_volume(df)
    assert cleaned["symbol"].to_list() == ["510500.SH"] * 3
    assert cleaned["dt"].to_list() == [
        datetime(2026, 11, 27, 9, 31),
        datetime(2026, 11, 27, 9, 32),
        datetime(2026, 11, 27, 9, 33),
    ]


def test_reconcile_etf_minute_against_daily_detects_mismatch():
    day = date(2026, 11, 27)
    minute_df = pl.DataFrame({
        "symbol": ["510500.SH", "510500.SH"],
        "dt": [datetime(2026, 11, 27, 9, 31), datetime(2026, 11, 27, 14, 50)],
        "open": [5.91, 6.38], "high": [5.92, 6.41], "low": [5.90, 6.37], "close": [5.915, 6.40],
        "volume": [12000, 8000],  # 20,000 lots
        "amount": [7098000.0, 5120000.0],
    })
    daily_ok = pl.DataFrame({
        "symbol": ["510500.SH"], "dt": [day], "volume": [2_000_000.0],  # 20,000 lots * 100 shares
    })
    assert reconcile_etf_minute_against_daily(minute_df, daily_ok) == []

    daily_bad = pl.DataFrame({
        "symbol": ["510500.SH"], "dt": [day], "volume": [2_500_000.0],  # 25,000 lots
    })
    errs = reconcile_etf_minute_against_daily(minute_df, daily_bad)
    assert len(errs) == 1
    assert "510500.SH" in errs[0]


def test_etf_minute_bars_visible_in_query_and_cutover_intraday_bars(tmp_path: Path):
    wh = Warehouse(tmp_path)
    day = date(2026, 11, 27)
    raw = pl.DataFrame({
        "symbol": ["510500.SH", "510500.SH"],
        "dt": [datetime(2026, 11, 27, 9, 30), datetime(2026, 11, 27, 14, 50)],
        "open": [5.888, 6.38], "high": [5.888, 6.41], "low": [5.888, 6.37], "close": [5.888, 6.404],
        "volume": [0, 5000],
        "amount": [0.0, 3202000.0],
    })
    written = ingest_etf_minute_frame(raw, wh)
    assert written == 1  # 09:30 padding stripped

    q = WarehouseQuery(wh)
    legacy_bars = q.intraday_bars(["510500.SH"], day)
    assert legacy_bars.height == 1
    assert legacy_bars["close"][0] == pytest.approx(6.404)
    assert legacy_bars["source"][0] == "qmt_etf"

    cutover = CutoverMarketData(q, CutoverConfig(mode=FacadeMode.CANONICAL))
    canon_bars = cutover.intraday_bars(["510500.SH"], day)
    assert canon_bars.height == 1
    assert canon_bars["close"][0] == pytest.approx(6.404)


def test_etf_daily_store_uses_raw_close_and_enforces_freshness(tmp_path: Path):
    # Create 22 sessions where adj_factor jumps mid-window (like a dividend)
    # Raw close stays ~4.00, while adj_close would be distorted by adj_factor
    rows = []
    for i in range(22):
        d = date(2026, 11, 1 + i)
        adj = 1.20 if i < 15 else 1.26
        close = 4.00 if i < 21 else 4.04  # +1% on day 21
        pre_close = 4.00
        rows.append({
            "symbol": "510300.SH", "name": "沪深300ETF", "dt": d,
            "open": close, "high": close, "low": close, "close": close,
            "pre_close": pre_close, "volume": 1_000_000.0, "amount": 4_000_000.0,
            "adj_factor": adj, "adj_close": close * adj,
        })
    parquet = tmp_path / "etf_daily.parquet"
    pl.DataFrame(rows).write_parquet(parquet)
    store = EtfDailyStore(parquet)

    # Freshness OK when expected_prev_session matches prev_dt (2026-11-22)
    stats = store.baseline_before("510300.SH", date(2026, 11, 23), expected_prev_session=date(2026, 11, 22))
    assert stats is not None
    assert stats.prev_dt == date(2026, 11, 22)
    # Must use RAW close (4.04), NOT adj_close (4.04 * 1.26 = 5.0904)!
    assert stats.prev_close == pytest.approx(4.04)
    assert stats.prev_ret == pytest.approx(0.01, abs=1e-6)

    # Stale baseline: expected_prev_session is 2026-11-25, but parquet only goes up to 2026-11-22 -> fail closed (None)
    stale = store.baseline_before("510300.SH", date(2026, 11, 26), expected_prev_session=date(2026, 11, 25))
    assert stale is None
