"""研究侧新契约：策略、回测、研究任务的读取与下载（#662 R3，设计文档 §6.3、§8.10、§8.11）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from qsys.paper.store import PaperStore
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.config import WebConfig
from qsys.webapp.live_kill_status import LiveKillReader
from qsys.webapp.queries.backtest_runs import BacktestRuns
from qsys.webapp.contracts.research import (
    BacktestList, BacktestPending, BacktestReport, ResearchJobList, StrategyDetail, StrategyList,
)
from qsys.backtest.workbench import WorkbenchStore
from tests.webapp.research_helpers import research_console

SOURCE = '''
from qsys.strategy.base import Strategy
PARAMETERS = {"window": {"type": "int", "default": 20, "min": 2}}
class Demo(Strategy):
    pass
'''

STATUS = (
    "run_id,strategy,start,end,sessions,initial_value,total_value,cumulative_return,fills,buys,"
    "sells,rejects,closed_lots,gate_decisions,gate_allowed,gate_rejected\n"
    "r1,Demo,2024-01-02,2024-01-05,4,100000,99000,-0.01,2,1,1,1,1,0,0,0\n"
)


def publish_report(root: Path, name: str, *, bench_missing_day: bool = False, lots: bool = True) -> None:
    run = root / name
    run.mkdir(parents=True)
    (run / "run_status.csv").write_text(STATUS, encoding="utf-8")
    (run / "config.json").write_text(json.dumps({"cost_model": "qsys 实盘档位"}), encoding="utf-8")
    (run / "metrics.csv").write_text("metric,value\nmax_drawdown,-0.2\nbenchmark_return,0.1\nsharpe,1.25\n",
                                     encoding="utf-8")
    (run / "daily_nav.csv").write_text(
        "date,total_value,available_cash,position_count,daily_return\n"
        "2024-01-02,100000,100000,0,\n2024-01-03,110000,0,1,0.1\n"
        "2024-01-04,88000,0,1,-0.2\n2024-01-05,99000,0,1,0.125\n", encoding="utf-8")
    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    if bench_missing_day:
        days.remove("2024-01-04")
    (run / "benchmark_nav.csv").write_text(
        "date,total_value,daily_return\n" + "".join(f"{d},{100 + i},0\n" for i, d in enumerate(days)),
        encoding="utf-8")
    (run / "monthly_returns.csv").write_text("month,return\n2024-01,-0.01\n", encoding="utf-8")
    (run / "fills.csv").write_text(
        "filled_at,stock,symbol,side,qty,price,fee,notional\n"
        "2024-01-03T09:31:00,600000.XSHG,600000.SH,buy,100,10.0,5.0,1000.0\n"
        "2024-01-05T14:55:00,600000.XSHG,600000.SH,sell,100,9.9,5.0,990.0\n", encoding="utf-8")
    (run / "rejects.csv").write_text("date,symbol,reason\n2024-01-04,600001.SH,涨停\n",
                                     encoding="utf-8")
    if lots:
        (run / "closed_lots.csv").write_text(
            "lot_id,stock,symbol,strategy_tag,entry_time,exit_time,entry_price,exit_price,qty,"
            "return_pct,realized_pnl_gross,holding_trade_days,entry_notional\n"
            "L1,600000.XSHG,600000.SH,s6,2024-01-03T09:31:00,2024-01-05T14:55:00,10.0,9.9,100,"
            "-0.01,-10.0,2,1000.0\n", encoding="utf-8")


@pytest.fixture
def env(warehouse, tmp_path):
    db = tmp_path / "workbench.sqlite3"
    wb, paper = WorkbenchStore(db), PaperStore(db)
    runs = tmp_path / "runs"
    runs.mkdir()
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "sample.py").write_text(SOURCE, encoding="utf-8")
    state = SimpleNamespace(wb=wb, paper=paper, runs=runs, lineage=None, research=None, core_label="影子盘")

    def client() -> TestClient:
        cfg = WebConfig()
        return TestClient(create_app(WebappDeps(
            live_kill=LiveKillReader(None, None),
            workbench=wb,
            runs=BacktestRuns(runs),
            paper=paper,
            strategy_templates=templates,
            research_jobs=state.research,
            shadow_lineage=lambda: state.lineage,
            core_label=state.core_label,
        ), cfg))
    state.client = client
    return state


def succeeded_backtest(env, strategy_id: str, **kw) -> str:
    job = env.wb.enqueue(strategy_id, {"start": "2024-01-02", "end": "2024-01-05", "cash": 100000,
                                       "params": {"window": 20}})
    env.wb.claim_next()
    env.wb.finish(job.id, "succeeded", run_name=job.id)
    publish_report(env.runs, job.id, **kw)
    return job.id


def test_strategies_list_stage_and_latest_backtest(env):
    s = env.wb.create_strategy("demo", SOURCE)
    env.wb.create_strategy("draft-only", SOURCE)
    bt = succeeded_backtest(env, s.id)
    c = env.client()
    body = c.get("/api/app/strategies").json()
    assert body["enabled"] and body["templates"] == ["sample.py"] and body["core_label"] == "影子盘"
    rows = {r["name"]: r for r in body["strategies"]}
    assert rows["demo"]["stage"] == "backtest" and rows["draft-only"]["stage"] == "draft"
    shared = {r["id"]: r for r in c.get("/api/app/backtests").json()["rows"]}[bt]
    assert rows["demo"]["latest_backtest"] == shared
    assert rows["demo"]["latest_backtest"]["total_return"] == pytest.approx(-0.01)
    assert rows["demo"]["latest_backtest"]["max_drawdown"] == pytest.approx(-0.2)
    assert rows["draft-only"]["latest_backtest"] is None
    # #709：夏普直取 metrics.csv，净值直取 daily_nav.csv（时间正序）
    assert rows["demo"]["latest_backtest"]["sharpe"] == pytest.approx(1.25)
    assert rows["demo"]["latest_backtest_nav"] == [100000, 110000, 88000, 99000]
    assert rows["draft-only"]["latest_backtest_nav"] == []


def test_strategy_stage_paper_and_live(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id)
    acct = env.paper.create(bt, "A", 100000, date(2024, 2, 1))
    row = env.client().get("/api/app/strategies").json()["strategies"][0]
    assert (row["stage"], row["stage_label"], row["stage_detail"]) == ("paper", "模拟", "A")
    env.lineage = SimpleNamespace(strategy_id=s.id, version_id=acct.version_id)
    row = env.client().get("/api/app/strategies").json()["strategies"][0]
    assert (row["stage"], row["stage_label"]) == ("live", "影子盘")
    assert row["in_use"] is True and row["used_by"] == ["影子盘", "模拟账户 A"]


def test_strategy_detail(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id)
    c = env.client()
    d = c.get(f"/api/app/strategies/{s.id}").json()
    assert d["source"] == SOURCE and d["parameters"][0]["name"] == "window"
    assert [b["id"] for b in d["backtests"]] == [bt] and len(d["versions"]) == 1
    assert c.get("/api/app/strategies/nope").status_code == 404



def test_backtest_detail_report(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id)
    d = env.client().get(f"/api/app/backtests/{bt}").json()
    assert d["report"] is True and d["strategy_id"] == s.id
    assert d["summary"]["cumulative_return"] == pytest.approx(-0.01)
    assert d["metrics"]["max_drawdown"] == pytest.approx(-0.2)
    assert [p["date"] for p in d["series"]] == ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    assert d["episodes"][0]["peak_date"] == "2024-01-03" and d["episodes"][0]["recovery_date"] is None
    assert d["monthly"] == [{"month": "2024-01", "value": -0.01}]
    assert d["fills_total"] == 2 and len(d["fills"]) == 2 and len(d["rejects"]) == 1
    assert d["warnings"] == ["下单被拒 1 笔（详见 rejects.csv）"]
    # #709：往返交易直取 closed_lots.csv
    assert d["lots_total"] == 1 and d["lots"][0]["holding_trade_days"] == 2
    assert d["lots"][0]["return_pct"] == pytest.approx(-0.01)


def test_backtest_report_without_closed_lots_file_is_null(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id, lots=False)
    d = env.client().get(f"/api/app/backtests/{bt}").json()
    assert d["lots"] is None and d["lots_total"] == 0 and d["fills_total"] == 2


def test_series_keeps_missing_benchmark_as_null(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id, bench_missing_day=True)
    d = env.client().get(f"/api/app/backtests/{bt}").json()
    day = d["series"][2]
    assert day["benchmark"] is None and day["excess"] is None and day["strategy"] == pytest.approx(-0.12)
    assert "1 个交易日缺基准，图上断开" in d["warnings"]


def test_backtest_detail_running_job(env):
    s = env.wb.create_strategy("demo", SOURCE)
    job = env.wb.enqueue(s.id, {"start": "2024-01-02", "end": "2024-01-05", "cash": 1, "params": {}})
    c = env.client()
    d = c.get(f"/api/app/backtests/{job.id}").json()
    assert d["report"] is False and d["job"]["status"] == "queued" and "log_tail" in d
    rows = c.get("/api/app/backtests").json()["rows"]
    assert rows[0]["status"] == "queued" and rows[0]["progress"] == 0
    assert c.get("/api/app/backtests/nope").status_code == 404





def test_endpoints_disabled_without_services(warehouse):
    cfg = WebConfig()
    c = TestClient(create_app(WebappDeps(live_kill=LiveKillReader(None, None)), cfg))
    for url in ("/api/app/strategies", "/api/app/backtests", "/api/app/research-jobs"):
        r = c.get(url)
        assert r.status_code == 200 and r.json() == {"schema_version": 1, "enabled": False}
        assert r.headers["cache-control"] == "no-store"


    for url in ("/api/app/backtests/x/files/a.csv", "/api/app/research-jobs/x/files/a.csv"):
        assert c.get(url).status_code == 404


def test_research_jobs_list(env, tmp_path):
    env.research = research_console(tmp_path)
    first = env.research.submit("verify-snapshot", {"purpose": "x"}).job_id
    claimed = env.research.store.claim_next()
    env.research.store.transition(claimed, "running")
    env.research.store.transition(claimed, "failed")
    body = env.client().get("/api/app/research-jobs").json()
    ResearchJobList.model_validate(body)
    assert body["enabled"] and body["submission_enabled"]
    job = body["jobs"][0]
    assert job["id"] == first and job["state"] == "failed" and job["task"] == "verify-snapshot"
    assert job["code_sha"] == "a" * 40 and job["snapshot_id"] == "close-20261013"
    assert job["timeout_seconds"] == 14_400 and job["artifacts"] == []
    assert job["created_at"].endswith("+08:00")


def test_research_responses_validate_against_contracts(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id)
    running = env.wb.enqueue(s.id, {"start": "2024-01-02", "end": "2024-01-05", "cash": 1, "params": {}})
    c = env.client()
    StrategyList.model_validate(c.get("/api/app/strategies").json())
    StrategyDetail.model_validate(c.get(f"/api/app/strategies/{s.id}").json())
    BacktestList.model_validate(c.get("/api/app/backtests").json())
    BacktestReport.model_validate(c.get(f"/api/app/backtests/{bt}").json())
    BacktestPending.model_validate(c.get(f"/api/app/backtests/{running.id}").json())


def test_backtest_list_blank_status_values_are_null(env):
    run = env.runs / "cli-run"
    run.mkdir()
    (run / "run_status.csv").write_text(STATUS.replace("99000,-0.01,2,1,1,1", "99000,,2,,1,"), encoding="utf-8")
    c = env.client()
    row = {r["id"]: r for r in c.get("/api/app/backtests").json()["rows"]}["cli-run"]
    assert row["total_return"] is None and row["source"] == "cli" and row["created_at"] is None
    d = c.get("/api/app/backtests/cli-run").json()
    assert d["summary"]["buys"] is None and d["summary"]["rejects"] is None
    assert d["summary"]["generated_at"] is None and d["summary"]["cost_model"] is None


def test_backtest_file_download_via_new_route(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id)
    (env.runs / bt / "state.sqlite3").write_bytes(b"x")
    c = env.client()
    names = [f["name"] for f in c.get(f"/api/app/backtests/{bt}").json()["files"]]
    assert "fills.csv" in names and "state.sqlite3" not in names
    r = c.get(f"/api/app/backtests/{bt}/files/fills.csv")
    assert r.status_code == 200 and r.content.startswith(b"filled_at,")
    assert r.headers["content-disposition"].startswith("attachment;")
    assert c.get(f"/api/app/backtests/{bt}/files/state.sqlite3").status_code == 404
    assert c.get(f"/api/app/backtests/{bt}/files/..%2Frun_status.csv").status_code == 404
    assert c.get("/api/app/backtests/..%2F..%2Fetc/files/passwd").status_code == 404


def test_research_artifact_download_checks_manifest(env, tmp_path):
    import hashlib
    env.research = research_console(tmp_path)
    job_id = env.research.submit("verify-snapshot", {}).job_id
    claimed = env.research.store.claim_next()
    env.research.store.transition(claimed, "running")
    art = env.research.root / "jobs" / job_id / "artifacts"
    (art / "out").mkdir(parents=True)
    body = b"result-bytes"
    (art / "out" / "report.json").write_bytes(body)
    (art / "manifest.json").write_text(json.dumps({"files": [
        {"path": "out/report.json", "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}]}),
        encoding="utf-8")
    c = env.client()
    listed = {j["id"]: j for j in c.get("/api/app/research-jobs").json()["jobs"]}[job_id]
    assert listed["artifacts"] == [{"path": "out/report.json", "bytes": len(body),
                                    "sha256": hashlib.sha256(body).hexdigest()}]
    ok = c.get(f"/api/app/research-jobs/{job_id}/files/out/report.json")
    assert ok.status_code == 200 and ok.content == body
    assert c.get(f"/api/app/research-jobs/{job_id}/files/manifest.json").status_code == 404
    (art / "out" / "report.json").write_bytes(b"tampered!!!!")
    assert c.get(f"/api/app/research-jobs/{job_id}/files/out/report.json").status_code == 404


def test_core_label_follows_deployment_mode_even_with_explicit_deps(env):
    env.core_label = "实盘"
    assert env.client().get("/api/app/strategies").json()["core_label"] == "实盘"


def test_strategy_separates_draft_backtest_paper_and_live_versions_after_draft_edit(env):
    """#851：草稿改版后，旧回测、模拟与实盘版本仍清晰归属各自旧版，且新草稿仍可保存。"""
    from types import SimpleNamespace
    from qsys.backtest.workbench import version_id_for

    s = env.wb.create_strategy("demo", SOURCE)
    old_ver = version_id_for(s.id, SOURCE)
    bt = succeeded_backtest(env, s.id)
    # 模拟账户与实盘均冻结在旧版本
    env.paper.create(bt, "模拟一号", 100_000, date(2024, 2, 1))
    env.lineage = SimpleNamespace(strategy_id=s.id, version_id=old_ver)
    # 修改草稿，尚未重测
    new_source = SOURCE + "\n# edited draft\n"
    env.wb.save_strategy(s.id, "demo", new_source)
    new_ver = version_id_for(s.id, new_source)
    assert new_ver != old_ver

    c = env.client()
    row = c.get("/api/app/strategies").json()["strategies"][0]
    assert row["version_id"] == new_ver
    assert row["in_use"] is False and row["used_by"] == []
    assert row["latest_backtest"]["id"] == bt
    assert row["latest_backtest"]["version_id"] == old_ver
    assert row["paper_versions"] == [{"label": "模拟一号", "version_id": old_ver}]
    assert row["live_version_id"] == old_ver

    detail = c.get(f"/api/app/strategies/{s.id}").json()
    versions_by_id = {v["id"]: v for v in detail["versions"]}
    assert "模拟账户 模拟一号" in versions_by_id[old_ver]["used_by"]
    assert "影子盘" in versions_by_id[old_ver]["used_by"]
    # 新草稿未在模拟/实盘使用，仍允许继续保存（不会因旧版在用而误拦截）
    saved = c.put(f"/api/app/strategies/{s.id}", json={"name": "demo", "source": new_source + "# v2\n"})
    assert saved.status_code == 200


def test_backtest_runs_int_parser_rejects_non_finite_and_fractional():
    """#851：_int / _nonneg_int 对 inf/nan/小数/布尔值及负股票池规模 fail-closed 返回 None。"""
    from qsys.webapp.queries.backtest_runs import _int, _nonneg_int

    assert _int(5120) == 5120
    assert _int(5120.0) == 5120
    assert _int(" 300 ") == 300
    assert _nonneg_int(0) == 0 and _nonneg_int(5120) == 5120
    assert _nonneg_int(-1) is None and _nonneg_int("-5") is None
    for bad in (None, True, False, float("inf"), float("-inf"), float("nan"), 3.9, "3.9", "abc", []):
        assert _int(bad) is None
        assert _nonneg_int(bad) is None


def test_backtest_report_extracts_benchmark_universe_version_and_oos_evidence(env):
    """#851：提取 benchmark/universe_size/strategy_version/out_of_sample；无证据不猜 OOS。"""
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id)
    cfg_path = env.runs / bt / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg.update({"benchmark": "000300.SH", "universe_size": 5120, "out_of_sample": "2024-07~2024-12"})
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    c = env.client()
    report = c.get(f"/api/app/backtests/{bt}").json()
    assert report["summary"]["benchmark"] == "000300.SH"
    assert report["summary"]["universe_size"] == 5120
    assert report["summary"]["out_of_sample"] == "2024-07~2024-12"
    # Web job 优先用 job.version_id，与策略草稿同源
    assert report["summary"]["strategy_version"] == env.wb.job(bt).version_id

    # CLI 运行且 out_of_sample=False / 缺 benchmark 时均为 None，不误打标签
    cli = env.runs / "cli-no-bench"
    cli.mkdir()
    (cli / "run_status.csv").write_text(STATUS, encoding="utf-8")
    (cli / "config.json").write_text(json.dumps({
        "strategy_version": "deadbeef12345678", "universe_size": 300, "out_of_sample": False,
    }), encoding="utf-8")
    cli_report = c.get("/api/app/backtests/cli-no-bench").json()
    assert cli_report["summary"]["strategy_version"] == "deadbeef12345678"
    assert cli_report["summary"]["benchmark"] is None
    assert cli_report["summary"]["universe_size"] == 300
    assert cli_report["summary"]["out_of_sample"] is None
