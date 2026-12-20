from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3

import pytest

from qsys.data.news import poll, store
from qsys.data.news.models import Article, SHANGHAI
from qsys.webapp.queries.alerts import AlertCenterQuery
from qsys.webapp.queries.news_monitor import NewsMonitor, report
from qsys.webapp.queries.operations import OperationsQuery


def test_retry_failure_recovery_and_isolation(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    count = 0
    since = datetime.now(SHANGHAI)
    monitor = NewsMonitor(root, since.isoformat())

    def fetch(channel):
        nonlocal count
        # 传输过程中读者能够获得共享目录锁。
        from qsys.webapp.queries.news import read_news
        assert hasattr(read_news(root, None), "items")
        if channel == "fed":
            count += 1
            if count < 3:
                raise TimeoutError()
        return b"fixture"

    def parse(channel, _):
        item = Article(title="官方发布", link=f"https://www.stats.gov.cn/{channel}.html",
                       published="2020-12-09", category="宏观", stage="正式发布")
        return [(item, "2020-12-09 10:10:10")]

    monkeypatch.setattr(poll, "download", fetch)
    monkeypatch.setattr(poll, "parse", parse)
    monkeypatch.setattr(poll, "sleep", lambda _: None)
    with store.collector(root):
        with pytest.raises(BlockingIOError):
            with store.collector(root):
                pytest.fail("重复采集")
        assert poll.run(root) == 1
    assert count == 2
    alerts = AlertCenterQuery([root], None, news_monitor=monitor)
    assert alerts.center(None).unhandled == 1
    assert alerts.center(None).items[0].subject == "fed"
    assert poll.run(root) == 0
    alerts.clear()
    assert alerts.center(None).items[0].status == "resolved"
    summary = report(root)["sources"]
    assert summary["release"]["duplicates"] == 1
    assert summary["fed"]["success_ratio"] == 0.5
    assert summary["fed"]["retries"] == 1
    assert summary["fed"]["added"] == 1
    view = OperationsQuery(root / "unused", news_monitor=monitor).services()
    assert view.services[-1].id == "news"
    assert view.services[-1].latest_state == "fixed"
    assert [r.state for r in view.runs] == ["failed", "succeeded"]
    assert "重复 1" in view.runs[-1].note
    later = datetime.now(SHANGHAI) + timedelta(hours=3)
    stalled = OperationsQuery(root / "unused", news_monitor=monitor, now=lambda: later).services()
    assert stalled.services[-1].latest_state == "failed"


def test_interrupted_first_missing_and_cutoff(tmp_path):
    root = tmp_path.resolve()
    now = datetime.now(UTC)
    since = now - timedelta(hours=4)
    monitor = NewsMonitor(root, since.isoformat())
    with store.writer(root) as db:
        assert len(monitor._project([], since, now, since)[1]) == len(poll.FEEDS)
        with db:
            db.execute("INSERT INTO polls(started,channel) VALUES(?,?)",
                       ((now - timedelta(minutes=30)).isoformat(timespec="microseconds"), "fed"))
    assert monitor.snapshot(since, since - timedelta(hours=1)) == ([], [])
    runs, events = monitor.snapshot(since, now)
    assert runs[0]["status"] == "interrupted"
    assert {event.subject for event in events} == set(poll.FEEDS)
    assert monitor.snapshot(since, now - timedelta(hours=1))[0] == []


def test_atomic_success_rollback(tmp_path):
    with store.writer(tmp_path.resolve()) as db:
        stamp = store.clock()
        with db:
            db.execute("INSERT INTO polls(started,channel) VALUES(?,?)", (stamp, "release"))
            db.execute("""CREATE TRIGGER fail BEFORE UPDATE ON polls BEGIN SELECT RAISE(ABORT,'fail'); END""")
        item = Article(title="官方发布", link="https://www.stats.gov.cn/abc.html",
                       category="宏观", stage="数据发布", published="2020-12-09")
        with pytest.raises(sqlite3.IntegrityError):
            store.publish(db, "release", [(item, item.published)], store.clock(), poll=(stamp, 0, 200))
        assert db.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM checks").fetchone()[0] == 0
        assert db.execute("SELECT finished FROM polls").fetchone()[0] is None


def test_lock_symlink_refused(tmp_path):
    root = tmp_path.resolve()
    (root / ".collector.lock").symlink_to(root / "other")
    with pytest.raises(OSError):
        with store.collector(root):
            pytest.fail("软链接不能加锁")
    assert not (root / "other").exists()


def test_isolated_timer_contract():
    units = Path(__file__).resolve().parents[2] / "deploy/systemd"
    service = (units / "qsys-news.service").read_text()
    timer = (units / "qsys-news.timer").read_text()
    assert "User=qsys-news" in service and "ProtectSystem=strict" in service
    assert "InaccessiblePaths=/etc/qsys /data/qsys" in service
    assert "ReadWritePaths=/var/lib/qsys-news" in service
    assert "Asia/Shanghai" in timer and "*:09,39:00" in timer and "Persistent=true" in timer


def test_midnight_failure_does_not_leak_into_previous_day(tmp_path):
    root = tmp_path.resolve()
    begin = datetime(2025, 3, 20, 23, 55, tzinfo=SHANGHAI)
    midnight = begin + timedelta(minutes=5)
    now = midnight + timedelta(hours=4)
    monitor = NewsMonitor(root, begin.isoformat())
    with store.writer(root) as db, db:
        db.execute("INSERT INTO polls(started,channel,finished,error) VALUES(?,?,?,?)",
                   (begin.astimezone(UTC).isoformat(timespec="microseconds"), "fed",
                    midnight.astimezone(UTC).isoformat(timespec="microseconds"), "ParseError"))
    center = AlertCenterQuery([root], None, news_monitor=monitor, clock=lambda: now)
    assert center.center(begin.date()).items == []
    board = OperationsQuery(root / "unused", news_monitor=monitor, now=lambda: now)
    before = board.services(begin.date())
    assert before.services[-1].latest_state == "running"
    assert before.runs[-1].state == "running"
    assert not before.runs[-1].finished_at
    assert board.services().runs[-1].state == "failed"


def test_interrupted_then_regular_success_does_not_trigger_future_stale(tmp_path):
    root = tmp_path.resolve()
    since = datetime(2026, 12, 20, tzinfo=UTC)
    monitor = NewsMonitor(root, since.isoformat())
    with store.writer(root) as db, db:
        for minute in range(0, 181, 30):
            stamp = (since + timedelta(minutes=minute)).isoformat(timespec="microseconds")
            db.execute("INSERT INTO polls(started,channel,finished,seen,added,retries,elapsed_ms) "
                       "VALUES(?, 'fed', ?, 1, 0, 0, 0)", (stamp, None if minute == 30 else stamp))
    _, events = monitor.snapshot(since, since + timedelta(hours=3))
    assert [(e.state, e.occurred_at) for e in events if e.subject == "fed"] == [
        ("firing", since + timedelta(minutes=50)),
        ("resolved", since + timedelta(hours=1)),
    ]


def test_quick_retry_after_interruption_resolves_only_after_retry(tmp_path):
    root = tmp_path.resolve()
    start = datetime(2026, 12, 20, tzinfo=UTC)
    retry = start + timedelta(minutes=5)
    monitor = NewsMonitor(root, start.isoformat())
    stamp = retry.isoformat(timespec="microseconds")
    with store.writer(root) as db, db:
        db.execute("INSERT INTO polls(started,channel) VALUES(?, 'fed')",
                   (start.isoformat(timespec="microseconds"),))
        db.execute("INSERT INTO polls(started,channel,finished,seen,added,retries,elapsed_ms) "
                   "VALUES(?, 'fed', ?, 1, 0, 0, 0)", (stamp, stamp))
    before, events = monitor.snapshot(start, retry - timedelta(seconds=1))
    assert before[0]["status"] == "running" and not events
    for end in (retry, retry + timedelta(hours=1)):
        runs, events = monitor.snapshot(start, end)
        assert [r["status"] for r in runs] == ["interrupted", "succeeded"]
        assert [e.state for e in events] == ["firing", "resolved"]
        assert start <= events[0].occurred_at < events[1].occurred_at == retry


def test_retry_in_progress_does_not_reveal_future_success(tmp_path):
    root = tmp_path.resolve()
    start = datetime(2026, 12, 20, tzinfo=UTC)
    retry = start + timedelta(minutes=5)
    finish = retry + timedelta(seconds=30)
    with store.writer(root) as db, db:
        db.execute("INSERT INTO polls(started,channel) VALUES(?, 'fed')",
                   (start.isoformat(timespec="microseconds"),))
        db.execute("INSERT INTO polls(started,channel,finished,seen,added,retries,elapsed_ms) "
                   "VALUES(?, 'fed', ?, 1, 0, 0, 30000)",
                   (retry.isoformat(timespec="microseconds"), finish.isoformat(timespec="microseconds")))
    monitor = NewsMonitor(root, start.isoformat())
    runs, events = monitor.snapshot(start, retry)
    assert [r["status"] for r in runs] == ["interrupted", "running"]
    assert [e.state for e in events] == ["firing"]
    assert monitor.snapshot(start, finish)[1][-1].state == "resolved"
