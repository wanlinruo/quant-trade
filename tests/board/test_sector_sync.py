import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest

from qsys.data.board import sector_generation as legacy
from qsys.data.board.sector_generation import Generation, Unavailable
from qsys.data.board.sector_sync import SyncGate
from tests.board.test_close_readback import populate
from tests.board.test_reconcile_evidence import DAY, LIST, RECORDED, START, arguments, record, write

LATE = START + timedelta(minutes=13)
AFTER = START + timedelta(minutes=21)


@pytest.fixture
def gate(tmp_path, warehouse):
    arguments(tmp_path, warehouse)
    gate = SyncGate(tmp_path, DAY)
    gate.initialize()
    return gate


def batch(gate, records, start=START, **kwargs):
    def execute(wh):
        write(wh, LIST)
        data = populate({"warehouse": wh}, start=start)["records"]
        records.update(data)
        return next(iter(data.items()))

    return gate.sync(record(start)["run_id"], start, execute, **kwargs)


def test_same_limits_require_new_receipt_and_reconciliation(gate):
    records = {}
    first = batch(gate, records)
    previous = dict(records)
    old = gate.reconcile(first, records, RECORDED)
    gate.verify(first, old)
    with pytest.raises(Unavailable):
        batch(gate, records, START + timedelta(minutes=9))
    gate.verify(first, old)
    second = batch(gate, records, LATE)
    assert second.number == first.number + 1 and second.token != first.token
    with pytest.raises(Unavailable):
        gate.verify(first, old)
    for wrong in (previous, {k: v for k, v in records.items() if k not in previous},
                  {k: v + b" " for k, v in records.items()}):
        with pytest.raises(Unavailable):
            gate.reconcile(second, wrong, AFTER)
    with pytest.raises(Unavailable):
        gate.reconcile(second, records, LATE + timedelta(minutes=6, microseconds=1))
    with pytest.raises(Unavailable):
        gate.reconcile(first, records, AFTER)
    assert gate.current() == (second, "pending")
    with closing(sqlite3.connect(gate.root / "board.sqlite3")) as con:
        assert con.execute("SELECT reconciled_at FROM day_meta").fetchone() == (RECORDED.isoformat(),)
        new = gate.reconcile(second, records, AFTER)
        assert con.execute("SELECT reconciled_at FROM day_meta").fetchone() == (AFTER.isoformat(),)
    assert new != old
    gate.verify(second, new)
    for gen, version in ((first, old), (second, old), (first, new)):
        with pytest.raises(Unavailable):
            gate.verify(gen, version)


def test_crash_and_exact_recovery(gate):
    records = {}
    first = batch(gate, records)
    old = gate.reconcile(first, records, RECORDED)
    code = """
import os, sys
from pathlib import Path
from datetime import datetime
from qsys.data.board.sector_sync import SyncGate
def partial(wh):
    wh.path_for('limit_list_daily', start.year).unlink()
    print('partial', flush=True)
    sys.stdin.readline()
    os._exit(17)
start = datetime.fromisoformat(sys.argv[2])
SyncGate(Path(sys.argv[1]), start.date()).sync(sys.argv[3], start, partial)
"""
    with subprocess.Popen([sys.executable, "-c", code, str(gate.root), LATE.isoformat(),
                           record(LATE)["run_id"]], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "partial"
            with closing(sqlite3.connect(gate.database)) as con:
                n, token, phase = con.execute("SELECT n,token,phase FROM batches ORDER BY n DESC").fetchone()
            assert phase == "writing"
            interrupted = Generation(n, token)
            with pytest.raises(BlockingIOError):
                batch(gate, records, AFTER, recover=interrupted)
        finally:
            child.communicate("\n", timeout=12)
    assert child.returncode == 17
    assert gate.current() == (interrupted, "writing")
    with pytest.raises(Unavailable):
        gate.verify(first, old)
    for wrong in (None, first, replace(interrupted, token=first.token)):
        with pytest.raises(Unavailable):
            batch(gate, records, AFTER, recover=wrong)
    recovered = batch(gate, records, AFTER, recover=interrupted)
    assert recovered.number > interrupted.number
    gate.verify(recovered, gate.reconcile(recovered, records, AFTER + timedelta(minutes=9)))
    with pytest.raises(Unavailable):
        gate.verify(first, old)


def test_failed_recheck_stays_pending(gate, warehouse):
    records = {}
    gen = batch(gate, records)
    for rows in ([], LIST[:1]):
        write(warehouse, rows)
        with pytest.raises(Unavailable):
            gate.reconcile(gen, records, RECORDED)
        assert gate.current() == (gen, "pending")
    newer = batch(gate, records, LATE)
    gate.verify(newer, gate.reconcile(newer, records, AFTER))


def test_legacy_and_wrong_session_rejected(gate):
    def reject():
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            legacy.begin_write(gate.database)
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            legacy.publish(gate.database, Generation(1, "a" * 32), "b" * 64)
        with pytest.raises(Unavailable):
            replace(gate, session=DAY + timedelta(days=1)).current()

    reject()
    records = {}
    gen = batch(gate, records)
    reject()
    version = gate.reconcile(gen, records, RECORDED)
    reject()
    gate.verify(gen, version)
    with pytest.raises(Unavailable):
        gate.sync(record(LATE)["run_id"], LATE, lambda wh: next(iter(records.items())))
    assert gate.current()[1] == "writing"
    reject()


def test_refuse_aliased_or_missing_lock(gate):
    lock = gate.directory / "writer.lock"
    alias = gate.directory / "alias"
    alias.hardlink_to(lock)
    with pytest.raises(Unavailable):
        batch(gate, {})
    lock.unlink()
    with pytest.raises(FileNotFoundError):
        batch(gate, {})
    lock.symlink_to(alias)
    with pytest.raises(Unavailable):
        batch(gate, {})


def test_missing_latest_batch_never_revives_old_result(gate):
    records = {}
    gen = batch(gate, records)
    version = gate.reconcile(gen, records, RECORDED)
    newer = batch(gate, records, LATE)
    with closing(sqlite3.connect(gate.database)) as con, con:
        con.execute("DELETE FROM batches WHERE n=?", (newer.number,))
    with pytest.raises(Unavailable):
        gate.verify(gen, version)


def test_invalidation_commit_failure_never_starts_business_write(gate):
    with closing(sqlite3.connect(gate.database)) as con:
        con.execute("BEGIN")
        assert con.execute("SELECT count(*) FROM batches").fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError):
            gate.sync(record()["run_id"], START, lambda wh: pytest.fail("失效未提交"))
        con.rollback()
        assert con.execute("SELECT count(*) FROM batches").fetchone() == (0,)
