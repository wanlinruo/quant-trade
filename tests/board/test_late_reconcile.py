"""#881 对真实 Parquet 和盘后 SQLite 的补跑验证。"""
import fcntl
import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest

from qsys.data.board import late_reconcile as late
from qsys.data.board.collector_cli import Collector
from qsys.data.board.store import BoardStore
from qsys.data.query import WarehouseQuery
from tests.board.test_reconcile_evidence import (
    DAY, LIST, RECORDED, START, U, arguments, encode, path, record, write,
)

NOW = START + timedelta(minutes=21)
RETRY = START + timedelta(minutes=13)


def receipt(root, start, rows=LIST, *, legacy=False):
    run = record(start, rows)
    base = root / "service-runs"
    target = (base if legacy else base / "tushare-sync") / path(run)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(encode(run))
    return target


@pytest.fixture
def case(tmp_path, warehouse):
    args = arguments(tmp_path, warehouse)
    receipt(tmp_path, START, legacy=True)
    receipt(tmp_path, RETRY)
    query = WarehouseQuery(warehouse)
    with closing(query._con):
        yield args["board_path"], args["lock"], query


def refresh(case, now=NOW):
    return late.refresh(*case, now, lambda: now)


def state(case):
    with closing(sqlite3.connect(case[0])) as con:
        return [con.execute("SELECT * FROM " + table).fetchall()
                for table in ("day_meta", "mismatches", "board", "events")]


def test_step_reconciles_identical_data_once_and_survives_restart(case, tmp_path, monkeypatch):
    before = state(case)
    def collector():
        c = Collector(BoardStore(tmp_path), case[2], None, None, "unused",
                      lock=case[1], clock=lambda: NOW)
        monkeypatch.setattr(c, "sessions", lambda day: [DAY])
        return c

    c = collector()
    c.step()
    assert c.status["recheck"] == "updated"
    assert c.next_refresh == NOW + timedelta(minutes=1)
    assert state(case)[1:] == before[1:]
    assert c.store.reconciled(DAY)
    with closing(sqlite3.connect(case[0])) as con:
        row, = con.execute("SELECT previous_at,previous_rows,run_id,receipts,replaced_at FROM reconcile_history")
        assert row[0] == RECORDED.isoformat()
        assert json.loads(row[1]) == [list(r[1:]) for r in before[1]]
        assert row[2] == record(RETRY)["run_id"] and len(json.loads(row[3])) == 2
        assert row[4] == NOW.isoformat()
    old = case[0].read_bytes()
    restarted = collector()
    restarted.step()
    assert restarted.status["recheck"] == "covered"
    assert old == case[0].read_bytes()


def test_changed_mismatch_and_lost_receipt(case, warehouse, tmp_path):
    rows = [(U, "U", 1, 2, "92500"), LIST[1]]
    write(warehouse, rows)
    prior = receipt(tmp_path, RETRY, rows)
    before = state(case)
    assert refresh(case) == "updated"
    after = state(case)
    assert after[2:] == before[2:]
    assert (DAY.isoformat(), U, "open_times", "0", "2") in after[1]
    receipt(tmp_path, NOW + timedelta(minutes=1), rows)
    prior.unlink()
    with pytest.raises(ValueError, match="changed_history"):
        refresh(case, START + timedelta(minutes=31))
    assert state(case) == after


@pytest.mark.parametrize("minute", [0, 9, 35, 40, 44, 271])
def test_avoid_writer_windows(case, minute, monkeypatch):
    monkeypatch.setattr(late, "_inventory", lambda *a: pytest.fail("窗口内禁止轮询"))
    assert refresh(case, START + timedelta(minutes=minute)) == "outside_window"


def test_same_second(case):
    assert refresh(case, RETRY + timedelta(minutes=6, microseconds=999999)) == "too_soon"


def test_early_or_failed_batch(case, tmp_path):
    receipt(tmp_path, RETRY).unlink()
    receipt(tmp_path, START, legacy=True).unlink()
    receipt(tmp_path, START - timedelta(hours=2))
    assert refresh(case) == "early"
    failed = record(RETRY)
    failed["status"] = "failed"
    receipt(tmp_path, RETRY).write_bytes(encode(failed))
    assert refresh(case) == "ineligible"


def test_manual_writer_and_busy_board(case):
    before = state(case)
    with case[1].open("rb") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TimeoutError):
            refresh(case)
    with closing(sqlite3.connect(case[0])) as con:
        con.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            refresh(case)
        con.rollback()
    assert state(case) == before
    assert refresh(case) == "updated"


@pytest.mark.parametrize("fault", ["history", "raw", "late", "unobserved", "digest", "timeout"])
def test_rollback(case, tmp_path, warehouse, monkeypatch, fault):
    if fault == "history":
        with closing(sqlite3.connect(case[0])) as con, con:
            con.execute("UPDATE mismatches SET direct='null'")
    if fault == "unobserved":
        with closing(sqlite3.connect(case[0])) as con, con:
            con.execute("DELETE FROM board WHERE symbol=?", (LIST[1][0],))
    if fault == "digest":
        write(warehouse, [(U, "U", 1, 3, "92500"), LIST[1]])
    before = state(case)
    time = [0]
    monkeypatch.setattr(late, "monotonic", lambda: time[0])
    clock = [NOW]
    original = late._replace

    def interrupt(*args):
        original(*args)
        if fault == "raw":
            receipt(tmp_path, RETRY).write_bytes(b"{}")
        elif fault == "timeout":
            time[0] = 6
        elif fault == "late":
            clock[0] = START + timedelta(minutes=35)

    monkeypatch.setattr(late, "_replace", interrupt)
    with pytest.raises(ValueError):
        late.refresh(*case, NOW, lambda: clock[0])
    assert before == state(case)
    with closing(sqlite3.connect(case[0])) as con:
        assert not con.execute("SELECT name FROM sqlite_master WHERE name='reconcile_history'").fetchall()


def test_manual_waiter_gets_lock_after_commit(case, monkeypatch):
    import subprocess
    import sys

    # 故意在重对账事务内启动第二进程，验证维护者有界等待的语义。
    child = None
    original = late._replace

    def wait(*args):
        nonlocal child
        original(*args)
        code = """
import fcntl, signal, sys
signal.alarm(6)
with open(sys.argv[1], 'rb') as fd:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('busy', flush=True)
    else:
        sys.exit(2)
    fcntl.flock(fd, fcntl.LOCK_EX)
    print('acquired')
"""
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c", code, str(case[1])],
                                 text=True, stdout=subprocess.PIPE)
        assert child.stdout.readline().strip() == "busy"

    monkeypatch.setattr(late, "_replace", wait)
    try:
        assert refresh(case) == "updated"
    finally:
        if child is not None:
            output, _ = child.communicate(timeout=8)
    assert child.returncode == 0 and output.strip() == "acquired"


def test_replaced_runs_and_aliases_fail_closed(case, tmp_path):
    original = state(case)
    p = receipt(tmp_path, RETRY)
    alias = tmp_path / "other"
    alias.hardlink_to(p)
    with pytest.raises(ValueError, match="invalid_path"):
        refresh(case)
    p.unlink()
    p.symlink_to(alias)
    with pytest.raises(ValueError, match="alias"):
        refresh(case)
    assert original == state(case)


def test_previous_second_equal_to_finish_and_multiple_retries(case, tmp_path):
    # 同一秒不能证明对账在写入之后。
    with closing(sqlite3.connect(case[0])) as con, con:
        con.execute("UPDATE day_meta SET reconciled_at=?",
                    ((RETRY + timedelta(minutes=6, microseconds=999999)).isoformat(),))
    assert refresh(case) == "updated"
    receipt(tmp_path, NOW + timedelta(minutes=1))
    assert refresh(case, START + timedelta(minutes=31)) == "updated"
    assert refresh(case, START + timedelta(minutes=32)) == "covered"
    with closing(sqlite3.connect(case[0])) as con:
        assert con.execute("SELECT count(*) FROM reconcile_history").fetchone() == (2,)


def test_no_warehouse_lock_when_already_covered(case, monkeypatch):
    assert refresh(case) == "updated"
    monkeypatch.setattr(late, "shared_lock", lambda *a, **kw: pytest.fail("已覆盖批次不抢锁"))
    assert refresh(case, NOW + timedelta(minutes=1)) == "covered"


def test_commit_failure_rolls_back_history(case):
    # 先保存已见清单，让读者阻塞的是差异刷新事务的提交。
    assert refresh(case, RETRY + timedelta(minutes=6)) == "too_soon"
    before = state(case)
    with closing(sqlite3.connect(case[0])) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM day_meta").fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            refresh(case)
        reader.rollback()
    assert state(case) == before
    assert refresh(case) == "updated"


@pytest.mark.parametrize("mode", ["failed", "busy", "running", "replaced", "rollback"])
def test_remember_attempts_across_restarts(case, tmp_path, mode, monkeypatch):
    target = receipt(tmp_path, RETRY)
    previous = state(case)
    if mode == "busy":
        with case[1].open("rb") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with pytest.raises(TimeoutError):
                refresh(case)
    elif mode == "rollback":
        with monkeypatch.context() as m:
            def fail(*args):
                raise ValueError("injected")
            m.setattr(late, "_replace", fail)
            with pytest.raises(ValueError, match="injected"):
                refresh(case)
    else:
        run = record(RETRY)
        run["status"] = "running" if mode == "running" else "failed"
        if mode == "running":
            run["finished_at"] = None
        target.write_bytes(encode(run))
        assert refresh(case) == "ineligible"
    if mode == "replaced":
        receipt(tmp_path, RETRY)
    else:
        target.unlink()
    with closing(sqlite3.connect(case[0])) as con:
        assert con.execute("SELECT count(*) FROM reconcile_seen").fetchone() == (2,)
    with pytest.raises(ValueError, match="changed_history"):
        refresh(case, NOW + timedelta(minutes=1))
    assert state(case) == previous


def test_running_can_progress_but_not_change_identity(case, tmp_path):
    target = receipt(tmp_path, RETRY)
    run = record(RETRY)
    run.update(status="running", finished_at=None)
    for steps in (1, 3):
        run["steps"] = record(RETRY)["steps"][:steps]
        target.write_bytes(encode(run))
        assert refresh(case) == "ineligible"
    run["host"] = "another"
    target.write_bytes(encode(run))
    with pytest.raises(ValueError, match="changed_history"):
        refresh(case)
    receipt(tmp_path, RETRY)
    assert refresh(case) == "updated"
    run["host"] = "test"
    target.write_bytes(encode(run))
    with pytest.raises(ValueError, match="changed_history"):
        refresh(case)


def test_new_attempt_during_transaction_is_remembered(case, tmp_path, monkeypatch):
    old = state(case)
    orig = late._replace
    extra = []
    def concurrent(*args):
        orig(*args)
        extra.append(receipt(tmp_path, NOW + timedelta(minutes=1)))
    monkeypatch.setattr(late, "_replace", concurrent)
    with pytest.raises(ValueError, match="changed_inventory"):
        refresh(case)
    extra[0].unlink()
    with pytest.raises(ValueError, match="changed_history"):
        refresh(case)
    assert state(case) == old


def test_process_restart_after_failed_receipt(case, tmp_path):
    import subprocess
    import sys

    target = receipt(tmp_path, RETRY)
    failed = record(RETRY)
    failed["status"] = "failed"
    target.write_bytes(encode(failed))
    assert refresh(case) == "ineligible"
    target.unlink()
    code = """
import sys
from pathlib import Path
from datetime import datetime
from qsys.data.board.late_reconcile import refresh
root = Path(sys.argv[1])
now = datetime.fromisoformat(sys.argv[2])
try:
    refresh(root/'board.sqlite3', root/'warehouse.lock', None, now, lambda: now)
except ValueError as exc:
    assert str(exc) == 'changed_history'
else:
    raise AssertionError('lost receipt')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), NOW.isoformat()],
                            timeout=30)
    assert result.returncode == 0
