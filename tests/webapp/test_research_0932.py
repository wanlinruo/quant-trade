"""09:32 工作台从入队、父进程发布到 Web 读取和模拟开户的边界。"""
from datetime import date, datetime
import json
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import polars as pl
import pyarrow.parquet as pq
import pytest

from qsys.backtest.modes import COMPLETED, MODEL_0932, PREFIX, RESEARCH
from qsys.backtest.runner import execute_backtest
from qsys.backtest.workbench import BacktestQueue
from qsys.core.calendar import AShareCalendar
from qsys.data import schema
from qsys.webapp.queries import research
from qsys.webapp.routes.research import research_router
from tests.webapp.test_webapp_research import SOURCE, env, publish_report  # noqa: F401

DAY = date(2026, 11, 19)
BASE = "/api/app/backtests"
CONFIG = dict(start=str(DAY), end=str(DAY), cash=100000., entry_fill=RESEARCH)


@pytest.fixture
def market(warehouse, monkeypatch):
    monkeypatch.setenv("QSYS_MARKET_DATA_FACADE", "canonical")
    regime = warehouse.root / "market_regime_daily/year=2026/part.parquet"
    regime.parent.mkdir(parents=True)
    row = {f.name: [DAY if f.name == "dt" else 0] for f in schema.MARKET_REGIME}
    pq.write_table(pl.DataFrame(row).to_arrow().cast(schema.MARKET_REGIME), regime)
    part = warehouse.root / "bar_minute_1m/year=2026/date=20261119/part.parquet"
    part.parent.mkdir(parents=True)
    ts = datetime(2026, 11, 19, 9, 32)
    df = pl.DataFrame([dict(symbol="000001.SZ", ts=ts, open=10., high=11., low=9.,
                            close=10., volume=20., amount=20000., source="qmt", visible_at=ts)])
    pq.write_table(df.to_arrow().cast(schema.BAR_MINUTE_1M), part)
    return warehouse.root


def test_post_gates_and_default(env, monkeypatch):
    monkeypatch.delenv("QSYS_WORKBENCH_RESEARCH_0932", raising=False)
    monkeypatch.delenv("QSYS_MARKET_DATA_FACADE", raising=False)
    s = env.wb.create_strategy("test", SOURCE)
    app = FastAPI()
    app.include_router(research_router(research.ResearchQuery(
        workbench=env.wb, minute_coverage=lambda: ((DAY, DAY), AShareCalendar([DAY]), {DAY}))))
    c = TestClient(app)
    body = dict(CONFIG, strategy_id=s.id, params={"window": 20})
    for mode in (RESEARCH, "", None, "custom"):
        assert c.post(BASE, json=dict(body, entry_fill=mode)).status_code == 422
    monkeypatch.setenv("QSYS_WORKBENCH_RESEARCH_0932", "1")
    assert c.post(BASE, json=body).status_code == 503
    assert not env.wb.jobs()
    monkeypatch.setenv("QSYS_MARKET_DATA_FACADE", "canonical")
    for mode in (RESEARCH, "continuous"):
        if mode == "continuous":
            del body["entry_fill"]
        job = env.wb.job(c.post(BASE, json=body).json()["id"])
        assert job.config["entry_fill"] == mode


@pytest.mark.parametrize("mode", ["continuous", RESEARCH])
@pytest.mark.parametrize("at", ["time(9,30)", "time(9,30,0,1)", "time(9,30,30)", "time(9,31,30)"])
def test_actual_schedule_time_guard(market, tmp_path, mode, at):
    path = tmp_path / "demo.py"
    path.write_text(f"""
from datetime import time
from qsys.strategy.base import Strategy

class Demo(Strategy):
    def on_init(self, ctx):
        ctx.schedule.auction({at})
""")
    def run():
        return execute_backtest(path, start=DAY, end=DAY, cash=100000., warehouse=market,
                                out_dir=tmp_path / "out", workbench=True, entry_fill=mode)
    if at == "time(9,30)":
        assert (run() / "run_status.csv").is_file()
    else:
        with pytest.raises(ValueError, match="09:30"):
            run()


def test_real_queue_and_download_guard(env, market, monkeypatch):
    strategy = env.wb.create_strategy("sample", SOURCE.replace('PARAMETERS', 'UNUSED'))
    args = dict(entry_fill="open", source="cli", params=42, model="fake", cost_model="fake",
                entry_fill_mode="open", continuous_execution="fake", jq_compat=True)
    job = env.wb.enqueue(strategy.id, dict(CONFIG, params=args))
    queue = BacktestQueue(env.wb, market, env.runs)
    queue._run(env.wb.claim_next())
    final = env.wb.job(job.id)
    assert final.status == COMPLETED, final.error
    run = env.runs / final.run_name
    cfg = json.loads((run / "config.json").read_bytes())
    assert cfg["source"] == "web" and cfg["params"] == args and cfg["jq_compat"] is False
    assert cfg["continuous_execution"]["model"] == MODEL_0932
    assert cfg["entry_fill_mode"] == RESEARCH and cfg["cost_model"] != "fake"
    with zipfile.ZipFile(run / (run.name + ".zip")) as archive:
        assert archive.read("continuous_orders.json") == b"[]"
    client = env.client()
    monkeypatch.setattr(research, "JOB_SCAN", 0)
    publish_report(env.runs, PREFIX + "r32-" + "0"*16)
    rows = client.get(BASE).json()["rows"]
    assert [(r["id"], r["status"], r["has_report"]) for r in rows] == [(job.id, COMPLETED, True)]
    for name in (job.id, run.name):
        report = client.get(f"{BASE}/{name}").json()
        assert report["summary"]["execution_model"] == MODEL_0932
        download = client.get(f"{BASE}/{name}/files/orders.csv")
        assert download.status_code == 200 and "research0932-orders" in download.headers["content-disposition"]
    monkeypatch.setattr(research, "JOB_SCAN", 500)
    for status in ("succeeded", "running", "cancelled", COMPLETED):
        with env.wb._connect() as con:
            con.execute("UPDATE backtest_jobs SET status=? WHERE id=?", (status, job.id))
        if status == COMPLETED:
            (run / "continuous_orders.json").write_text("[{}]")
        detail = client.get(f"/api/app/strategies/{strategy.id}").json()
        assert not detail["latest_backtest"] and detail["latest_backtest_nav"] == []
        assert not detail["backtests"][0]["has_report"]
        for name in (job.id, run.name):
            assert not client.get(f"{BASE}/{name}").json()["report"]
            assert client.get(f"{BASE}/{name}/files/orders.csv").status_code == 404


@pytest.mark.parametrize("failure", ["disk", "cancel", "conflict", "interrupt", "tamper"])
def test_publish_failure_never_serves_partial_results(env, market, monkeypatch, failure):
    from qsys.backtest.research_report import pending

    strategy = env.wb.create_strategy("sample", SOURCE)
    job = env.wb.enqueue(strategy.id, CONFIG)
    queue = BacktestQueue(env.wb, market, env.runs)
    target = env.runs / (PREFIX + job.id)
    if failure == "conflict":
        target.mkdir()
        (target / "marker").write_text("existing")
    publish = queue._publish_log
    def fail(current, log, *, run):
        assert current.status == "running"
        assert run == pending(env.runs, job.id)
        if failure == "disk":
            raise OSError("disk full")
        publish(current, log, run=run)
        if failure == "cancel":
            assert env.wb.cancel(job.id)
        elif failure == "interrupt":
            env.wb.recover_interrupted()
        elif failure == "tamper":
            (run / "strategy.py").write_text("pass")

    monkeypatch.setattr(queue, "_publish_log", fail)
    queue._run(env.wb.claim_next())
    final = env.wb.job(job.id)
    assert final.status == {"cancel": "cancelled", "interrupt": "interrupted"}.get(failure, "failed")
    assert not final.run_name
    assert (pending(env.runs, job.id) / "config.json").is_file()
    if failure == "conflict":
        assert (target / "marker").read_text() == "existing"
    else:
        assert not target.exists()
    c = env.client()
    assert not c.get(BASE).json()["rows"][0]["has_report"]
    assert c.get(f"{BASE}/{target.name}/files/config.json").status_code == 404
    following = env.wb.enqueue(strategy.id, CONFIG)
    assert env.wb.claim_next().id == following.id


@pytest.mark.parametrize("raw", ["{", "[]", '{"entry_fill":null}', '{"entry_fill":"x"}',
                                '{"entry_fill":"continuous_0932"}', '{"research_only":true}'])
def test_persisted_bad_config_blocks_eligibility(env, raw):
    strategy = env.wb.create_strategy("demo", SOURCE)
    job = env.wb.enqueue(strategy.id, {})
    env.wb.claim_next()
    with env.wb._connect() as con:
        con.execute("UPDATE backtest_jobs SET config_json=? WHERE id=?", (raw, job.id))
    with pytest.raises(ValueError):
        env.wb.finish(job.id, "succeeded")
    with pytest.raises(ValueError):
        env.wb.finish(job.id, COMPLETED)
    with env.wb._connect() as con:
        con.execute("UPDATE backtest_jobs SET status='succeeded' WHERE id=?", (job.id,))
    with pytest.raises(LookupError):
        env.paper.create(job.id, "bad", 100000., DAY)
    assert not env.paper.accounts()
    assert env.client().get(BASE).json()["rows"][0]["status"] == "invalid_report"


@pytest.mark.parametrize("case", ["valid", "drop", "price", "extra", "timeout", "ordinary_disk"])
def test_split_receipt_and_publication_deadline(env, warehouse, market, monkeypatch, case):
    from qsys.backtest import workbench
    from types import SimpleNamespace

    source = """
from qsys.strategy.base import Strategy
from qsys.core.types import Symbol
from qsys.core.trading import Side

class Split(Strategy):
    def on_init(self, ctx):
        ctx.schedule.auction("09:25:10")

    def on_auction(self, ctx):
        for _ in range(2):
            ctx.order.submit(Symbol.parse("000001.SZ"), Side.BUY, 100)
"""
    row = dict(symbol="000001.SZ", dt=DAY, pre_close=10., open=10., high=11., low=9.,
               close=10., volume=1000., amount=1000000., limit_up=11., limit_down=9.)
    for name in ("bar_daily", "price_limit_daily"):
        columns = getattr(schema, name.upper())
        warehouse.write(name, pl.DataFrame([row]).select(columns.names).to_arrow().cast(columns),
                        year=DAY.year)

    strategy = env.wb.create_strategy("split", source)
    params = {"out_of_sample": True, "sample_split": "test", "oos_period": "fake"}
    mode = "continuous" if case == "ordinary_disk" else RESEARCH
    job = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill=mode, params=params))
    queue = BacktestQueue(env.wb, market, env.runs, timeout_seconds=60)
    publish = queue._publish_log
    clock = SimpleNamespace(monotonic=lambda: 0.)
    monkeypatch.setattr(workbench, "time", clock)
    captured = []

    def modify(current, log, *, run):
        if case == "ordinary_disk":
            raise OSError("ordinary disk full")
        path = run / "continuous_orders.json"
        orders = json.loads(path.read_bytes())
        captured.extend(orders)
        if case == "drop":
            path.write_text(json.dumps(orders[:1]))
        elif case == "price":
            orders[0]["fill_price"] = 1.
            path.write_text(json.dumps(orders))
        elif case == "extra":
            (run / "extra.db").write_text("not a report")
        publish(current, log, run=run)
        if case == "timeout":
            clock.monotonic = lambda: 61.

    monkeypatch.setattr(queue, "_publish_log", modify)
    queue._run(env.wb.claim_next())
    final = env.wb.job(job.id)
    if case != "ordinary_disk":
        assert [r["fill_qty"] for r in captured] == [100, 0], final.error
    if case == "valid":
        assert final.status == COMPLETED, final.error
        detail = env.client().get(f"{BASE}/{job.id}").json()["summary"]
        assert not detail["out_of_sample"] and detail["params"] == params
    else:
        assert final.status == "failed" and not final.run_name
        assert {"price": "原始输出", "drop": "原始输出", "extra": "未授权",
                "timeout": "超过", "ordinary_disk": "ordinary disk full"}[case] in final.error
        assert env.client().get(f"{BASE}/{job.id}/files/orders.csv").status_code == 404


@pytest.mark.parametrize("change", ["delete", "empty", "truncate", "replace", "valid"])
def test_ordinary_queue_requires_engine_trace_even_with_no_orders(env, market, monkeypatch, change):
    strategy = env.wb.create_strategy("ordinary", SOURCE)
    job = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill="continuous"))
    queue = BacktestQueue(env.wb, market, env.runs)
    publish = queue._publish_log

    def modify(current, log, *, run):
        trace = run / "continuous_orders.json"
        if change == "delete":
            trace.unlink()
        elif change != "valid":
            trace.write_text({"empty": "", "truncate": "[", "replace": "[{}]"}[change])
        publish(current, log, run=run)

    monkeypatch.setattr(queue, "_publish_log", modify)
    queue._run(env.wb.claim_next())
    final = env.wb.job(job.id)
    if change == "valid":
        assert final.status == "succeeded", final.error
        assert (env.runs / final.run_name / "continuous_orders.json").read_bytes() == b"[]"
    else:
        assert final.status == "failed" and final.error
        with pytest.raises(LookupError):
            env.paper.create(job.id, "bad", 100000., DAY)
        assert env.client().get(f"{BASE}/{job.id}/files/orders.csv").status_code == 404


def test_download_rechecks_the_response_bytes(env, market, monkeypatch):
    job = env.wb.enqueue(env.wb.create_strategy("demo", SOURCE).id, CONFIG)
    BacktestQueue(env.wb, market, env.runs)._run(env.wb.claim_next())
    final = env.wb.job(job.id)
    assert final.status == COMPLETED
    download = research.controlled_file
    called = []

    def replace(root, filename, **kwargs):
        path = root / filename
        data = path.read_bytes()
        called.append(filename)
        try:
            path.write_bytes(b"X" * len(data))
            return download(root, filename, **kwargs)
        finally:
            path.write_bytes(data)

    monkeypatch.setattr(research, "controlled_file", replace)
    for name in ("orders.csv", final.run_name + ".zip"):
        assert env.client().get(f"{BASE}/{job.id}/files/{name}").status_code == 404
    assert called == ["orders.csv", final.run_name + ".zip"]


@pytest.mark.parametrize("when", ["lock", "after"])
def test_ordinary_seal_rechecked_before_commit_and_consumption(env, market, monkeypatch, when):
    from qsys.backtest import research_report
    from qsys.paper.store import PaperStore

    strategy = env.wb.create_strategy("demo", SOURCE)
    job = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill="continuous"))
    queue = BacktestQueue(env.wb, market, env.runs)
    seal = research_report.seal
    trace = env.runs / job.id / "continuous_orders.json"

    def remove_after_first_read(*args):
        output = seal(*args)
        if when == "lock":
            trace.unlink(missing_ok=True)
        return output

    monkeypatch.setattr(research_report, "seal", remove_after_first_read)
    queue._run(env.wb.claim_next())
    c = env.client()
    if when == "lock":
        assert env.wb.job(job.id).status == "failed"
    else:
        assert env.wb.job(job.id).status == "succeeded"
        monkeypatch.setattr(research, "JOB_SCAN", 0)
        url = f"/api/app/strategies/{strategy.id}"
        before = c.get(url).json()
        assert before["stage"] == "backtest" and before["latest_backtest"]["id"] == job.id
        trace.write_text("[{}]")
        after = c.get(url).json()
        assert after["stage"] == "draft" and not after["latest_backtest"]
    paper = PaperStore(env.wb.path, runs=env.runs)
    try:
        with pytest.raises(LookupError):
            paper.create(job.id, "bad", 100000., DAY)
        assert not paper.accounts()
    finally:
        paper.close()
    assert c.get(f"{BASE}/{job.id}/files/config.json").status_code == 404


def test_verified_detail_binds_csv_bytes_and_preserves_crlf(env, market, monkeypatch):
    from qsys.webapp.queries.backtest_runs import BacktestRuns

    source = SOURCE.replace("\n", "\r\n")
    job = env.wb.enqueue(env.wb.create_strategy("demo", source).id, CONFIG)
    BacktestQueue(env.wb, market, env.runs)._run(env.wb.claim_next())
    final = env.wb.job(job.id)
    assert final.status == COMPLETED, final.error
    assert (env.runs / final.run_name / "strategy.py").read_bytes() == source.encode()
    content = BacktestRuns._content
    called = []

    def replace(self, path):
        if self.manifest and path.name == "fills.csv":
            path.write_bytes(b"qty\n999999\n")
            called.append(path.name)
        return content(self, path)

    monkeypatch.setattr(BacktestRuns, "_content", replace)
    assert env.client().get(f"{BASE}/{job.id}").status_code == 404
    assert called == ["fills.csv"]


def test_new_ordinary_account_and_existing_account_after_damage(env, market):
    from qsys.paper.store import PaperStore

    job = env.wb.enqueue(env.wb.create_strategy("demo", SOURCE).id, dict(CONFIG, entry_fill="open"))
    BacktestQueue(env.wb, market, env.runs)._run(env.wb.claim_next())
    trace = env.runs / job.id / "orders.csv"
    approved = PaperStore(env.wb.path, runs=env.runs)
    try:
        account = approved.create(job.id, "ok", 100000., DAY)
        assert account.backtest_id == job.id
        trace.write_text("[{}]")
        assert approved.account(account.id).backtest_id == job.id
    finally:
        approved.close()


def test_standalone_worker_seals_new_continuous_job(env, market, monkeypatch):
    import sys
    from qsys.backtest import worker

    job = env.wb.enqueue(env.wb.create_strategy("direct", SOURCE).id, dict(CONFIG, entry_fill="continuous"))
    env.wb.claim_next()
    monkeypatch.setattr(sys, "argv", ["worker", "--db", str(env.wb.path), "--job", job.id,
                                     "--warehouse", str(market), "--runs", str(env.runs)])
    assert worker.main() == 0
    final = env.wb.job(job.id)
    assert final.status == "succeeded"
    assert env.wb.verified_files(final, env.runs)["continuous_orders.json"][0] == 2
    (env.runs / final.run_name / "continuous_orders.json").unlink()
    assert env.wb.verified_files(final, env.runs) == {}
    assert env.client().get(BASE).json()["rows"][0]["status"] == "invalid_report"


def test_standalone_research_worker_fails_without_blocking_queue(env, market, monkeypatch):
    import sys
    from qsys.backtest import worker

    strategy = env.wb.create_strategy("queued only", SOURCE)
    job = env.wb.enqueue(strategy.id, CONFIG)
    env.wb.claim_next()
    monkeypatch.setattr(sys, "argv", ["worker", "--db", str(env.wb.path), "--job", job.id,
                                     "--warehouse", str(market), "--runs", str(env.runs)])
    assert worker.main() == 1
    final = env.wb.job(job.id)
    assert final.status == "failed" and "队列" in final.error
    assert not final.run_name and not list(env.runs.iterdir())
    following = env.wb.enqueue(strategy.id, dict(CONFIG, entry_fill="open"))
    assert env.wb.claim_next().id == following.id
