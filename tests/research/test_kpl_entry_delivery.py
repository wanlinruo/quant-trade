"""#971 预先冻结的合成来源。只验证五组测试接收，不授予正式样本资格。"""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timedelta
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

from qsys.core.types import Symbol
from qsys.research.kpl_auction_shadow import entry_delivery as d

DAY = date(2027, 1, 4)
S, T, U = map(Symbol.parse, ("600000.SH", "000001.SZ", "600001.SH"))
AM = d.Event("morning", "a" * 64, ((T, S),))
POOLS = d.Event("freeze", "b" * 64, ((S,), (T,), (S, U)))
PM = d.Event("final", "c" * 64, ((U, S),), parent=POOLS.digest)
PLAN = d.Plan("test-expanded", DAY, AM, POOLS, PM)


def at(clock):
    return datetime.combine(DAY, time.fromisoformat(clock), d.BJ_TZ)


@pytest.fixture
def root():
    with TemporaryDirectory(prefix="qsys-kpl-") as name:
        path = Path(name).resolve()
        d.Inbox(path, PLAN).initialize()
        yield path


def deliver(root, plan=PLAN):
    inbox = d.Inbox(root, plan)
    inbox.publish("am", plan.am, at("09:25:15"))
    for i, group in enumerate("ABCDE"):
        inbox.consume("am", plan.book(group), at("09:26") + timedelta(seconds=i))
    inbox.publish("pools", plan.pools, at("14:30"))
    inbox.publish("pm", plan.pm, at("14:45"))
    for i, group in enumerate("CDE"):
        inbox.consume("pm", plan.book(group), at("14:45:10") + timedelta(seconds=i))


def test_eight_persistent_receipts_and_as_of_visibility(root):
    deliver(root)
    inbox = d.Inbox(root, PLAN)
    am = inbox.review("am", at("09:32"))
    pm = inbox.review("pm", at("14:55"))
    assert am.state == pm.state == "received"
    assert not am.official and not pm.official
    for view, groups, event in [(am, "ABCDE", AM), (pm, "CDE", PM)]:
        assert view.missing == ()
        assert tuple(r.book for r in view.receipts) == tuple(PLAN.book(g) for g in groups)
        assert len({r.first_seen for r in view.receipts}) == 1
        assert len({r.received for r in view.receipts}) == len(groups)
        for r in view.receipts:
            assert r.selection.symbols == event.lists[0] and r.selection.source == event.event_id
            assert r.fingerprint == event.digest
            assert r.frozen <= r.first_seen < r.received <= r.checked < r.available
            assert r.started_wall <= r.read_wall <= r.checked_wall
            assert r.available == r.checked.replace(microsecond=0) + timedelta(seconds=1)
            assert r not in inbox.review(r.selection.window, r.available - timedelta(microseconds=1)).receipts
            assert r in inbox.review(r.selection.window, r.available).receipts
    assert inbox.review("pm", at("14:45:10")).state == "missing"
    assert inbox.review("pm", at("14:45:11")).missing == ("D", "E")


@pytest.mark.parametrize("window,groups", [("am", "ABCDE"), ("pm", "CDE")])
@pytest.mark.parametrize("gate,state", [(None, "empty"), ("停买", "blocked")])
def test_empty_blocked_partial_and_missing_are_distinct(window, groups, gate, state):
    event = replace(getattr(PLAN, window), lists=((),), gate=gate)
    plan = replace(PLAN, **{window: event})
    with TemporaryDirectory(prefix="qsys-kpl-") as name:
        root = Path(name).resolve()
        inbox = d.Inbox(root, plan)
        inbox.initialize()
        assert inbox.review(window, at("15:00")) == d.Review("missing", (), tuple(groups))
        deliver(root, plan)
        early = at("09:26:01" if window == "am" else "14:45:11")
        assert inbox.review(window, early).state == "partial"
        view = inbox.review(window, at("15:00"))
        assert view.state == state and not view.missing
        assert all(r.gate == gate and not r.selection.symbols for r in view.receipts)


def test_independent_restart_after_partial_delivery(root):
    inbox = d.Inbox(root, PLAN)
    inbox.publish("am", AM, at("09:25:15"))
    inbox.consume("am", PLAN.book("C"), at("09:26"))
    first = inbox.review("am", at("09:31"))
    assert first.state == "partial" and first.missing == ("A", "B", "D", "E")
    fresh = d.Inbox(root, PLAN)
    with pytest.raises(ValueError, match="重复接收"):
        fresh.consume("am", PLAN.book("C"), at("09:27"))
    with pytest.raises(ValueError, match="重复发布"):
        fresh.publish("am", AM, at("09:27"))
    with pytest.raises(ValueError, match="已有内容"):
        fresh.initialize()
    assert fresh.review("am", at("09:31")) == first
    fresh.consume("am", PLAN.book("B"), at("09:28"))
    assert fresh.review("am", at("09:31")).missing == ("A", "D", "E")


@pytest.mark.parametrize("event", [
    replace(AM, lists=((S, T),)), replace(AM, inputs="e" * 64), replace(AM, event_id="unknown"),
    replace(AM, gate="risk"), POOLS, PM,
])
def test_only_prefrozen_source_allowed(root, event):
    inbox = d.Inbox(root, PLAN)
    with pytest.raises(ValueError, match="发布与冻结"):
        inbox.publish("am", event, at("09:26"))
    with pytest.raises(ValueError, match="终筛缺失"):
        inbox.consume("am", PLAN.book("A"), at("09:28"))
    assert inbox.review("am", at("10:00")).state == "missing"


@pytest.mark.parametrize("plan", [
    replace(PLAN, experiment="formal"),
    replace(PLAN, am=replace(AM, inputs="x")),
    replace(PLAN, am=replace(AM, event_id=PM.event_id)),
    replace(PLAN, am=replace(AM, lists=((T, T),))),
    replace(PLAN, am=replace(AM, gate="risk")),
    replace(PLAN, pools=replace(POOLS, lists=((S,), (T,)))),
    replace(PLAN, pools=replace(POOLS, lists=((T,), (S,), (U,)))),
    replace(PLAN, pm=replace(PM, parent=None)),
    replace(PLAN, pm=replace(PM, lists=((Symbol.parse("600003.SH"),),))),
])
def test_conflicting_or_unbound_plan_rejected(root, plan):
    with pytest.raises(ValueError):
        d.Inbox(root, plan)


def test_no_rebinding_between_restarts(root):
    for plan in [replace(PLAN, experiment="test-other"), replace(PLAN, day=DAY + timedelta(days=1)),
                 replace(PLAN, am=replace(AM, lists=((S, T),)))]:
        with pytest.raises(ValueError, match="实验绑定"):
            d.Inbox(root, plan).review("am", datetime.combine(plan.day, time(15), d.BJ_TZ))


@pytest.mark.parametrize("field,value", [
    ("experiment", "other"), ("pool", "zt_only"), ("capital", 100_000_000), ("version", "old"),
    ("exit_rule", "X4"), ("start", DAY - timedelta(days=1)), ("group", "AB"), ("group", "A"),
])
def test_wrong_book_or_tail_group(root, field, value):
    inbox = d.Inbox(root, PLAN)
    inbox.publish("pools", POOLS, at("14:30"))
    inbox.publish("pm", PM, at("14:45"))
    with pytest.raises(ValueError, match="错配|组别"):
        inbox.consume("pm", replace(PLAN.book("C"), **{field: value}), at("14:45:05"))
    assert inbox.review("pm", at("15:00")).state == "missing"


def test_tail_requires_separate_freeze_and_disallows_reselection(root):
    inbox = d.Inbox(root, PLAN)
    with pytest.raises(ValueError, match="独立冻结"):
        inbox.publish("pm", PM, at("14:45"))
    inbox.publish("pools", POOLS, at("14:30"))
    with pytest.raises(ValueError, match="重复发布"):
        inbox.publish("pools", POOLS, at("14:30:04"))
    inbox.publish("pm", PM, at("14:45"))
    inbox.consume("pm", PLAN.book("D"), at("14:45:56"))
    with pytest.raises(ValueError, match="窗口"):
        inbox.publish("pm", PM, at("14:55"))
    assert inbox.review("pm", at("14:55")).receipts[0].selection.symbols == (U, S)


@pytest.mark.parametrize("window,clock", [
    ("am", "09:25:14.999999"), ("am", "09:32"), ("pools", "14:29:59"),
    ("pools", "14:31"), ("pm", "14:44:59"), ("pm", "14:46"),
])
def test_outside_publication_window(root, window, clock):
    with pytest.raises(ValueError, match="事件窗口"):
        d.Inbox(root, PLAN).publish(window, getattr(PLAN, window), at(clock))


@pytest.mark.parametrize("window,start,late", [
    ("am", "09:25:15", "09:31:59"), ("pm", "14:45", "14:45:59"),
])
def test_same_second_and_last_second_do_not_count(root, window, start, late):
    inbox = d.Inbox(root, PLAN)
    if window == "pm":
        inbox.publish("pools", POOLS, at("14:30"))
    inbox.publish(window, getattr(PLAN, window), at(start))
    with pytest.raises(ValueError, match="同秒"):
        inbox.consume(window, PLAN.book("C"), at(start) + timedelta(milliseconds=950))
    with pytest.raises(ValueError, match="越窗"):
        inbox.consume(window, PLAN.book("D"), at(late))
    assert inbox.review(window, at("15:00")).state == "missing"


def test_retroactive_or_cross_day_rejected(root):
    inbox = d.Inbox(root, PLAN)
    inbox.publish("am", AM, at("09:25:15"))
    inbox.consume("am", PLAN.book("A"), at("09:28"))
    with pytest.raises(ValueError, match="乱序"):
        inbox.consume("am", PLAN.book("B"), at("09:27"))
    for moment in [at("09:29").replace(tzinfo=None), at("09:29") + timedelta(days=1)]:
        with pytest.raises(ValueError, match="时区|跨日"):
            inbox.consume("am", PLAN.book("B"), moment)
    assert inbox.review("am", at("09:32")).missing == tuple("BCDE")


def test_reopen_after_separate_process_commits_two_rows(root):
    repo = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
import sys
from tests.research.test_kpl_entry_delivery import AM, PLAN, at, d
inbox = d.Inbox(Path(sys.argv[1]), PLAN)
inbox.publish("am", AM, at("09:25:15"))
inbox.consume("am", PLAN.book("A"), at("09:26"))
""", str(root)], cwd=repo, env={**os.environ, "PYTHONPATH": str(repo / "src")}, timeout=30, check=True)
    fresh = d.Inbox(root, PLAN)
    assert fresh.review("am", at("09:28")).missing == tuple("BCDE")
    with pytest.raises(ValueError, match="重复接收"):
        fresh.consume("am", PLAN.book("A"), at("09:29"))


@pytest.mark.parametrize("tamper", [
    "UPDATE deliveries SET body=cast(replace(cast(body AS text), '600000', '600001') AS blob) WHERE n=1",
    """UPDATE deliveries SET body=cast(replace(cast(body AS text), '"group":"A"', '"group":"B"') AS blob)
       WHERE n=2""",
    "UPDATE deliveries SET body=cast('[]' AS blob) WHERE n=6",
    "DELETE FROM deliveries WHERE n=4",
    "DELETE FROM deliveries WHERE n=11",
    "DELETE FROM endpoint",
    "UPDATE endpoint SET digest=zeroblob(32)",
    "CREATE TABLE other (n INTEGER)",
])
def test_readback_detects_tampering_before_returning_any_groups(root, tamper):
    deliver(root)
    inbox = d.Inbox(root, PLAN)
    with closing(sqlite3.connect(inbox.path)) as db, db:
        db.execute(tamper)
    with pytest.raises(ValueError):
        inbox.review("pm", at("15:00"))
    with pytest.raises(ValueError):
        inbox.consume("pm", PLAN.book("D"), at("14:45:56"))


def test_mid_transaction_exception_preserves_previous_rows(root, monkeypatch):
    inbox = d.Inbox(root, PLAN)
    inbox.publish("am", AM, at("09:25:15"))
    inbox.consume("am", PLAN.book("A"), at("09:26"))
    original = d._load
    before = inbox.review("am", at("09:31"))

    def fail(db, plan, identity):
        result = original(db, plan, identity)
        if result[1] == 3:
            raise OSError("写回异常")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(d, "_load", fail)
        with pytest.raises(OSError, match="写回异常"):
            inbox.consume("am", PLAN.book("B"), at("09:27"))
    assert d.Inbox(root, PLAN).review("am", at("09:31")) == before


def test_locked_store_is_not_retried(root):
    inbox = d.Inbox(root, PLAN)
    with closing(sqlite3.connect(inbox.path)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            inbox.publish("am", AM, at("09:25:15"))
    assert inbox.review("am", at("09:31")).state == "missing"


@pytest.mark.parametrize("mode", ["duplicate", "symlink", "swap", "sidecar", "dir_mode", "file_mode"])
def test_non_private_or_replaced_database_rejected(root, mode):
    inbox = d.Inbox(root, PLAN)
    db = inbox.path
    with TemporaryDirectory(prefix="qsys-kpl-") as directory:
        other = Path(directory) / "copy"
        if mode == "duplicate":
            other.hardlink_to(db)
        elif mode == "symlink":
            db.rename(other)
            db.symlink_to(other)
        elif mode == "swap":
            other.write_bytes(db.read_bytes())
            other.chmod(0o600)
            other.replace(db)
        elif mode == "sidecar":
            db.with_name(db.name + "-journal").touch()
        elif mode == "dir_mode":
            root.chmod(0o750)
        else:
            db.chmod(0o640)
        with pytest.raises(ValueError):
            inbox.review("am", at("10:00"))


def test_isolation_and_source_identity(root):
    sub = root / "qsys-kpl-nested"
    sub.mkdir()
    with pytest.raises(ValueError, match="非隔离"):
        d.Inbox(sub, PLAN).initialize()
    assert not tuple(sub.iterdir())
    with pytest.raises(ValueError, match="测试实验"):
        d.Inbox(root, replace(PLAN, publisher="other"))


@pytest.mark.parametrize("ticks", [(4, 3, 5), (0, 20, 10)])
def test_monotonic_rollback(root, monkeypatch, ticks):
    inbox = d.Inbox(root, PLAN)
    monkeypatch.setattr(d, "monotonic_ns", iter(ticks).__next__)
    with pytest.raises(ValueError, match="实测时间回拨"):
        inbox.publish("am", AM, at("09:26"))
    assert inbox.review("am", at("09:32")).receipts == ()


def test_wall_clock_rollback_between_groups(root, monkeypatch):
    inbox = d.Inbox(root, PLAN)
    inbox.publish("am", AM, at("09:25:15"))
    inbox.consume("am", PLAN.book("A"), at("09:26"))
    initial = inbox.review("am", at("09:32"))
    monkeypatch.setattr(d, "_wall", lambda: initial.receipts[0].started_wall - timedelta(seconds=1))
    with pytest.raises(ValueError, match="实测时间回拨"):
        inbox.consume("am", PLAN.book("B"), at("09:27"))
    assert inbox.review("am", at("09:32")) == initial


def test_late_validation_and_cutoff_not_derived_from_start(root, monkeypatch):
    inbox = d.Inbox(root, PLAN)
    inbox.publish("am", AM, at("09:25:15"))
    ticks = (0, 500_000_000, 2_200_000_000) * 2
    monkeypatch.setattr(d, "monotonic_ns", iter(ticks).__next__)
    inbox.consume("am", PLAN.book("A"), at("09:26"))
    assert inbox.review("am", at("09:26:02.999999")).state == "missing"
    first = inbox.review("am", at("09:26:03"))
    r, = first.receipts
    assert (r.received, r.checked, r.available) == (at("09:26:00.5"), at("09:26:02.2"), at("09:26:03"))
    with pytest.raises(ValueError, match="越窗"):
        inbox.consume("am", PLAN.book("B"), at("09:31:57"))
    assert inbox.review("am", at("09:32")) == first


def test_mutually_exclusive_tail_tags_even_with_matching_parent(root):
    pools = replace(POOLS, lists=((S,), (S, T), (U,)))
    plan = replace(PLAN, pools=pools, pm=replace(PM, parent=pools.digest))
    with pytest.raises(ValueError, match="涨停核心"):
        d.Inbox(root, plan)


def test_tail_market_must_be_shenzhen_or_shanghai(root):
    pools = replace(POOLS, lists=((S,), (T,), (U, Symbol.parse("920001.BJ"))))
    plan = replace(PLAN, pools=pools, pm=replace(PM, parent=pools.digest))
    with pytest.raises(ValueError, match="沪深"):
        d.Inbox(root, plan)


def test_another_run_cannot_replace_database_by_rename(root):
    inbox = d.Inbox(root, PLAN)
    inbox.publish("am", AM, at("09:25:15"))
    inbox.consume("am", PLAN.book("A"), at("09:26"))
    with TemporaryDirectory(prefix="qsys-kpl-") as directory:
        other = d.Inbox(Path(directory).resolve(), PLAN)
        other.initialize()
        other.publish("am", AM, at("09:25:15"))
        other.path.replace(inbox.path)
    fresh = d.Inbox(root, PLAN)
    with pytest.raises(ValueError, match="实验绑定"):
        fresh.review("am", at("09:27"))
    with pytest.raises(ValueError, match="实验绑定"):
        fresh.consume("am", PLAN.book("A"), at("09:28"))
