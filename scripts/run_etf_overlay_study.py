"""CLI wrapper for Route A & B ETF overlay study (delegates to packaged qsys.research.etf_overlay_runner)."""

from __future__ import annotations

import argparse
from pathlib import Path

from qsys.research.etf_overlay_runner import run_study


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Route A & B ETF overlay study")
    parser.add_argument("--etf-parquet", type=Path, default=None,
                        help="Optional override ETF parquet; defaults to managed warehouse/etf_daily")
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--v12-run-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    report = run_study(
        etf_parquet=args.etf_parquet,
        warehouse=args.warehouse,
        v12_run_dir=args.v12_run_dir,
        out_dir=args.out,
    )
    print(f"Wrote study report to {args.out / 'study_report.json'}")
    print(f"Standalone strategies evaluated: {len(report['standalone'])}")
    print(f"Overlay portfolio scenarios evaluated: {len(report['overlay_oos'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
