"""Managed backfill entry point for ETF daily (Tushare) and 1m minute (QMT gateway) tables (#771).

Writes ONLY to isolated warehouse tables `etf_daily` and `etf_minute_bars`;
never mutates stock tables (`tushare_daily`, `bar_daily`, `minute_bars`, `bar_minute_1m`).
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from datetime import date
from pathlib import Path

import polars as pl

from qsys.data.etf_daily import MANAGED_ETFS
from qsys.data.pipeline.etf import ingest_etf_daily, ingest_etf_minute_parquet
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
        manifest_df = daily_df.select("symbol", pl.col("dt").dt.strftime("%Y-%m-%d").alias("dt")).unique().sort(["dt", "symbol"])
        run_id = f"etf-backfill-{uuid.uuid4().hex[:8]}"
        work = args.work_root / run_id
        local_dir = work / "downloads"
        local_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = work / "manifest.csv"
        manifest_df.write_csv(manifest_path)

        key = os.path.expanduser(args.win_key)
        transport = WindowsDataTransport(
            args.win_host, key, component=args.win_component, known_hosts=args.win_known_hosts,
        )
        try:
            transport.probe()
            job = f"etf_backfill_{args.minute_start:%Y%m%d}_{m_end:%Y%m%d}"
            transport.prepare(job, manifest_path)
            cmd = transport.download_command(job, args.win_script_source, run_id, args.minute_start, m_end)
            stream = transport.run_download(
                cmd, runner=run_streaming, what="Windows 回填 ETF 分钟线",
                timeout=3600, stall_timeout=600,
            )
            transport.receive(job, local_dir)
        finally:
            transport.close()

        if stream.returncode != 0:
            print(f"[etf_minute_bars] download failed rc={stream.returncode}", file=sys.stderr)
            return 1

        total_rows = 0
        mismatches: list[str] = []
        for pq_file in sorted(local_dir.glob("*.parquet")):
            rows, errs = ingest_etf_minute_parquet(pq_file, warehouse, reconcile_daily=True)
            total_rows += rows
            mismatches.extend(errs)
        print(f"[etf_minute_bars] ingested {total_rows} rows, daily volume mismatches={len(mismatches)}")
        for err in mismatches[:10]:
            print(f"  [mismatch] {err}", file=sys.stderr)
        if mismatches:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
