"""工作台延后入场必须保留可见性、限量和研究身份。"""
from datetime import date, datetime, time, timedelta
import json
import zipfile

import polars as pl
import pytest

from qsys.backtest.coverage import inspect_backtest_minute_requirement
from qsys.backtest.entry_fill import MinuteBar
from qsys.backtest.runner import ENTRY_FILL_MODES, entry_fill_rule
from qsys.backtest.workbench import WorkbenchStore, BacktestQueue
from qsys.core.types import Symbol
from qsys.data.query import WarehouseQuery
from qsys.paper.store import PaperStore

DAY = date(2025, 1, 8)
AT = datetime.combine(DAY, time(9, 32))
SYM = Symbol.parse("002484.SZ")
MODE = "continuous_0932"
ROW = dict(symbol=str(SYM), ts=AT-timedelta(minutes=1), visible_at=AT, source="paid",
           open=19.32, high=19.6, low=19.18, close=19.57, volume=87987.25, amount=170036060.)


def test_workbench_preflight_does_not_expand_shared_entry_modes():
    req = inspect_backtest_minute_requirement("pass", entry_fill=MODE)
    assert req.requires_minute and "09:32" in req.reason_label()
    assert MODE not in ENTRY_FILL_MODES
    with pytest.raises(ValueError):
        entry_fill_rule(MODE)


def read(warehouse, *rows):
    from qsys.backtest.continuous import ResearchEvidence
    part = warehouse.root / "bar_minute_1m/year=2025/date=20250108/part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows, schema_overrides={"ts": pl.Datetime("us")}).write_parquet(part)
    ev = ResearchEvidence(warehouse.root, "version", {}, False)
    return ev.load(WarehouseQuery(warehouse), DAY, AT.time(), [SYM]), ev.identity()


@pytest.mark.parametrize("source", ["qmt", "joinquant", "paid"])
def test_one_visible_row_only(warehouse, source):
    row = dict(ROW, source=source, ts=ROW["ts"] if source=="paid" else AT)
    future = dict(row, source="unknown", ts=AT, visible_at=AT+timedelta(minutes=1), volume=-1.)
    got, identity = read(warehouse, row, future)
    assert got == {SYM: MinuteBar(19.32, 19.18, 87987.25, source)}
    assert read(warehouse, row)[1] == identity
    assert read(warehouse, future)[0] == {}
    assert read(warehouse, future)[1] != identity
    assert read(warehouse, dict(row, volume=0., amount=0.))[0][SYM].volume == 0


@pytest.mark.parametrize("patch", [
    {"ts": None}, {"ts": AT+timedelta(days=1)}, {"ts": AT+timedelta(minutes=1)},
    {"ts": AT}, {"source": "other"}, {"source": None}, {"open": float("nan")},
    {"high": 1.}, {"amount": 0.}, {"volume": -1.}, {"low": None},
])
def test_visible_bad_row_cannot_disappear(warehouse, patch):
    bad = dict(ROW, **patch)
    for rows in [(bad,), (ROW, bad)]:
        with pytest.raises(ValueError, match="09:32.*002484.SZ"):
            read(warehouse, *rows)


def test_research_is_not_a_success_even_with_forged_status(tmp_path):
    db = tmp_path / "workbench.sqlite3"
    store = WorkbenchStore(db)
    strategy = store.create_strategy("test", "pass")
    job = store.enqueue(strategy.id, {"entry_fill": MODE})
    assert store.claim_next().id == job.id
    with pytest.raises(ValueError):
        store.finish(job.id, "succeeded")
    with store._connect() as con:
        con.execute("UPDATE backtest_jobs SET status='succeeded' WHERE id=?", (job.id,))
    paper = PaperStore(db)
    try:
        with pytest.raises(LookupError):
            paper.create(job.id, "bad", 10000., DAY)
        assert paper.accounts() == []
    finally:
        paper.close()


def test_queue_repack_keeps_trace_and_rejects_links(tmp_path):
    store = WorkbenchStore(tmp_path / "test.db")
    queue = BacktestQueue(store, tmp_path / "empty", tmp_path / "runs")
    job = store.enqueue(store.create_strategy("demo", "pass").id, {})
    store.claim_next()
    store.finish(job.id, "succeeded", run_name=job.id)
    job = store.job(job.id)
    run = queue.runs / job.id
    run.mkdir(parents=True)
    log = tmp_path / "job.log"
    log.write_text("test")
    trace = run / "continuous_orders.json"
    trace.write_text(json.dumps([]))
    queue._publish_log(job, log)
    with zipfile.ZipFile(run/(job.id+".zip")) as archive:
        assert archive.read(trace.name) == trace.read_bytes()
    (run/"unsafe.csv").symlink_to(log)
    with pytest.raises(ValueError):
        queue._publish_log(job, log)


@pytest.mark.parametrize("mode", ["continuous", MODE])
def test_worker_requires_explicit_canonical_and_rejects_injection(tmp_path, monkeypatch, mode):
    from qsys.backtest.runner import execute_backtest
    kwargs = dict(start=DAY, end=DAY, cash=10., entry_fill=mode, workbench=True,
                  out_dir=tmp_path / "run", warehouse=tmp_path)
    monkeypatch.delenv("QSYS_MARKET_DATA_FACADE", raising=False)
    with pytest.raises(ValueError, match="canonical"):
        execute_backtest(tmp_path / "absent.py", **kwargs)
    monkeypatch.setenv("QSYS_MARKET_DATA_FACADE", "canonical")
    with pytest.raises(ValueError, match="注入"):
        execute_backtest(tmp_path / "absent.py", entry_minutes=lambda *_: {}, **kwargs)


@pytest.mark.parametrize("source", ["qmt", "joinquant", "paid"])
def test_0932_shared_cap_callback_and_reset(source):
    from qsys.backtest.engine import BacktestEngine
    from qsys.backtest.entry_fill import EntryFill, EntryFillMode
    from qsys.backtest.fees import ZeroFeeModel
    from qsys.backtest.slippage import NoSlippage
    from qsys.core.calendar import AShareCalendar
    from qsys.core.trading import Side
    from qsys.markets.ashare import ashare_pipeline
    from qsys.strategy.base import Strategy
    from tests.backtest.test_intraday_checkpoints import LIMITS, SESSIONS, SYMBOL, StubFeed

    stock = Symbol.parse(SYMBOL)
    history = []

    class Orders(Strategy):
        def on_init(self, ctx):
            ctx.schedule.auction("09:25:10")
            ctx.schedule.checkpoint("09:30", "09:31", "09:32", "09:33")

        def on_session_start(self, ctx):
            ctx.order.submit(stock, Side.BUY, 100)

        def on_auction(self, ctx):
            for _ in range(2):
                ctx.order.submit(stock, Side.BUY, 200)

        def on_checkpoint(self, ctx, at):
            history.append(ctx.portfolio.position(stock).total_qty)
            if at == time(9, 32):
                ctx.order.submit(stock, Side.BUY, 100)

        def on_fill(self, ctx, fill):
            if fill.qty == 200:
                ctx.order.submit(stock, Side.BUY, 100)

    def simulate(lots, cumulative):
        return BacktestEngine(
            Orders(), feed=StubFeed(), calendar=AShareCalendar(SESSIONS), universe=[stock],
            initial_cash=100000., pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
            slippage=NoSlippage(), price_limits=LIMITS, opening_volume=lambda *_: {stock: 20},
            intraday=lambda d, t, syms: {stock: (10., {30: 20, 31: 20, 32: cumulative, 33: 100}[t.minute])},
            entry_fill=EntryFill(EntryFillMode.CONTINUOUS, minute_at=time(9, 32)),
            entry_minutes=lambda *_: {stock: MinuteBar(10., 10., lots, source)},
        ).run(SESSIONS[0], SESSIONS[1])

    # 79.99 手的上限为 399 股，量帽与整手限制分别留拒单记录。
    fractional = simulate(79.99, 99)
    assert [r.qty for r in fractional.rejects] == [1, 99, 5, 95] * 2
    assert [f.qty for f in fractional.fills] == [100, 200, 100, 100] * 2
    assert history == [100, 100, 400, 400, 600, 600, 900, 900]
    history.clear()
    result = simulate(60.01, 80)
    assert history == [100, 100, 400, 400, 600, 600, 900, 900]
    assert [(f.filled_at.minute, f.qty) for f in result.fills] == [
        (30, 100), (32, 200), (32, 100), (33, 100)] * 2
    assert [r.qty for r in result.rejects] == [100, 100] * 2


@pytest.mark.parametrize("action,expected", [
    ("cancel", "cancelled"), ("stop", "interrupted"), ("timeout", "failed"),
])
def test_parent_terminates_and_reaps_stalled_child(tmp_path, monkeypatch, action, expected):
    import subprocess
    store = WorkbenchStore(tmp_path / "test.db")
    queue = BacktestQueue(store, tmp_path, tmp_path / "runs", timeout_seconds=0 if action == "timeout" else 5)
    job = store.enqueue(store.create_strategy("demo", "pass").id, {"entry_fill": MODE})
    calls = []

    class Stuck:
        pid = 100

        def __init__(self, *args, **kwargs):
            if action == "cancel":
                store.cancel(job.id)
            if action == "stop":
                queue.stop()

        def terminate(self):
            calls.append("terminate")

        def poll(self):
            return None

        def kill(self):
            calls.append("kill")

        def wait(self, timeout):
            calls.append("wait")
            if "kill" not in calls:
                raise subprocess.TimeoutExpired("worker", timeout)
            return -9

    monkeypatch.setattr(subprocess, "Popen", Stuck)
    queue._run(store.claim_next())
    assert calls == ["terminate", "wait", "kill", "wait"]
    assert store.job(job.id).status == expected
    assert not store.job(job.id).run_name
