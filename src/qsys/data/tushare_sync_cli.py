"""Tushare 每日增量同步的可安装命令行入口。

用法:
    qsys-tushare-sync --warehouse /data/qsys/warehouse
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import structlog

from qsys.data.pipeline.sync_evidence import capture, observe_sync, record_consistency
from qsys.data.pipeline.tushare_sync import (
    completed_calendar_end,
    last_open_day,
    next_open_day,
    refresh_derived,
    sync,
)
from qsys.data.pipeline.canonical_publish import publish_postclose
from qsys.data.providers.tushare import TushareProvider
from qsys.data.providers.tushare_client import TushareClient
from qsys.data.pipeline.sector_epoch import invalidate, validate_roots
from qsys.data.pipeline.sector_files import begin_sync, finish_sync
from qsys.data.storage import Warehouse
from qsys.data.query import WarehouseQuery
from qsys.live.config import load_tushare_config
from qsys.ops.services import ServiceRun, Step, record_step

log = structlog.get_logger(__name__)


def late_listing_minute_gaps(warehouse: Warehouse, day: date) -> list[str]:
    """找出上市日有成交、原始或canonical分钟线尚未到齐的证券。

    只看 ``list_date == day``，避免把一般下载故障变成每次 Tushare 同步都会
    自动重试的无限恢复环；普通缺口仍由 service-checks 告警后人工处置。
    """
    query = WarehouseQuery(warehouse)
    listed = (
        query.instruments()
        .filter(pl.col("list_date") == day)["symbol"]
        .to_list()
    )
    if not listed:
        return []
    traded = query.tushare_daily(
        listed, day, day, columns=["symbol", "dt", "volume"]
    ).filter(pl.col("volume") > 0)
    if traded.height == 0:
        return []
    symbols = sorted(set(traded["symbol"].to_list()))
    bars = query.minute_bars(
        symbols,
        datetime.combine(day, datetime.min.time()),
        datetime.combine(day, datetime.max.time()),
    )
    published = query.bar_minute_1m(
        symbols,
        datetime.combine(day, datetime.min.time()),
        datetime.combine(day, datetime.max.time()),
        columns=["symbol"],
    )
    # 产物回传失败时可能已导入raw而尚未发布canonical。两层都到达
    # 才算收敛；raw已齐的重试由归档入口重新质检并发布，不重复下载。
    arrived = set(bars["symbol"].unique().to_list()) & set(published["symbol"].unique().to_list())
    return [symbol for symbol in symbols if symbol not in arrived]


def converge_late_listing_minutes(
    warehouse: Warehouse,
    day: date,
    *,
    warehouse_path: Path,
    config_path: Path,
    service_runs: Path,
    limit: int,
    timeout: int,
    paper_store: Path = Path("var/workbench/workbench.sqlite3"),
    record_root: Path | None = None,
    work_root: Path = Path("var"),
    win_key: Path = Path("~/.ssh/id_ed25519_winnode"),
    win_script_source: Path = Path("scripts/win_download_minutes.py"),
    run: ServiceRun | None = None,
    win_transport: str = "legacy",
    win_known_hosts: Path | None = None,
) -> int:
    """在收盘主数据更新后，对少量晚到上市标的执行一次受控幂等补采。"""
    with record_step(
        run, "晚到上市标的分钟线收敛", interface="Tushare 日线 → QMT 1 分钟线",
        table="minute_bars / bar_minute_1m",
    ) as step:
        missing = late_listing_minute_gaps(warehouse, day)
        if not missing:
            step.detail = "当日上市且有成交的证券分钟线已齐"
            return 0
        if len(missing) > limit:
            raise RuntimeError(
                f"晚到上市标的分钟缺口 {len(missing)} 只，超过自动补采上限 {limit}；"
                "拒绝把一般归档故障当成晚到新股自动重试"
            )

        command = [
            sys.executable, "-B", "-u", "-m", "qsys.data.daily_archive_cli",
            "--warehouse", str(warehouse_path),
            "--config", str(config_path),
            "--service-runs", str(service_runs),
            "--record-root", str(record_root or service_runs),
            "--work-root", str(work_root),
            "--paper-store", str(paper_store),
            "--win-key", str(win_key),
            "--win-transport", win_transport,
            "--win-component", "tushare-sync",
            "--win-script-source", str(win_script_source),
            "--lookback-days", "0",
            "--skip-auction",
            "--minute-symbols", ",".join(missing),
            "--minute-timeout", str(max(timeout - 120, 60)),
            "--minute-stall-timeout", str(min(300, max(timeout // 3, 60))),
        ]
        if win_known_hosts is not None:
            command += ["--win-known-hosts", str(win_known_hosts)]
        completed = subprocess.run(command, timeout=timeout, check=False)
        if completed.returncode:
            raise RuntimeError(
                f"晚到上市标的分钟补采失败 rc={completed.returncode}：{','.join(missing)}"
            )
        remaining = late_listing_minute_gaps(warehouse, day)
        if remaining:
            raise RuntimeError("补采退出成功但缺口仍存在：" + ",".join(remaining))
        step.rows = len(missing)
        step.detail = f"补采并发布 {len(missing)} 只：{','.join(missing)}"
        return len(missing)


def incremental_verification_summary(frame: pl.DataFrame) -> dict[str, object]:
    """按规则归并字段结果；不同规则的违规数不相加冒充独立市场问题数。"""
    blocking = frame.filter((~pl.col("passed")) & (pl.col("severity") == "blocking"))
    rules = []
    for check_id in sorted(blocking["check_id"].unique().to_list()):
        group = blocking.filter(pl.col("check_id") == check_id)
        # 同规则字段可能有不同责任范围，保留原计数组合，不取最大值或求和。
        counts = group.select("violations", "checked_rows").unique().sort(
            ["violations", "checked_rows"]
        ).to_dicts()
        rules.append({"check_id": check_id, "field_results": group.height,
                      "counts": counts,
                      "sample_paths": sorted(group["sample_path"].drop_nulls().unique().to_list())})
    return {"field_results": frame.height, "blocking_field_results": blocking.height,
            "blocking_rule_count": len(rules), "blocking_rules": rules}


def run_incremental_verification(warehouse: Warehouse, day: date, *,
                                 artifacts: Path | None = None,
                                 step: Step | None = None) -> int:
    """执行当日增量规则、落盘结果并返回 blocking 指标结果数。"""
    from qsys.data.catalog import checks as catalog_checks
    from qsys.data.query import WarehouseQuery

    now = datetime.now()
    context = catalog_checks.CheckContext(
        WarehouseQuery(warehouse), warehouse, day, day
    )
    verification_id = now.strftime("%Y%m%dT%H%M%S%f")
    frame = catalog_checks.run_checks(
        context,
        verification_id,
        now,
        scope=catalog_checks.Scope.INCREMENTAL,
        artifacts=artifacts,
    )
    capture("checks", frame, verification_id=verification_id, query=context.query)
    catalog_checks.write_results(warehouse, frame)
    if step is not None:
        step.progress = incremental_verification_summary(frame)
        step.progress["verification_run_id"] = frame["run_id"][0] if frame.height else None
    return frame.filter(
        (~pl.col("passed")) & (pl.col("severity") == "blocking")
    ).height


def after_sync(warehouse: Warehouse, day: date, *, ok: bool,
               run: ServiceRun | None = None,
               artifacts: Path | None = None) -> None:
    """主同步成功后验证；QMT补采失败不跳过，验证器故障仍在运行记录中记为警告。"""
    if not ok:
        log.info("verify.skipped_after_failed_sync", day=str(day))
        return
    with record_step(run, "增量质检", interface="仓库内规则", table="metric_checks") as step:
        try:
            blocking = (run_incremental_verification(warehouse, day, artifacts=artifacts, step=step)
                        if artifacts is not None else run_incremental_verification(warehouse, day, step=step))
        except Exception as exc:
            # 数据已经落盘。把同步改报失败会误导 systemd/Persistent 重补已完成数据。
            log.warning("verify.hook_crashed", day=str(day), error=str(exc))
            step.warn(f"质检程序出错：{exc}")
            return
        log.info("verify.after_sync_done", day=str(day), blocking=blocking)
        if blocking:
            detail = f"阻断级字段结果未通过 {blocking} 条"
            rules = step.progress.get("blocking_rules", [])
            if rules:
                detail += f"，涉及 {len(rules)} 条规则"
                for rule in rules[:5]:
                    counts = "、".join(
                        f"违规数 {count['violations']} / 检查数 {count['checked_rows']}"
                        for count in rule["counts"]
                    )
                    detail += f"；{rule['check_id']}：{counts}"
            step.warn(detail + "；详见服务质检与数据管理 → 指标字典（各规则计数不代表独立问题总数）")


def publish_canonical_after_sync(
    provider: TushareProvider,
    warehouse: Warehouse,
    day: date,
    *,
    run: ServiceRun | None = None,
) -> dict[str, int]:
    """legacy 事实和派生完成后发布 canonical；失败必须使同步任务失败。"""
    raw_calendar = provider.trade_cal(day, day, exchange="SSE")
    with record_step(
        run, "canonical 收盘发布", interface="legacy → canonical",
        table="bar_daily / state / reference",
    ) as step:
        capture("calendar", raw_calendar)
        result = publish_postclose(warehouse, raw_calendar, day)
        capture("reconciled", result.reconciled)
        step.rows = sum(result.counts.values())
        step.detail = f"{len(result.reconciled)} 张表写后对账通过"
    return result.counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, default=Path("warehouse"))
    parser.add_argument("--config", type=Path, default=Path("config/deploy.local.toml"))
    parser.add_argument("--block-trade-sync", action="store_true",
                        help="同步 Tushare 大宗交易（#608）；组件写路径与读者发布就绪前保持关闭")
    parser.add_argument("--day", type=date.fromisoformat, default=None,
                        help="指定交易日；不给则取最近一个已收盘交易日")
    parser.add_argument("--service-runs", type=Path, default=Path("var/service-runs"),
                        help="运行记录目录（服务管理页读取）")
    parser.add_argument("--artifacts", type=Path, default=None,
                        help="增量质检样本目录；独立组件必须显式指定")
    parser.add_argument("--late-minute-limit", type=int, default=20,
                        help="收盘同步后自动补采晚到上市标的的安全上限")
    parser.add_argument("--late-minute-timeout", type=int, default=900,
                        help="晚到上市标的分钟补采总超时秒数")
    parser.add_argument(
        "--late-minute-paper-store", type=Path,
        default=Path("var/workbench/workbench.sqlite3"),
        help="晚到分钟补采只读的模拟盘成交库",
    )
    parser.add_argument(
        "--late-minute-record-root", type=Path, default=None,
        help="晚到分钟补采运行记录根；默认沿用 --service-runs",
    )
    parser.add_argument(
        "--late-minute-work-root", type=Path, default=Path("var"),
        help="晚到分钟补采的 manifest、下载中转和归档根",
    )
    parser.add_argument(
        "--late-minute-win-key", type=Path,
        default=Path("~/.ssh/id_ed25519_winnode"),
        help="晚到分钟补采使用的 Windows 限权 SSH key",
    )
    parser.add_argument(
        "--late-minute-win-script-source", type=Path,
        default=Path("scripts/win_download_minutes.py"),
        help="随当前制品校验并上传的 Windows 分钟下载器",
    )
    parser.add_argument("--late-minute-win-known-hosts", type=Path, default=None)
    parser.add_argument("--late-minute-win-transport", choices=("legacy", "gateway"), default="legacy")
    parser.add_argument("--dividend-sync", action="store_true",
                        help="派生前取得完整QMT送配快照，仅追加无冲突事件")
    parser.add_argument("--dividend-initial-start", type=date.fromisoformat,
                        help="已验收历史后的首次采集起点；不从最后事件日期推断")
    parser.add_argument("--dividend-win-script-source", type=Path,
                        help="随制品携带且已获Windows gateway批准的送配下载器")
    parser.add_argument("--dividend-win-host", default="Administrator@118.25.42.149")
    parser.add_argument("--dividend-cash-source", choices=("qmt", "tushare"), default="qmt",
                        help="显式现金选源；tushare只认唯一实施记录，不回退或补空")
    parser.add_argument(
        "--dividend-max-deferred-gap-days", type=int, default=31,
        help="显式恢复参数：仅放宽 deferred_cash 回查跨度（31..90 天），不放宽主断流 31 天上限；日常定时任务不传",
    )
    parser.add_argument(
        "--late-minute-convergence", action="store_true",
        help="同步成功后收敛当日晚到上市标的；生产定时任务显式启用",
    )
    parser.add_argument(
        "--etf-daily-sync", action="store_true",
        help="同步受管宽基 ETF 日线与复权因子（Tushare fund_daily+fund_adj -> etf_daily，#771）",
    )
    args = parser.parse_args()
    if args.dividend_cash_source != "qmt" and not args.dividend_sync:
        parser.error("--dividend-cash-source requires --dividend-sync")
    if args.dividend_max_deferred_gap_days != 31 and not args.dividend_sync:
        parser.error("--dividend-max-deferred-gap-days requires --dividend-sync")
    if args.dividend_sync:
        from qsys.data.pipeline.dividend_sync import validate_max_deferred_gap_days

        try:
            validate_max_deferred_gap_days(args.dividend_max_deferred_gap_days)
        except ValueError as exc:
            parser.error(str(exc))
    if args.dividend_sync and (args.dividend_initial_start is None
                              or args.dividend_win_script_source is None
                              or args.late_minute_win_known_hosts is None
                              or args.late_minute_win_transport != "gateway"):
        parser.error("--dividend-sync requires explicit initial start, script and gateway credentials")

    validate_roots(args.warehouse, args.service_runs, "tushare-sync")
    with ServiceRun.open(args.service_runs, "tushare-sync") as run, observe_sync() as inputs:
        tushare_config = load_tushare_config(args.config)
        client = TushareClient(tushare_config.token)
        cash_client = (TushareClient(tushare_config.token, max_retries=1, timeout=10.0)
                       if args.dividend_cash_source == "tushare" else None)
        if args.dividend_sync:
            from qsys.data.pipeline.dividend_sync import prepare_cash_source

            prepare_cash_source(args.late_minute_work_root, cash_source=args.dividend_cash_source,
                                cash_client=cash_client, run_id=run.run_id)
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        # 16:00 前当日数据可能尚未结算；默认只允许选到前一自然日。
        calendar_end = completed_calendar_end(now)
        with run.step("确定交易日", interface="Tushare trade_cal") as step:
            day = args.day or last_open_day(client, calendar_end)
            step.detail = str(day) if day else "最近 30 天没有交易日"
        if day is None:
            run.skip("最近 30 天没有交易日")
            print("最近 30 天没有交易日，退出")
            return 0
        run.session = day
        invalidate(run)
        physical = begin_sync(run)

        warehouse = Warehouse(args.warehouse)
        provider = TushareProvider(client)
        counts = sync(provider, warehouse, day, run=run, block_trade=args.block_trade_sync)
        if args.etf_daily_sync:
            from qsys.data.pipeline.etf import ingest_etf_daily

            with record_step(run, "受管 ETF 日线", interface="Tushare fund_daily / fund_adj",
                             table="etf_daily") as step:
                counts["etf_daily"] = step.rows = ingest_etf_daily(
                    provider, warehouse, day - timedelta(days=7), day,
                )
                step.detail = f"{day - timedelta(days=7)}..{day} 受管 8 只 ETF 幂等更新"
        if args.dividend_sync:
            from qsys.data.pipeline.dividend_sync import sync_dividends
            from qsys.data.windows_data_transport import WindowsDataTransport
            try:
                with record_step(run, "QMT送配完整快照", interface="QMT get_divid_factors",
                                 table="corporate_actions") as step:
                    with WindowsDataTransport(
                        args.dividend_win_host, str(args.late_minute_win_key),
                        component="tushare-sync", known_hosts=str(args.late_minute_win_known_hosts),
                    ) as transport:
                        deferred_cash: list[str] = []
                        counts["corporate_actions"] = step.rows = sync_dividends(
                            warehouse, day, initial_start=args.dividend_initial_start,
                            work_root=args.late_minute_work_root, transport=transport,
                            script=args.dividend_win_script_source, run_id=run.run_id,
                            cash_source=args.dividend_cash_source,
                            cash_client=cash_client,
                            max_deferred_gap_days=args.dividend_max_deferred_gap_days,
                            warn=deferred_cash.append,
                        )
                        step.detail = f"现金选源 {args.dividend_cash_source}；原始QMT快照保留；仅追加无冲突事件"
                        if deferred_cash:
                            # 上游数据缺陷只告警，不阻断派生与发布（#636）。
                            log.warning("dividend.cash_deferred", detail=deferred_cash[0])
                            step.warn(f"{step.detail}；{deferred_cash[0]}")
            except Exception:
                # Preserve quality evidence for completed Tushare facts, but do
                # not derive or publish factors from an unverified event input.
                after_sync(warehouse, day, ok=True, run=run, artifacts=args.artifacts)
                raise
        # 次日开盘前选股要用次日的退市整理期池，今晚一并建好
        next_session = next_open_day(client, day)
        counts.update(refresh_derived(warehouse, day, run=run, next_session=next_session))
        counts.update(publish_canonical_after_sync(
            provider, warehouse, day, run=run
        ))
        try:
            if args.late_minute_convergence:
                counts["late_listing_minutes"] = converge_late_listing_minutes(
                    warehouse,
                    day,
                    warehouse_path=args.warehouse,
                    config_path=args.config,
                    service_runs=args.service_runs,
                    limit=args.late_minute_limit,
                    timeout=args.late_minute_timeout,
                    paper_store=args.late_minute_paper_store,
                    record_root=args.late_minute_record_root,
                    work_root=args.late_minute_work_root,
                    win_key=args.late_minute_win_key,
                    win_script_source=args.late_minute_win_script_source,
                    win_transport=args.late_minute_win_transport,
                    win_known_hosts=args.late_minute_win_known_hosts,
                    run=run,
                )
        except Exception:
            # Raw facts, derived tables and canonical publication are complete.
            # Keep quality evidence even when the separate QMT supplement fails;
            # after_sync records verifier errors as warnings, then re-raise the
            # original supplement failure so ServiceRun/systemd remain failed.
            after_sync(warehouse, day, ok=True, run=run, artifacts=args.artifacts)
            raise
        after_sync(warehouse, day, ok=True, run=run, artifacts=args.artifacts)
        record_consistency(inputs, run, day)
        finish_sync(run, physical)
    print(f"=== {day} ===")
    for name, rows in counts.items():
        print(f"  {name:22s} {rows:>9,} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
