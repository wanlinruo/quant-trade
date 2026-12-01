"""Fetch isolated 2020-2026 broad-based ETF daily OHLCV + adj factors for Route A/B study.

Read-only against Tushare API; writes ONLY to an explicit isolated research directory
(never touches production /data/qsys/warehouse).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import tomllib
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import polars as pl

DEFAULT_ETFS: dict[str, str] = {
    "510300.SH": "沪深300ETF",
    "510500.SH": "中证500ETF",
    "512100.SH": "中证1000ETF",
    "159915.SZ": "创业板ETF",
    "588000.SH": "科创50ETF",
    "510050.SH": "上证50ETF",
    "518880.SH": "黄金ETF",
    "511010.SH": "国债ETF",
}

TUSHARE_URL = "http://api.tushare.pro"


def _tushare_post(token: str, api_name: str, params: dict[str, Any]) -> pl.DataFrame:
    payload = json.dumps(
        {"api_name": api_name, "token": token, "params": params, "fields": ""},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        TUSHARE_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if body.get("code") != 0:
        raise RuntimeError(f"Tushare {api_name} failed: code={body.get('code')} msg={body.get('msg')}")
    data = body.get("data") or {}
    fields = data.get("fields") or []
    items = data.get("items") or []
    if not items:
        return pl.DataFrame(schema={f: pl.String for f in fields})
    return pl.DataFrame(items, schema=fields, orient="row")


def _fetch_chunked(
    token: str, api_name: str, ts_code: str, start_year: int, end_year: int
) -> pl.DataFrame:
    frames: list[pl.DataFrame] = []
    # Fetch in 2-year windows to stay well under Tushare 1000/2000-row per-call cap
    for y0 in range(start_year, end_year + 1, 2):
        y1 = min(y0 + 1, end_year)
        df = _tushare_post(
            token,
            api_name,
            {"ts_code": ts_code, "start_date": f"{y0}0101", "end_date": f"{y1}1231"},
        )
        if df.height > 0:
            frames.append(df)
        time.sleep(0.12)
    if not frames:
        return pl.DataFrame()
    return pl.concat(frames, how="diagonal").unique(subset=["ts_code", "trade_date"])


def fetch_etf_dataset(
    token: str,
    symbols: dict[str, str],
    *,
    start_year: int = 2020,
    end_year: int = 2026,
    end_date: str = "20261130",
    out_dir: Path,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    all_rows: list[pl.DataFrame] = []
    summary: dict[str, Any] = {}

    for sym, name in symbols.items():
        daily = _fetch_chunked(token, "fund_daily", sym, start_year, end_year)
        adj = _fetch_chunked(token, "fund_adj", sym, start_year, end_year)
        if daily.height == 0:
            raise RuntimeError(f"No fund_daily rows returned for {sym}")

        daily = (
            daily.filter(pl.col("trade_date") <= end_date)
            .with_columns(
                pl.col("trade_date").str.strptime(pl.Date, "%Y%m%d").alias("dt"),
                pl.col("open").cast(pl.Float64),
                pl.col("high").cast(pl.Float64),
                pl.col("low").cast(pl.Float64),
                pl.col("close").cast(pl.Float64),
                pl.col("pre_close").cast(pl.Float64),
                # Tushare fund_daily vol is in lots (100 shares), amount is in thousand yuan
                (pl.col("vol").cast(pl.Float64) * 100.0).alias("volume_shares"),
                (pl.col("amount").cast(pl.Float64) * 1000.0).alias("amount"),
            )
            .select(
                pl.col("ts_code").alias("symbol"),
                pl.lit(name).alias("name"),
                "dt",
                "open",
                "high",
                "low",
                "close",
                "pre_close",
                "volume_shares",
                "amount",
            )
            .sort("dt")
        )

        if adj.height > 0:
            adj_df = (
                adj.filter(pl.col("trade_date") <= end_date)
                .with_columns(
                    pl.col("trade_date").str.strptime(pl.Date, "%Y%m%d").alias("dt"),
                    pl.col("adj_factor").cast(pl.Float64),
                )
                .select(pl.col("ts_code").alias("symbol"), "dt", "adj_factor")
                .sort("dt")
            )
            merged = daily.join(adj_df, on=["symbol", "dt"], how="left")
        else:
            merged = daily.with_columns(pl.lit(1.0).alias("adj_factor"))

        merged = merged.with_columns(
            pl.col("adj_factor").forward_fill().backward_fill().fill_null(1.0)
        )
        latest_adj = float(merged["adj_factor"][-1])
        merged = merged.with_columns(
            (pl.col("open") * pl.col("adj_factor") / latest_adj).alias("adj_open"),
            (pl.col("high") * pl.col("adj_factor") / latest_adj).alias("adj_high"),
            (pl.col("low") * pl.col("adj_factor") / latest_adj).alias("adj_low"),
            (pl.col("close") * pl.col("adj_factor") / latest_adj).alias("adj_close"),
        )
        all_rows.append(merged)
        summary[sym] = {
            "name": name,
            "rows": merged.height,
            "start": str(merged["dt"][0]),
            "end": str(merged["dt"][-1]),
            "latest_close": round(float(merged["close"][-1]), 4),
            "latest_adj_factor": round(latest_adj, 6),
        }

    combined = pl.concat(all_rows, how="vertical").sort(["symbol", "dt"])
    parquet_path = out_dir / "etf_daily.parquet"
    combined.write_parquet(parquet_path)
    sha256 = hashlib.sha256(parquet_path.read_bytes()).hexdigest()

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": "tushare:fund_daily+fund_adj",
        "end_date": end_date,
        "parquet": str(parquet_path),
        "sha256": sha256,
        "total_rows": combined.height,
        "symbols": summary,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch isolated ETF daily data for Route A/B study")
    parser.add_argument("--config", type=Path, default=Path("config/deploy.local.toml"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--start-year", type=int, default=2020)
    parser.add_argument("--end-year", type=int, default=2026)
    parser.add_argument("--end-date", type=str, default="20261130")
    args = parser.parse_args(argv)

    cfg = tomllib.loads(args.config.read_text(encoding="utf-8"))
    token = cfg.get("tushare", {}).get("token", "")
    if not token:
        raise RuntimeError(f"Missing tushare.token in {args.config}")

    manifest = fetch_etf_dataset(
        token,
        DEFAULT_ETFS,
        start_year=args.start_year,
        end_year=args.end_year,
        end_date=args.end_date,
        out_dir=args.out,
    )
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
