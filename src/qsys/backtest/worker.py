"""单个工作台任务的子进程入口。"""

from __future__ import annotations

import argparse
import traceback
from datetime import date
from pathlib import Path

from qsys.backtest.modes import RESEARCH, check_entry, decimal_job, ordinary, valid_job_id, valid_pricing
from qsys.backtest.research_report import pending
from qsys.backtest.runner import execute_backtest
from qsys.backtest.workbench import WorkbenchStore, version_id_for

# 工作台受管 KPL 的固定 ID。名称和草稿均可编辑，当前没有支持历史输入的版本。
_MANAGED_KPL_ID = "8d52c51793404369b1ca708ac2bb5d57"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--queue", action="store_true")
    parser.add_argument("--db", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--warehouse", required=True)
    parser.add_argument("--runs", required=True)
    args = parser.parse_args()
    store = WorkbenchStore(Path(args.db))
    job = store.job(args.job)
    if job is None or job.status != "running" or not valid_job_id(job.id):
        return 2
    workspace = Path(args.db).parent / "jobs" / job.id
    if workspace.is_symlink() or workspace.parent.is_symlink() or (workspace / "run.log").is_symlink():
        return 2
    workspace.mkdir(parents=True, exist_ok=True)
    config = job.config
    try:
        if job.strategy_id == _MANAGED_KPL_ID:
            raise ValueError(
                "KPL 历史回测尚未接入盘前快照和竞价逐笔数据，当前版本仅支持模拟盘。"
            )
        source = store.source_for_job(job.id)
        if version_id_for(job.strategy_id, source) != job.version_id:
            raise ValueError("回测任务策略版本不一致")
        strategy_file = workspace / "strategy.py"
        with strategy_file.open("x", encoding="utf-8", newline="") as stream:
            stream.write(source)
        if not valid_pricing(job.id, config):
            raise ValueError("工作台滑点版本不一致")
        mode = config.get("entry_fill", "open")
        check_entry(mode)
        output = Path(args.runs) / job.id
        if mode == RESEARCH:
            if not args.queue:
                raise ValueError("09:32 研究任务须由工作台队列执行和归档")
            output = pending(Path(args.runs), job.id)
            output.parent.mkdir(parents=True, exist_ok=False)
        elif not ordinary(job.id, config, job.run_name):
            raise ValueError("任务标识与入场模式不一致")
        execute_backtest(
            strategy_file, start=date.fromisoformat(str(config["start"])),
            end=date.fromisoformat(str(config["end"])), cash=float(config["cash"]),
            warehouse=Path(args.warehouse), out_dir=output,
            params=config.get("params", {}), jq_compat=bool(config.get("jq_compat", False)),
            progress=lambda done, total, session: store.progress(
                job.id, done, total, str(session)), strategy_source=source,
            # 没有此键的旧任务一律按原口径复现
            workbench=True, decimal_slippage=decimal_job(job.id),
            record_output=lambda files: store.record_output(job.id, files),
            entry_fill=mode,
        )
        if mode != RESEARCH and not args.queue:
            # 兼容单任务直调时也必须先核对内存输出、逐单文件与 ZIP。
            current = store.job(job.id)
            if not current or (current.config, current.version_id, current.strategy_id) != (
                    job.config, job.version_id, job.strategy_id):
                raise ValueError("任务配置已变化")
            store._complete(current, Path(args.runs), guard=lambda: None)
        return 0
    except Exception as exc:
        detail = "".join(traceback.format_exception(exc))
        with (workspace / "run.log").open("a", encoding="utf-8") as stream:
            stream.write(detail)
        store.finish(job.id, "failed", error=str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
