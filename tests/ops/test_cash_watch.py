from datetime import datetime, timedelta, timezone
import json
import sqlite3
from threading import Event

import pytest

from qsys.live.messages import AccountSnapshot, Heartbeat, PositionSnapshot
from qsys.ops.alert_events import AlertEventLog, SHANGHAI
from qsys.ops.alerts import AlertBus, LogAlertSink, RecordingAlertSink
from qsys.ops.cash_watch import CashWatch, DIFFERENCE, UNAVAILABLE, _window


class Fixture:
    def __init__(self, tmp_path):
        self.path = tmp_path / "live.sqlite3"
        self.db = sqlite3.connect(self.path)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE live_state(id INTEGER PRIMARY KEY, cash REAL);
            CREATE TABLE live_orders(remaining_qty INTEGER, status TEXT);
            INSERT INTO live_state VALUES(1,20000.00);
        """)
        self.now = datetime(2025, 1, 21, 16, 55, tzinfo=SHANGHAI)
        self.sink = RecordingAlertSink()
        self.history = AlertEventLog(tmp_path / "alerts")
        self.bus = AlertBus([LogAlertSink(), self.sink], self.history, source="health-observer",
                            clock=lambda: self.now)
        self.watch = self.new_watch()
        self.reads = []
        self.raw = {}
        self.snapshot()

    def new_watch(self):
        return CashWatch(self.bus, self.path, "custom:account", "custom:beat", clock=lambda: self.now)

    def snapshot(self, cash=20010.98, *, heartbeat=None, **changes):
        at = self.now.replace(tzinfo=None)
        self.raw["custom:beat:agent"] = Heartbeat(
            source="agent", at=at, trading_mode="live", account_protected=True,
        ).model_copy(update=heartbeat or {}).model_dump_json()
        self.raw["custom:account"] = AccountSnapshot(
            at=at, cash=cash, frozen_cash=0, positions={}, active_order_count=0,
        ).model_copy(update=changes).model_dump_json()

    def get_key(self, key):
        self.reads.append(key)
        return self.raw[key]

    def run(self):
        self.watch.run(self, self.now, {self.now.date()})
        self.watch._worker.join(timeout=2)
        assert not self.watch._worker.is_alive()

    def advance(self, **kwargs):
        self.now += timedelta(minutes=1)
        self.snapshot(**kwargs)
        self.run()


@pytest.fixture
def f(tmp_path):
    fixture = Fixture(tmp_path)
    try:
        yield fixture
    finally:
        fixture.db.close()


@pytest.mark.parametrize("hour,minute,window", [
    (8, 29, None), (8, 30, "am"), (9, 14, "am"), (9, 15, None),
    (15, 59, None), (16, 0, "pm"), (20, 30, "pm"), (20, 31, None),
])
def test_shanghai_windows(f, hour, minute, window):
    local = f.now.replace(hour=hour, minute=minute)
    assert _window(local.astimezone(timezone.utc)) == (
        f"{local.date()}-{window}" if window else None)


def test_trading_day_only_and_no_intraday_reads(f):
    f.watch.run(f, f.now, set())
    f.watch.run(f, f.now.replace(hour=10), {f.now.date()})
    assert not f.reads and not f.sink.events and f.watch._worker is None


def test_interest_replay_and_restart_dedup(f):
    f.now -= timedelta(minutes=1)
    f.snapshot(cash=20000.25)
    f.run()
    f.advance()
    f.run()
    assert not f.sink.events and len(f.reads) == 4
    f.advance()
    event, = f.sink.events
    assert event.key == DIFFERENCE and event.state == "notice"
    assert "多 10.98 元" in event.detail and "16:56:00" in event.detail
    assert "20010" not in event.model_dump_json() and "20000" not in event.model_dump_json()
    f.advance()
    f.watch = f.new_watch()
    f.watch.restore(f.history.read(f.now.date(), strict=True))
    f.advance()
    f.advance()
    assert len(f.sink.events) == 1
    f.now = f.now.replace(day=22, hour=8, minute=29)
    f.advance()
    assert len(f.sink.events) == 1
    f.advance()
    assert [e.subject for e in f.sink.events] == ["2025-01-21-pm", "2025-01-22-am"]
    assert f.db.execute("SELECT cash FROM live_state").fetchone() == (20000.00,)
    assert set(f.reads) == {"custom:account", "custom:beat:agent"}


def test_unstable_and_nonconsecutive_differences(f):
    f.run()
    f.advance(cash=19989.02)
    f.advance(cash=19989.01)
    f.now += timedelta(minutes=1)
    f.advance(cash=19989.01)
    assert not f.sink.events
    f.advance(cash=19989.01)
    assert "少 10.99 元" in f.sink.events[0].detail


def test_respects_live_tolerance_and_frozen_repo_cash(f):
    repo = {"131810.SZ": PositionSnapshot(total_qty=10, available_qty=0, avg_cost=100,
                                         market_value=1000)}
    for delta in (-10, -10, 10, 10, 0, 0):
        f.advance(cash=18980.00 + delta, frozen_cash=20.0, positions=repo, market_value=1000.0)
    assert not f.sink.events


@pytest.mark.parametrize("problem", [
    "stale", "future", "wrong_mode", "unprotected", "old_beat", "absent_frozen", "orders",
    "pending", "unknown_repo", "invalid", "missing_db", "bad_cash", "unreachable",
])
def test_unavailable_resets_streak_and_does_not_suppress_cash_alert(f, problem):
    f.run()
    for _ in range(2):
        f.now += timedelta(minutes=1)
        f.snapshot()
        if problem == "stale":
            f.snapshot(at=f.now - timedelta(seconds=6))
        elif problem == "future":
            f.snapshot(at=f.now + timedelta(seconds=2))
        elif problem == "wrong_mode":
            f.snapshot(heartbeat={"trading_mode": "shadow"})
        elif problem == "unprotected":
            f.snapshot(heartbeat={"account_protected": False})
        elif problem == "old_beat":
            f.snapshot(heartbeat={"at": f.now - timedelta(seconds=11)})
        elif problem == "absent_frozen":
            payload = json.loads(f.raw["custom:account"])
            del payload["frozen_cash"]
            f.raw["custom:account"] = json.dumps(payload)
        elif problem == "orders":
            f.snapshot(active_order_count=1)
        elif problem == "pending":
            f.db.execute("INSERT INTO live_orders VALUES(1,'pending')")
            f.db.commit()
        elif problem == "unknown_repo":
            f.snapshot(positions={"204001.SH": PositionSnapshot(
                total_qty=10, available_qty=0, avg_cost=100)})
        elif problem == "invalid":
            f.raw["custom:account"] = "PRIVATE"
        elif problem == "missing_db":
            f.watch.path = f.path.with_name("absent.db")
        elif problem == "bad_cash":
            f.raw["custom:account"] = f.raw["custom:account"].replace("20010.98", "NaN")
        elif problem == "unreachable":
            f.raw.clear()
        f.run()
    assert [e.key for e in f.sink.events] == [UNAVAILABLE]
    assert "PRIVATE" not in f.sink.events[0].model_dump_json()
    assert not f.path.with_name("absent.db").exists()
    f.db.execute("DELETE FROM live_orders")
    f.db.commit()
    f.watch.path = f.path
    f.advance()
    assert len(f.sink.events) == 1
    f.advance()
    assert [e.key for e in f.sink.events] == [UNAVAILABLE, DIFFERENCE]


def test_busy_worker_never_queues_old_slots(f):
    entered, release = Event(), Event()

    class Slow:
        def get_key(self, key):
            entered.set()
            release.wait(timeout=3)
            return f.get_key(key)

    f.watch.run(Slow(), f.now, {f.now.date()})
    try:
        assert entered.wait(timeout=1)
        worker = f.watch._worker
        # 同一分钟内重复调度，仅这一分钟的快照过期。跨分钟缺测另测。
        f.now += timedelta(seconds=30)
        f.watch.run(f, f.now, {f.now.date()})
        assert f.watch._worker is worker
    finally:
        release.set()
        worker.join(timeout=2)
    f.advance()
    assert not f.sink.events
    f.advance()
    assert [e.key for e in f.sink.events] == [DIFFERENCE]


def test_failed_webhook_is_not_restored_as_success(f):
    from qsys.ops.alerts import WebhookAlertSink

    def fail(*args):
        raise TimeoutError("PRIVATE")

    f.bus = AlertBus([f.sink, WebhookAlertSink("unused", poster=fail)], f.history,
                     source="health-observer", clock=lambda: f.now)
    f.watch = f.new_watch()
    f.run()
    f.advance()
    f.advance()
    assert len(f.sink.events) == 1
    events = f.history.read(f.now.date(), strict=True)
    assert events[0].failed and events[0].delivered == 1
    f.watch = f.new_watch()
    f.watch.restore(events)
    f.advance()
    f.advance()
    assert [event.key for event in f.sink.events] == [DIFFERENCE, DIFFERENCE]


def test_no_reuse_of_same_snapshot_across_minute_boundary(f):
    f.now = f.now.replace(second=59)
    f.snapshot()
    f.run()
    f.now += timedelta(seconds=2)
    f.run()
    assert not f.sink.events


def test_cold_database_is_not_modified(f):
    f.db.close()
    before = set(f.path.parent.iterdir())
    f.run()
    assert set(f.path.parent.iterdir()) == before
    f.advance()
    assert [event.key for event in f.sink.events] == [UNAVAILABLE]
    assert not f.path.with_name(f.path.name + "-shm").exists()


def test_reads_bound_ledger_and_rejects_incorrect_marker(f, monkeypatch):
    from qsys.live import state_binding

    marker = f.path.parent / "marker"
    marker.write_bytes(b"invalid")
    monkeypatch.setattr(state_binding, "BINDING_FILE", marker)
    f.watch.path = state_binding.LEGACY_KILL.with_name("live-state.sqlite3")
    f.run()
    f.advance()
    assert [event.key for event in f.sink.events] == [UNAVAILABLE]

    class Binding:
        state = f.path

    monkeypatch.setattr(state_binding, "current_binding", lambda: Binding())
    f.advance()
    f.advance()
    assert [event.key for event in f.sink.events] == [UNAVAILABLE, DIFFERENCE]


def test_log_only_delivery_cannot_suppress_later_ops_notification(f):
    f.watch.alerts = AlertBus([LogAlertSink()], f.history, source="health-observer", clock=lambda: f.now)
    f.run()
    f.advance()
    history = f.history.read(f.now.date(), strict=True)
    assert len(history) == 1 and history[0].delivered == 1 and not history[0].failed
    f.watch = f.new_watch()
    f.watch.restore(history)
    f.advance()
    f.advance()
    assert [e.key for e in f.sink.events] == [DIFFERENCE]


def test_calendar_unknown_alerts_without_reading_account(f):
    for _ in range(3):
        f.watch.run(f, f.now, None)
        f.watch._worker.join(timeout=2)
        f.now += timedelta(minutes=1)
    assert not f.reads
    assert [e.key for e in f.sink.events] == [UNAVAILABLE]
    f.advance()
    f.advance()
    assert [e.key for e in f.sink.events] == [UNAVAILABLE, DIFFERENCE]


def test_stuck_reader_triggers_independent_notice_and_discards_late_sample(f):
    entered, release = Event(), Event()

    class Stuck:
        def get_key(self, key):
            entered.set()
            release.wait(timeout=5)
            return f.get_key(key)

    transport = Stuck()
    f.watch.run(transport, f.now, {f.now.date()})
    worker = f.watch._worker
    try:
        assert entered.wait(timeout=1)
        for _ in range(3):
            f.now += timedelta(minutes=1)
            f.watch.run(transport, f.now, {f.now.date()})
        assert f.watch._worker is worker and worker.is_alive()
        f.watch._timeout_notice.join(timeout=2)
        assert [e.key for e in f.sink.events] == [UNAVAILABLE]
    finally:
        release.set()
        worker.join(timeout=2)
    assert f.watch._previous is None
    f.advance()
    f.advance()
    assert [e.key for e in f.sink.events] == [UNAVAILABLE, DIFFERENCE]


def test_repeated_late_completions_cannot_hide_missing_coverage(f):
    class Late:
        def get_key(self, key):
            if key == "custom:account":
                f.now += timedelta(minutes=1)
            return f.get_key(key)

    for _ in range(2):
        f.snapshot()
        f.watch.run(Late(), f.now, {f.now.date()})
        f.watch._worker.join(timeout=2)
    f.snapshot()
    f.run()
    f.watch._timeout_notice.join(timeout=2)
    assert [event.key for event in f.sink.events] == [UNAVAILABLE]


@pytest.mark.parametrize("hour,minute", [(9, 13), (20, 29)])
def test_last_window_slot_alerts_even_if_reader_stays_stuck(f, hour, minute):
    entered, release = Event(), Event()

    class Stuck:
        def get_key(self, key):
            entered.set()
            release.wait(timeout=5)
            return f.get_key(key)

    f.now = f.now.replace(hour=hour, minute=minute)
    transport = Stuck()
    f.watch.run(transport, f.now, {f.now.date()})
    try:
        assert entered.wait(timeout=1)
        f.now += timedelta(minutes=1)
        f.watch.run(transport, f.now, {f.now.date()})
        f.watch._timeout_notice.join(timeout=2)
        assert [e.key for e in f.sink.events] == [UNAVAILABLE]
    finally:
        release.set()
        f.watch._worker.join(timeout=2)


def test_late_then_invalid_is_also_missing_coverage(f):
    class Late:
        def get_key(self, key):
            if key == "custom:account":
                f.now += timedelta(minutes=1)
            return f.get_key(key)

    f.watch.run(Late(), f.now, {f.now.date()})
    f.watch._worker.join(timeout=2)
    f.snapshot(active_order_count=1)
    f.run()
    assert [e.key for e in f.sink.events] == [UNAVAILABLE]


def test_two_missed_minutes_still_alert_when_reader_recovers(f):
    entered, release = Event(), Event()

    class Slow:
        def get_key(self, key):
            entered.set()
            release.wait(timeout=3)
            return f.get_key(key)

    f.watch.run(Slow(), f.now, {f.now.date()})
    worker = f.watch._worker
    try:
        assert entered.wait(timeout=1)
        f.now += timedelta(minutes=1)
        f.watch.run(f, f.now, {f.now.date()})
        assert f.watch._worker is worker
    finally:
        release.set()
        worker.join(timeout=2)
    f.advance()
    f.watch._timeout_notice.join(timeout=2)
    assert [e.key for e in f.sink.events] == [UNAVAILABLE]
    f.advance()
    assert [e.key for e in f.sink.events] == [UNAVAILABLE, DIFFERENCE]


@pytest.mark.parametrize("first_valid,missed", [(False, 1), (True, 2)])
def test_missed_observer_cycles_count_towards_blind_interval(f, first_valid, missed):
    f.now = f.now.replace(hour=8, minute=30)
    f.snapshot(active_order_count=0 if first_valid else 1)
    f.run()
    f.now += timedelta(minutes=missed)
    f.advance()
    f.watch._timeout_notice.join(timeout=2)
    assert [event.key for event in f.sink.events] == [UNAVAILABLE]
    f.advance()
    assert [event.key for event in f.sink.events] == [UNAVAILABLE, DIFFERENCE]
