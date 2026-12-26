"""Tests for KPL hot candidate expansion in auction_ticks daily-archive (Phase 1 Module B)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from qsys.data import daily_archive_cli, schema
from qsys.data.pipeline.candidates import kpl_hot_stock_days
from qsys.data.pipeline.kpl_concepts import write_kpl_concept_day
from qsys.data.storage import Warehouse


def _seed_warehouse(wh: Warehouse, day: date, daily_rows: list[dict], st_rows: list[dict]) -> None:
    d_df = pl.DataFrame(
        {
            "dt": [day] * len(daily_rows),
            "symbol": [r["symbol"] for r in daily_rows],
            "name": [None] * len(daily_rows),
            "open": [10.0] * len(daily_rows),
            "high": [10.5] * len(daily_rows),
            "low": [9.8] * len(daily_rows),
            "close": [10.2] * len(daily_rows),
            "pre_close": [10.0] * len(daily_rows),
            "change": [0.2] * len(daily_rows),
            "pct_change": [2.0] * len(daily_rows),
            "volume": [float(r["volume"]) for r in daily_rows],
            "amount": [float(r["amount"]) for r in daily_rows],
            "factor": [1.0] * len(daily_rows),
            "turnover_ratio": [1.0] * len(daily_rows),
            "free_turnover_ratio": [1.0] * len(daily_rows),
            "volume_ratio": [1.0] * len(daily_rows),
            "pe": [10.0] * len(daily_rows),
            "pe_ttm": [10.0] * len(daily_rows),
            "pb": [1.0] * len(daily_rows),
            "ps": [1.0] * len(daily_rows),
            "ps_ttm": [1.0] * len(daily_rows),
            "dividend_yield": [0.0] * len(daily_rows),
            "dividend_yield_ttm": [0.0] * len(daily_rows),
            "total_shares": [1e8] * len(daily_rows),
            "circulating_shares": [1e8] * len(daily_rows),
            "free_shares": [1e8] * len(daily_rows),
            "market_cap": [1e9] * len(daily_rows),
            "circulating_market_cap": [1e9] * len(daily_rows),
        }
    )
    wh.write("tushare_daily", d_df.to_arrow().cast(schema.TUSHARE_DAILY), year=day.year)

    st_df = pl.DataFrame(
        {
            "symbol": [r["symbol"] for r in st_rows],
            "dt": [day] * len(st_rows),
            "is_st": [bool(r["is_st"]) for r in st_rows],
            "name": [None] * len(st_rows),
            "st_type": [None] * len(st_rows),
            "st_type_name": [None] * len(st_rows),
        }
    )
    wh.write("stock_st_daily", st_df.to_arrow().cast(schema.STOCK_ST_DAILY), year=day.year)


def test_kpl_hot_stock_days_aligns_prev_cal_filters_and_ranks(tmp_path: Path):
    wh = Warehouse(tmp_path / "warehouse")
    kpl_root = tmp_path / "kpl"
    d_prev = date(2026, 12, 24)
    d_curr = date(2026, 12, 25)
    sessions = [d_prev, d_curr]

    _seed_warehouse(
        wh,
        d_prev,
        daily_rows=[
            {"symbol": "000823.SZ", "volume": 1000, "amount": 500_000_000},  # valid, hot=900
            {"symbol": "002396.SZ", "volume": 1000, "amount": 300_000_000},  # valid, hot=700
            {"symbol": "603083.SH", "volume": 1000, "amount": 400_000_000},  # valid, hot=700 (higher amt)
            {"symbol": "000001.SZ", "volume": 1000, "amount": 500_000_000},  # excluded (already in base)
            {"symbol": "000002.SZ", "volume": 1000, "amount": 500_000_000},  # ST -> filtered
            {"symbol": "830001.BJ", "volume": 1000, "amount": 500_000_000},  # BSE -> filtered
            {"symbol": "000003.SZ", "volume": 1000, "amount": 50_000_000},   # amount < 1e8 -> filtered
            {"symbol": "000004.SZ", "volume": 1000, "amount": 500_000_000},  # missing ST row -> fail-closed
        ],
        st_rows=[
            {"symbol": "000823.SZ", "is_st": False},
            {"symbol": "002396.SZ", "is_st": False},
            {"symbol": "603083.SH", "is_st": False},
            {"symbol": "000001.SZ", "is_st": False},
            {"symbol": "000002.SZ", "is_st": True},
            {"symbol": "830001.BJ", "is_st": False},
            {"symbol": "000003.SZ", "is_st": False},
        ],
    )

    kpl_df = pl.DataFrame(
        {
            "dt": [d_prev] * 8,
            "theme_code": ["000001.KP"] * 8,
            "theme_name": ["AI算力"] * 8,
            "symbol": [
                "000823.SZ",
                "002396.SZ",
                "603083.SH",
                "000001.SZ",
                "000002.SZ",
                "830001.BJ",
                "000003.SZ",
                "000004.SZ",
            ],
            "hot_num": [900, 700, 700, 1200, 1100, 1000, 950, 999],
        }
    )
    write_kpl_concept_day(kpl_root, d_prev, kpl_df)

    exclude = pl.DataFrame({"symbol": ["000001.SZ"], "dt": [d_curr]})
    extra, missing = kpl_hot_stock_days(
        wh,
        kpl_root,
        d_curr,
        d_curr,
        sessions=sessions,
        exclude=exclude,
        max_extra=2,
    )

    assert missing == []
    # Top 2 by (hot_num DESC, amount DESC): 000823.SZ (900) and 603083.SH (700, 4e8 > 3e8)
    assert extra.height == 2
    assert set(extra["symbol"].to_list()) == {"000823.SZ", "603083.SH"}
    assert extra["dt"].to_list() == [d_curr, d_curr]


def test_kpl_hot_stock_days_gracefully_reports_missing_kpl(tmp_path: Path):
    wh = Warehouse(tmp_path / "warehouse")
    d_prev = date(2026, 12, 24)
    d_curr = date(2026, 12, 25)
    extra, missing = kpl_hot_stock_days(
        wh,
        tmp_path / "empty_kpl",
        d_curr,
        d_curr,
        sessions=[d_prev, d_curr],
        max_extra=50,
    )
    assert extra.height == 0
    assert missing == [d_prev]


def test_daily_archive_parser_defaults_keep_kpl_disabled_for_n_minus_1_compat():
    args = daily_archive_cli._parser().parse_args([])
    assert args.include_kpl_hot_candidates is False
    assert args.max_extra_auction_symbols == 200
    assert args.kpl_concept_root is None


def test_expand_auction_with_kpl_degrades_gracefully_on_corrupt_parquet(tmp_path: Path):
    wh = Warehouse(tmp_path / "warehouse")
    kpl_root = tmp_path / "kpl"
    bad_file = kpl_root / "year=2026" / "part.parquet"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_bytes(b"not-a-valid-parquet-file")

    d_prev = date(2026, 12, 24)
    d_curr = date(2026, 12, 25)
    base = pl.DataFrame({"symbol": ["000001.SZ"], "dt": [d_curr]})

    result, warnings = daily_archive_cli._expand_auction_with_kpl(
        wh,
        base,
        kpl_concept_root=str(kpl_root),
        start=d_curr,
        complete_through=d_curr,
        sessions=[d_prev, d_curr],
        max_extra=50,
    )
    assert result.equals(base)
    assert len(warnings) == 1
    assert "安全回退" in warnings[0]
