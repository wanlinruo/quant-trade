#!/usr/bin/env python3
"""只读输出某交易日的实盘降级/熔断统计（#747）。

    uv run --locked --no-sync python scripts/live_stability_report.py \
        --state /home/ubuntu/qsys/var/live-core/var/live-state.sqlite3 --day 2026-11-30
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    from qsys.live.stability import summarize
    from qsys.live.store import LiveStore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--day", type=date.fromisoformat, required=True)
    args = parser.parse_args(argv)
    if not args.state.is_file():
        parser.error(f"状态库不存在：{args.state}")
    store = LiveStore(args.state, read_only=True)
    try:
        events = store.degradation_events(args.day)
    except Exception as exc:  # N-1 库没有该表：如实报缺，不当作 0
        print(json.dumps({"day": args.day.isoformat(), "available": False,
                          "error": type(exc).__name__}, ensure_ascii=False))
        return 2
    print(json.dumps({"day": args.day.isoformat(), "available": True, **summarize(events)},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
