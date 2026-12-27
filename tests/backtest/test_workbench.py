"""回测工作台持久化与单 worker 队列。"""

from __future__ import annotations

import pytest

from qsys.backtest.workbench import BacktestQueue, WorkbenchStore

SOURCE = '''
from qsys.strategy.base import Strategy
PARAMETERS = {"window": {"type": "int", "default": 20, "min": 2}}
class Demo(Strategy):
    pass
'''


@pytest.fixture
def store(tmp_path):
    return WorkbenchStore(tmp_path / "workbench" / "jobs.sqlite3")


def test_draft_and_immutable_run_version_are_separate(store):
    strategy = store.create_strategy("demo", SOURCE)
    first = store.enqueue(strategy.id, {
        "start": "2024-01-01",
        "end": "2024-01-31",
        "cash": 100_000,
        "params": {"window": 20},
    })
    old_source = store.source_for_job(first.id)
    store.save_strategy(
        strategy.id,
        "demo",
        SOURCE.replace("pass", "def on_bar(self, ctx, bars): pass"),
    )
    assert store.source_for_job(first.id) == old_source
    assert len(store.versions(strategy.id)) == 1


def test_queue_claim_is_fifo_and_only_claims_once(store):
    strategy = store.create_strategy("demo", SOURCE)
    first = store.enqueue(strategy.id, {"start": "2024-01-01"})
    store.enqueue(strategy.id, {"start": "2024-02-01"})
    assert store.claim_next().id == first.id
    assert store.claim_next() is None
    store.finish(first.id, "succeeded")
    assert store.claim_next().config["start"] == "2024-02-01"
    assert store.claim_next() is None


def test_progress_finish_cancel_and_restart_recovery(store):
    strategy = store.create_strategy("demo", SOURCE)
    running = store.enqueue(strategy.id, {})
    store.claim_next()
    store.progress(running.id, 3, 10, "2024-01-03")
    assert store.job(running.id).percent == 30
    store.recover_interrupted()
    assert store.job(running.id).status == "interrupted"
    queued = store.enqueue(strategy.id, {})
    assert store.cancel(queued.id)
    assert store.job(queued.id).status == "cancelled"


def test_dedicated_queue_recovers_before_serving(store, tmp_path, monkeypatch):
    queue = BacktestQueue(store, tmp_path / "warehouse", tmp_path / "runs")
    events = []
    monkeypatch.setattr(store, "recover_interrupted", lambda: events.append("recover"))
    monkeypatch.setattr(queue, "_loop", lambda: events.append("loop"))

    queue.serve_forever()

    assert events == ["recover", "loop"]


@pytest.mark.parametrize("mode", ["open", "continuous", "continuous_0932"])
def test_queue_rejects_managed_kpl_before_loading_strategy(store, tmp_path, monkeypatch, mode):
    import uuid

    monkeypatch.setenv("QSYS_MARKET_DATA_FACADE", "canonical")
    ident = uuid.UUID("8d52c51793404369b1ca708ac2bb5d57")
    with monkeypatch.context() as patch:
        patch.setattr(uuid, "uuid4", lambda: ident)
        strategy = store.create_strategy("已更名", "raise RuntimeError('不应加载策略')")
    job = store.enqueue(strategy.id, {
        "start": "2026-12-22", "end": "2026-12-25", "cash": 100_000, "entry_fill": mode,
    })
    store.save_strategy(strategy.id, "另一个名称", SOURCE)
    queue = BacktestQueue(store, tmp_path / "warehouse", tmp_path / "runs")
    queue._run(store.claim_next())

    result = store.job(job.id)
    assert result.status == "failed"
    assert "KPL 历史回测尚未接入" in result.error
    assert result.error in store.job_log(job.id)
    assert result.progress == 0
    assert not (store.path.parent / "jobs" / job.id / "strategy.py").exists()
    assert not queue.runs.exists() or not list(queue.runs.iterdir())


def test_worker_does_not_block_unrelated_strategy_with_kpl_name(store, tmp_path, monkeypatch):
    import sys

    from qsys.backtest import worker

    strategy = store.create_strategy("kpl_auction_resonance", SOURCE)
    job = store.enqueue(strategy.id, {"start": "2026-12-22", "end": "2026-12-25", "cash": 100_000})
    store.claim_next()
    monkeypatch.setattr(sys, "argv", [
        "worker", "--db", str(store.path), "--job", job.id, "--warehouse", str(tmp_path),
        "--runs", str(tmp_path / "runs"), "--queue",
    ])

    def run(strategy_file, **kwargs):
        assert strategy_file.read_text(encoding="utf-8") == SOURCE
        kwargs["progress"](1, 1, "2026-12-22")

    monkeypatch.setattr(worker, "execute_backtest", run)
    assert worker.main() == 0
    assert store.job(job.id).progress == 1


def test_worker_rejects_mismatched_frozen_version(store, tmp_path):
    strategy = store.create_strategy("demo", SOURCE)
    job = store.enqueue(strategy.id, {})
    with store._connect() as con:
        con.execute("UPDATE strategy_versions SET source=? WHERE id=?", ("pass", job.version_id))
    queue = BacktestQueue(store, tmp_path / "warehouse", tmp_path / "runs")
    queue._run(store.claim_next())

    result = store.job(job.id)
    assert result.status == "failed"
    assert "策略版本不一致" in result.error
    assert not (store.path.parent / "jobs" / job.id / "strategy.py").exists()


def test_direct_worker_rejects_linked_job_log(store, tmp_path, monkeypatch):
    import sys

    from qsys.backtest import worker

    job = store.enqueue(store.create_strategy("demo", SOURCE).id, {})
    store.claim_next()
    workspace = store.path.parent / "jobs" / job.id
    workspace.mkdir(parents=True)
    target = tmp_path / "existing.log"
    target.write_text("原始内容", encoding="utf-8")
    (workspace / "run.log").symlink_to(target)
    monkeypatch.setattr(sys, "argv", [
        "worker", "--db", str(store.path), "--job", job.id, "--warehouse", str(tmp_path),
        "--runs", str(tmp_path / "runs"),
    ])
    assert worker.main() == 2
    assert target.read_text(encoding="utf-8") == "原始内容"
    assert not (workspace / "strategy.py").exists()
