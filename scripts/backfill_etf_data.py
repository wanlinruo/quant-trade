"""Managed backfill entry point for ETF daily (Tushare) and 1m minute (QMT gateway) tables (#771).

Writes ONLY to isolated warehouse tables `etf_daily` and `etf_minute_bars`;
never mutates stock tables (`tushare_daily`, `bar_daily`, `minute_bars`, `bar_minute_1m`).
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from qsys.data.etf_daily import MANAGED_ETFS
from qsys.data.pipeline.etf import (
    ingest_etf_daily,
    ingest_etf_minute_frame,
    reconcile_etf_minute_against_daily,
    strip_leading_zero_volume,
)
from qsys.data.providers.tushare import TushareProvider
from qsys.data.providers.tushare_client import TushareClient
from qsys.data.storage import Warehouse
from qsys.data.tushare_sync_cli import load_tushare_config
from qsys.data.windows_data_transport import WindowsDataTransport


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="受管宽基 ETF 日线与分钟线历史回填入口 (#771)")
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config/deploy.local.toml"))
    parser.add_argument("--mode", choices=("daily", "minute", "both"), default="both")
    parser.add_argument("--daily-start", type=date.fromisoformat, default=date(2020, 1, 1))
    parser.add_argument("--daily-end", type=date.fromisoformat, required=True)
    parser.add_argument("--minute-start", type=date.fromisoformat, default=date(2026, 1, 1))
    parser.add_argument("--minute-end", type=date.fromisoformat, default=None)
    parser.add_argument("--symbols", default="", help="逗号分隔标的；留空则使用受管 8 只 ETF")
    parser.add_argument("--win-host", default="Administrator@118.25.42.149")
    parser.add_argument("--win-key", default="/etc/qsys/components/daily-archive/windows-data-writer")
    parser.add_argument("--win-known-hosts", default="/etc/qsys/components/daily-archive/windows-known-hosts")
    parser.add_argument("--win-component", default="daily-archive")
    parser.add_argument("--win-script-source", type=Path, default=Path("scripts/win_download_minutes.py"))
    parser.add_argument("--work-root", type=Path, default=Path("/tmp/qsys-etf-backfill"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    warehouse = Warehouse(args.warehouse)

    if args.symbols.strip():
        chosen = {s.strip(): MANAGED_ETFS.get(s.strip(), s.strip()) for s in args.symbols.split(",") if s.strip()}
    else:
        chosen = dict(MANAGED_ETFS)

    if args.mode in ("daily", "both"):
        cfg = load_tushare_config(args.config)
        provider = TushareProvider(TushareClient(cfg.token))
        rows = ingest_etf_daily(provider, warehouse, args.daily_start, args.daily_end, symbols=chosen)
        print(f"[etf_daily] ingested {rows} rows ({args.daily_start}..{args.daily_end}, {len(chosen)} symbols)")

    if args.mode in ("minute", "both"):
        from qsys.data.daily_archive_cli import run_streaming
        from qsys.data.query import WarehouseQuery

        m_end = args.minute_end or args.daily_end
        daily_df = WarehouseQuery(warehouse).etf_daily(list(chosen), args.minute_start, m_end)
        if daily_df.height == 0:
            raise RuntimeError(
                f"etf_daily has 0 rows for {args.minute_start}..{m_end}; run --mode daily first."
            )
        # Windows gateway enforces JOB regex `minute_YYYYMMDD` and <= 31-day window per run.
        chunks: list[tuple[date, date]] = []
        cur = args.minute_start
        while cur <= m_end:
            hi = min(m_end, cur + timedelta(days=29))
            chunks.append((cur, hi))
            cur = hi + timedelta(days=1)

        run_id = f"etf-backfill-{uuid.uuid4().hex[:8]}"
        work = args.work_root / run_id
        local_dir = work / "downloads"
        local_dir.mkdir(parents=True, exist_ok=True)
        # Use a fixed non-trading date job folder (Jan 1) so backfill never collides with daily-archive.
        job = f"minute_{m_end.year}0101"

        key = os.path.expanduser(args.win_key)
        transport = WindowsDataTransport(
            args.win_host, key, component=args.win_component, known_hosts=args.win_known_hosts,
        )
        try:
            transport.probe()
            for idx, (lo, hi) in enumerate(chunks, 1):
                sub = daily_df.filter((pl.col("dt") >= lo) & (pl.col("dt") <= hi))
                if sub.height == 0:
                    continue
                mf = sub.select("symbol", pl.col("dt").dt.strftime("%Y-%m-%d").alias("dt")).unique().sort(["dt", "symbol"])
                mpath = work / f"manifest_{idx:02d}.csv"
                mf.write_csv(mpath)
                transport.prepare(job, mpath)
                cmd = transport.download_command(
                    job, args.win_script_source, f"{run_id}-c{idx:02d}", lo, hi
                )
                stream = transport.run_download(
                    cmd, runner=run_streaming, what=f"Windows 回填 ETF 分钟线 {idx}/{len(chunks)} ({lo}..{hi})",
                    timeout=1800, stall_timeout=600,
                )
                if stream.returncode != 0:
                    print(f"[etf_minute_bars] chunk {idx} download failed rc={stream.returncode}", file=sys.stderr)
                    return 1
            transport.receive(job, local_dir)
        finally:
            transport.close()

        frames = []
        for pq_file in sorted(local_dir.glob("*.parquet")):
            df = pl.read_parquet(pq_file).filter(pl.col("symbol").is_in(list(chosen)))
            if df.height > 0:
                frames.append(df)
        if not frames:
            print("[etf_minute_bars] no parquet rows received", file=sys.stderr)
            return 1
        raw = pl.concat(frames, how="vertical").unique(subset=["symbol", "dt"], keep="last")
        cleaned = strip_leading_zero_volume(raw)
        mismatches = reconcile_etf_minute_against_daily(cleaned, daily_df, tol_lots=5.0)
        total_rows = ingest_etf_minute_frame(cleaned, warehouse)
        print(f"[etf_minute_bars] ingested {total_rows} rows, daily volume mismatches={len(mismatches)}")
        for err in mismatches[:10]:
            print(f"  [mismatch] {err}", file=sys.stderr)
        if mismatches:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
