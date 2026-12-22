"""工作台报告的归档和研究结果读取约束。"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import zipfile
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from qsys.backtest.modes import (
    MINUTES, MODEL_0932, PREFIX, RESEARCH, decimal_job, ordinary, research_job, valid_pricing,
)
from qsys.strategy.parameters import parameter_specs, validate_parameters


REQUIRED = frozenset({
    "orders.csv", "fills.csv", "rejects.csv", "daily_nav.csv", "daily_positions.csv",
    "gate_decisions.csv", "closed_lots.csv", "metrics.csv", "README.txt", "config.json",
    "strategy.py", "run_status.csv", "daily_buy_details.csv", "branch_summary.csv",
    "candidate_funnel.csv", "monthly_returns.csv", "run.log",
})
OPTIONAL = frozenset({"regime_daily.csv", "benchmark_nav.csv", "continuous_orders.json"})


def expected_files(files: dict[str, str]) -> dict[str, str]:
    """直接对引擎内存中的完整序列化结果取摘要。日志由父进程补入。"""
    return {name: hashlib.sha256(content.encode()).hexdigest()
            for name, content in files.items() if name != "run.log"}


def pending(runs: Path, ident: str) -> Path:
    if not research_job(ident) or runs.is_symlink():
        raise ValueError("无效的研究任务或目录")
    return runs / f".{ident}.pending" / (PREFIX + ident)


def members(run: Path) -> list[Path]:
    if run.is_symlink() or run.parent.is_symlink() or not run.is_dir():
        raise ValueError("报告目录无效")
    paths = sorted(run.iterdir())
    allowed = REQUIRED | OPTIONAL | {run.name + ".zip"}
    if any(p.name not in allowed for p in paths):
        raise ValueError("报告含未授权文件")
    for path in paths:
        if (path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", path.name)):
            raise ValueError("报告含无效文件")
    return paths


@lru_cache(maxsize=2048)
def _digest(path, inode, size, mtime, ctime):
    # 已完成的报告只读，文件替换或原地更新都会使缓存失效。
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def seal(run, job, source: str, expected: dict | None = None) -> tuple[str, dict[str, tuple[int, str]]]:
    files = {}
    manifest = {}
    for path in members(run):
        st = path.stat()
        files[path.name] = _digest(path, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        manifest[path.name] = (st.st_size, files[path.name])
    if expected is not None:
        archive = run.name + ".zip"
        output = {k: v for k, v in files.items() if k not in {archive, "run.log"}}
        if output != expected:
            raise ValueError("回测归档与引擎原始输出不一致")
        with zipfile.ZipFile(run / archive) as zf:
            if sorted(zf.namelist()) != sorted(set(files) - {archive}):
                raise ValueError("回测归档清单不一致")
            for name in zf.namelist():
                data = zf.read(name)
                if name != "continuous_orders.json":
                    data = data.removeprefix(b"\xef\xbb\xbf")
                if hashlib.sha256(data).hexdigest() != files[name]:
                    raise ValueError("回测压缩包与文件不一致")
    binding = [job.id, job.strategy_id, job.version_id, job.config, source, run.name, manifest]
    return hashlib.sha256(json.dumps(binding, sort_keys=True, allow_nan=False).encode()).hexdigest(), manifest


def _verify_pricing(run: Path, job, cfg: dict) -> None:
    if not valid_pricing(job.id, job.config):
        raise ValueError("工作台滑点版本不一致")
    with (run / "run_status.csv").open(encoding="utf-8") as stream:
        status, = csv.DictReader(stream)
    if not decimal_job(job.id):
        if "slippage_version" in status or "slippage_rate" in status:
            raise ValueError("旧任务不能使用新版滑点报告")
        return

    from qsys.backtest.runner import cost_model

    jq = job.config.get("jq_compat", False)
    _, model, label = cost_model(jq, decimal_slippage=True)
    expected = model.identity()
    if not (cfg.get("jq_compat") is jq and cfg.get("cost_model") == label
            and cfg.get("run_id") and status.get("run_id") == cfg["run_id"]
            and all(cfg.get(k) == v and status.get(k) == str(v) for k, v in expected.items())):
        raise ValueError("滑点报告与冻结配置不一致")


def verify_files(run, job) -> None:
    mode = job.config.get("entry_fill", "open")
    required = REQUIRED | {run.name + ".zip"}
    if mode in MINUTES:
        required |= {"continuous_orders.json"}
    if required.difference(p.name for p in members(run) if p.name == "run.log" or p.stat().st_size):
        raise ValueError("回测报告不完整")
    cfg = json.loads((run / "config.json").read_bytes())
    _verify_pricing(run, job, cfg)
    if mode != RESEARCH:
        if (not ordinary(job.id, job.config, run.name) or run.name != job.id
                or cfg["entry_fill_mode"] != mode):
            raise ValueError("常规回测报告身份不一致")
        if mode == "continuous":
            trace = json.loads((run / "continuous_orders.json").read_text(encoding="utf-8"))
            if not isinstance(trace, list):
                raise ValueError("连续竞价逐单记录无效")


def verify(run, job, source: str) -> None:
    if (not research_job(job.id) or run.name != PREFIX + job.id
            or job.config.get("entry_fill") != RESEARCH):
        raise ValueError("研究任务身份不匹配")
    cfg = json.loads((run / "config.json").read_bytes())
    with (run / "run_status.csv").open(encoding="utf-8") as stream:
        status, = csv.DictReader(stream)
    version = hashlib.sha256(source.encode()).hexdigest()[:16]
    params = validate_parameters(parameter_specs(source), job.config.get("params", {}))
    from qsys.backtest.runner import cost_model

    cost = job.config.get("jq_compat", False)
    identity = cfg["continuous_execution"]
    if not (
        (run / "strategy.py").read_bytes() == source.encode("utf-8")
        and cfg["strategy_version"] == identity["strategy_version"] == version
        and int(status["sessions"]) == job.total == job.progress > 0
        and cfg["cost_model"] == cost_model(cost)[2]
        and cfg["entry_fill_mode"] == status["entry_fill_mode"] == RESEARCH
        and cfg["entry_fill"].startswith("09:32 ") and cfg["source"] == "web"
        and identity["model"] == status["model"] == MODEL_0932
        and identity["research_only"] is True
        and identity["minute_at"] == MINUTES[RESEARCH].isoformat()
        and re.fullmatch("[0-9a-f]{64}", identity["inputs_sha256"])
        and cfg["run_id"] and status["run_id"] == cfg["run_id"]
        and cfg["start"] == status["start"] == job.config["start"]
        and cfg["end"] == status["end"] == job.config["end"]
        and cfg["initial_cash"] == float(status["initial_value"]) == job.config["cash"]
        and cfg["params"] == identity["params"] == params
        and cfg["jq_compat"] is identity["jq_compat"] is cost
        and MODEL_0932 in (run / "README.txt").read_text(encoding="utf-8")
    ):
        raise ValueError("研究报告与冻结配置不一致")
    trace = json.loads((run / "continuous_orders.json").read_text(encoding="utf-8"))
    if not isinstance(trace, list) or any(
        row["model"] != MODEL_0932 or not row["at"].endswith(" 09:32:00") for row in trace
    ):
        raise ValueError("研究逐单记录不匹配")
    # 对照原始委托和撮合时实际读取的输入，拆单同股同时刻只计一次行情。
    with (run / "orders.csv").open(encoding="utf-8") as stream:
        orders = {o["order_id"]: o for o in csv.DictReader(stream)}
    inputs = {}
    seen = set()
    for row in trace:
        order = orders[row["order_id"]]
        decision = datetime.fromisoformat(row["decision_at"])
        at, symbol = row["at"], row["symbol"]
        if (order["side"] != "buy" or order["symbol"] != symbol or int(order["qty"]) != row["qty"]
                or order["order_id"] in seen or datetime.fromisoformat(order["created_at"]) != decision
                or decision.date() != datetime.fromisoformat(at).date()):
            raise ValueError("研究逐单记录与委托不符")
        seen.add(order["order_id"])
        if "canonical" in row:
            bar = row["canonical"]
            if bar["visible_at"] != at or bar["symbol"] != symbol or bar["source"] != row["source"]:
                raise ValueError("研究逐单记录与行情不符")
            data = {"canonical": bar}
        elif row.get("missing") is True:
            data = {"missing": True, "symbol": symbol, "at": at}
        elif not row["fill_qty"] and any("no bar" in r["reason"] for r in row["rejects"]):
            continue
        else:
            raise ValueError("研究逐单记录缺失行情")
        if inputs.setdefault((at, symbol), data) != data:
            raise ValueError("研究逐单记录行情冲突")
    encoded = json.dumps([inputs[k] for k in sorted(inputs)], sort_keys=True, allow_nan=False)
    if hashlib.sha256(encoded.encode()).hexdigest() != identity["inputs_sha256"]:
        raise ValueError("研究逐单记录与输入摘要不符")
