"""工作台新版滑点只在入队时选定，回退开关不能改变存量任务。"""

import csv
import json
import shutil
from datetime import datetime, time

import polars as pl
import pytest

from qsys.backtest.modes import COMPLETED, PREFIX, RESEARCH
from qsys.backtest.workbench import BacktestQueue
from qsys.data import schema
from qsys.webapp.queries import research
from tests.webapp.test_research_0932 import BASE, CONFIG, DAY, market  # noqa: F401
from tests.webapp.test_webapp_research import env  # noqa: F401

SWITCH = "QSYS_WORKBENCH_DECIMAL_SLIPPAGE"
VERSION = "fixed-rate-decimal-v2"
SOURCE = """
from qsys.strategy.base import Strategy
from qsys.core.types import Symbol
from qsys.core.trading import Side

class Buy(Strategy):
    def on_init(self, ctx):
        ctx.schedule.auction("09:25:10")

    def on_auction(self, ctx):
        ctx.order.submit(Symbol.parse("000001.SZ"), Side.BUY, 100)
"""


@pytest.fixture
def strategy(env, warehouse, market):
    row = dict(symbol="000001.SZ", dt=DAY, pre_close=10., open=10., high=11., low=9.,
               close=10., volume=1000., amount=1000000., limit_up=11., limit_down=9.)
    for name in ("bar_daily", "price_limit_daily"):
        columns = getattr(schema, name.upper())
        warehouse.write(name, pl.DataFrame([row]).select(columns.names).to_arrow().cast(columns),
                        year=DAY.year)
    auction = dict(row, dt=datetime.combine(DAY, time(9, 30)), high=10., low=10.)
    table = pl.DataFrame([auction]).select(schema.MINUTE_BARS.names).to_arrow().cast(schema.MINUTE_BARS)
    warehouse.write_day("minute_bars", table, day=DAY)
    return env.wb.create_strategy("precision", SOURCE)


def run_next(env, market):
    job = env.wb.claim_next()
    BacktestQueue(env.wb, market, env.runs, timeout_seconds=60)._run(job)
    return env.wb.job(job.id)


def report(env, job):
    assert job.status in ("succeeded", COMPLETED), job.error
    run = env.runs / job.run_name
    with (run / "fills.csv").open() as f:
        fill, = csv.DictReader(f)
    with (run / "run_status.csv").open() as f:
        status, = csv.DictReader(f)
    return float(fill["price"]), json.loads((run / "config.json").read_bytes()), status


def test_queue_freezes_price_across_switch(env, market, strategy, monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)
    env.wb.enqueue(strategy.id, CONFIG)
    monkeypatch.setenv(SWITCH, "1")
    new = env.wb.enqueue(strategy.id, CONFIG)
    old = run_next(env, market)
    monkeypatch.delenv(SWITCH)
    final = run_next(env, market)
    old_price, previous, old_status = report(env, old)
    price, cfg, status = report(env, final)
    assert old_price == 10.0
    assert price == 10.01
    assert new.id == final.id and new.id.startswith("r32-s2-")
    assert final.status == COMPLETED and final.run_name == PREFIX + new.id
    assert "slippage_version" not in previous and "slippage_version" not in old_status
    assert cfg["run_id"] != previous["run_id"]
    assert cfg["slippage_version"] == status["slippage_version"] == new.config["slippage_version"] == VERSION
    assert cfg["slippage_rate"] == float(status["slippage_rate"]) == .0005
    assert env.wb.verified_files(old, env.runs) and env.wb.verified_files(final, env.runs)
    with pytest.raises(LookupError):
        env.paper.create(new.id, "denied", 100000., DAY)


@pytest.mark.parametrize("bad", [None, "", "legacy", "fixed-rate-decimal-v3"])
def test_reject_unknown_and_missing_version(env, market, strategy, monkeypatch, bad):
    monkeypatch.setenv(SWITCH, "1")
    job = env.wb.enqueue(strategy.id, CONFIG)
    changed = dict(job.config, slippage_version=bad)
    if bad is None:
        del changed["slippage_version"]
    with env.wb._connect() as db:
        db.execute("UPDATE backtest_jobs SET config_json=? WHERE id=?", (json.dumps(changed), job.id))
    final = run_next(env, market)
    assert final.status == "failed" and "滑点" in final.error
    assert not final.run_name and not list(env.runs.iterdir())


def test_ordinary_requires_receipt_even_when_disabled(env, market, strategy, monkeypatch):
    from qsys.paper.store import PaperStore

    monkeypatch.setenv(SWITCH, "1")
    params = {"slippage_version": "not-the-engine", "slippage_rate": 2}
    job = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill="open", params=params, jq_compat=True))
    assert job.id.startswith("s2-")
    monkeypatch.delenv(SWITCH)
    final = run_next(env, market)
    price, cfg, status = report(env, final)
    assert price == 10.01 and cfg["params"] == params
    assert cfg["slippage_version"] == status["slippage_version"] == VERSION
    assert cfg["slippage_rate"] == .00123
    client = env.client()
    monkeypatch.setattr(research, "JOB_SCAN", 0)
    run = env.runs / job.id
    shutil.copytree(run, env.runs / "renamed")
    rows = client.get(BASE).json()["rows"]
    assert [(r["id"], r["status"]) for r in rows] == [(job.id, "succeeded")]
    assert client.get(f"{BASE}/{job.id}/files/config.json").status_code == 200
    assert client.get(f"{BASE}/renamed").status_code == 404
    assert client.get(f"{BASE}/renamed/files/config.json").status_code == 404
    paper = PaperStore(env.wb.path, runs=env.runs)
    try:
        assert paper.create(job.id, "allowed", 100000., DAY).backtest_id == job.id
        with env.wb._connect() as db:
            db.execute("DELETE FROM backtest_outputs WHERE job_id=?", (job.id,))
        assert env.wb.verified_files(final, env.runs) == {}
        assert client.get(BASE).json()["rows"][0]["status"] == "invalid_report"
        assert client.get(f"{BASE}/{job.id}/files/config.json").status_code == 404
        with pytest.raises(LookupError):
            paper.create(job.id, "denied", 100000., DAY)
    finally:
        paper.close()
    with env.wb._connect() as db:
        db.execute("DELETE FROM backtest_jobs WHERE id=?", (job.id,))
    assert client.get(BASE).json()["rows"] == []
    assert client.get(f"{BASE}/{job.id}").status_code == 404
    assert client.get(f"{BASE}/{job.id}/files/config.json").status_code == 404


def test_no_direct_success_or_injected_version(env, strategy, monkeypatch):
    for key in ("slippage_version", "slippage_rate"):
        with pytest.raises(ValueError, match="服务端"):
            env.wb.enqueue(strategy.id, {**CONFIG, key: VERSION})
    monkeypatch.setenv(SWITCH, "1")
    job = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill="open"))
    env.wb.claim_next()
    with pytest.raises(ValueError, match="核验归档"):
        env.wb.finish(job.id, "succeeded", run_name=job.id)
    assert env.wb.job(job.id).status == "running"


@pytest.mark.parametrize("mode", ["continuous", RESEARCH])
def test_cross_version_report_rejected(env, market, monkeypatch, mode):
    from qsys.backtest.research_report import verify_files
    from tests.webapp.test_webapp_research import SOURCE as empty_strategy

    strategy = env.wb.create_strategy("empty", empty_strategy)
    monkeypatch.setenv(SWITCH, "1")
    job = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill=mode))
    final = run_next(env, market)
    assert final.status == (COMPLETED if mode == RESEARCH else "succeeded"), final.error
    run = env.runs / final.run_name
    assert env.wb.verified_files(final, env.runs)
    cfg = run / "config.json"
    original = json.loads(cfg.read_bytes())
    for key, value in [("slippage_version", "older"), ("slippage_rate", .00123), ("jq_compat", True)]:
        cfg.write_text(json.dumps({**original, key: value}))
        with pytest.raises(ValueError, match="滑点"):
            verify_files(run, final)
        assert env.wb.verified_files(final, env.runs) == {}
    cfg.write_text(json.dumps(original))
    status = run / "run_status.csv"
    status.write_text(status.read_text().replace(VERSION, "older"))
    with pytest.raises(ValueError, match="滑点"):
        verify_files(run, final)
    assert env.client().get(f"{BASE}/{job.id}/files/config.json").status_code == 404


@pytest.mark.parametrize("change_both", [False, True])
def test_frozen_rate_cannot_drift_before_or_after_run(env, strategy, market, monkeypatch, change_both):
    monkeypatch.setenv(SWITCH, "1")
    for phase in ("before", "after"):
        job = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill="open"))
        assert job.config["slippage_rate"] == .0005
        if phase == "after":
            final = run_next(env, market)
            assert final.status == "succeeded" and env.wb.verified_files(final, env.runs)
        changed = dict(job.config, jq_compat=True)
        if change_both:
            changed["slippage_rate"] = .00123
        with env.wb._connect() as db:
            db.execute("UPDATE backtest_jobs SET config_json=? WHERE id=?", (json.dumps(changed), job.id))
        if phase == "before":
            failed = run_next(env, market)
            assert failed.status == "failed" and "滑点" in failed.error
        else:
            assert env.wb.verified_files(final, env.runs) == {}
            assert env.wb.verified_files(env.wb.job(job.id), env.runs) == {}


@pytest.mark.parametrize("params", [{"slippage_version": "strategy"}, {"slippage_rate": 3},
                                    {"slippage_version": VERSION, "slippage_rate": .0005}])
def test_cli_parameter_names_cannot_select_a_model(tmp_path, params):
    from qsys.backtest.artifacts import write_run
    from qsys.webapp.queries.backtest_runs import BacktestRuns
    from tests.backtest.test_artifacts import D, FakeResult

    run = write_run(FakeResult(), tmp_path / "cli", strategy="OldCLI", start=D[0], end=D[1],
                    initial_cash=100., config=params)
    with (run / "run_status.csv").open() as f:
        status, = csv.DictReader(f)
    assert "slippage_version" not in status and "slippage_rate" not in status
    # 旧 CLI 平铺配置的读取契约还保留这四个运行字段，核对整个映射。
    assert BacktestRuns(tmp_path).run(run.name).params == {
        "run_id": "abc123", "start": str(D[0]), "end": str(D[1]), "initial_cash": 100., **params,
    }
    # 模拟与旧工作台一样，params 已隔离保存，但同名参数也平铺在顶层。
    run = write_run(FakeResult(), tmp_path / "historical", strategy="OldWeb", start=D[0], end=D[1],
                    initial_cash=100., config={**params, "params": params, "source": "web"})
    assert BacktestRuns(tmp_path).run(run.name).params == params
