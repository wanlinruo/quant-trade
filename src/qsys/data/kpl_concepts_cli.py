"""开盘啦主线题材成分股（`kpl_concept_cons`）每日增量归档 CLI。

独立落盘于 `--out-root`（默认 `/data/qsys/kpl-shadow/kpl_concept_cons`），
对生产主 `warehouse` 100% 零写入、零锁冲突；非交易日静默 SKIPPED（退出码 0）。
"""

from __future__ import annotations

import argparse
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import structlog

from qsys.data.pipeline.kpl_concepts import (
    DEFAULT_MAX_OFFSET,
    DEFAULT_PAGE_LIMIT,
    sync_kpl_concepts_days,
)
from qsys.data.providers.tushare_client import TushareClient
from qsys.live.config import load_tushare_config
from qsys.paper.calendar import load_trading_calendar

log = structlog.get_logger("kpl_concept_sync")
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="开盘啦主线题材成分股每日分页归档")
    parser.add_argument(
        "--date",
        default=None,
        help="目标交易日 YYYY-MM-DD（默认上海时区当日；非交易日静默 SKIPPED）",
    )
    parser.add_argument(
        "--out-root",
        default="/data/qsys/kpl-shadow/kpl_concept_cons",
        help="独立受管落盘目录（不写入生产主 warehouse）",
    )
    parser.add_argument("--config", default="config/deploy.local.toml")
    parser.add_argument("--page-limit", type=int, default=DEFAULT_PAGE_LIMIT)
    parser.add_argument("--max-offset", type=int, default=DEFAULT_MAX_OFFSET)
    parser.add_argument("--sleep", type=float, default=0.12)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    target_day = date.fromisoformat(args.date) if args.date else datetime.now(_SHANGHAI).date()

    calendar = load_trading_calendar(args.config)
    if not calendar.is_trading_day(target_day):
        log.info("kpl_concept_sync.skipped_non_trading_day", dt=target_day.isoformat())
        print(f"{target_day.isoformat()} 非交易日，SKIPPED")
        return 0

    try:
        token = load_tushare_config(args.config).token
        client = TushareClient(token)
        results = sync_kpl_concepts_days(
            client,
            Path(args.out_root),
            [target_day],
            page_limit=args.page_limit,
            max_offset=args.max_offset,
            sleep_seconds=args.sleep,
            require_nonempty=True,
        )
    except Exception as exc:
        log.error("kpl_concept_sync.failed", dt=target_day.isoformat(), error_type=type(exc).__name__, error=str(exc))
        raise
    res = results[0]
    log.info("kpl_concept_sync.succeeded", dt=res.dt.isoformat(), pages=res.pages, rows=res.rows, path=str(res.path))
    print(f"kpl_concept_cons {res.dt.isoformat()}: pages={res.pages}, rows={res.rows} -> {res.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
