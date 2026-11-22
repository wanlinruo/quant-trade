"""急停事件与账户分时留存（#709 B1 / B2）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from qsys.live.messages import Heartbeat
from qsys.live.transport import MemoryTransport
from qsys.ops.health import HealthStore, HealthStoreReader
from qsys.ops.kill_account_watch import KillAccountWatch, parse_stamp, read_kill_states

PREFIX = "state:heartbeat"
DAY = date(2026, 11, 23)
NOW = datetime(2026, 11, 23, 10, 0, 0)


def transport(*, kill: str | None = None, agent_kill: bool | None = False, account_at=NOW):
    t = MemoryTransport()
    if kill is not None:
        t.set_key("control:kill", kill)
    t.set_key(f"{PREFIX}:agent", Heartbeat(source="agent", at=NOW, local_kill_engaged=agent_kill).model_dump_json())
    if account_at is not None:
        t.set_key("state:account", '{"at": "%s", "cash": 90000.0, "positions": {}, "frozen_cash": 0.0,'
                  ' "market_value": 10000.0, "total_asset": 100000.0, "active_order_count": 0}' % account_at.isoformat())
    return t


def test_parse_stamp_direct_or_whole_text():
    assert parse_stamp("2026-11-17T09:25:03.1 竞价熔断") == ("竞价熔断", datetime(2026, 11, 17, 9, 25, 3, 100000))
    assert parse_stamp("手工落闸") == ("手工落闸", None)
    assert parse_stamp("2026-11-17T09:25:03") == (None, datetime(2026, 11, 17, 9, 25, 3))


def test_read_three_gates_and_unknown_is_not_clear(tmp_path):
    kill = tmp_path / "var" / "KILL"
    kill.parent.mkdir()
    states = {s.source: s for s in read_kill_states(transport(), kill, PREFIX)}
    assert {k: v.state for k, v in states.items()} == {"redis": "clear", "windows_gateway": "clear", "linux_local": "clear"}
    kill.write_text("2026-11-23T09:30:00 心跳超时", encoding="utf-8")
    t = transport(kill="2026-11-23T09:30:01 心跳超时", agent_kill=None)
    states = {s.source: s for s in read_kill_states(t, kill, PREFIX)}
    assert states["redis"].state == "engaged" and states["redis"].reason == "心跳超时"
    assert states["redis"].stamp == datetime(2026, 11, 23, 9, 30, 1)
    assert states["linux_local"].stamp == datetime(2026, 11, 23, 9, 30)
    assert states["windows_gateway"].state == "unknown"
    # 目录不可访问 / Redis 未连接都记未知
    states = {s.source: s for s in read_kill_states(None, tmp_path / "nope" / "KILL", PREFIX)}
    assert {v.state for v in states.values()} == {"unknown"}


def test_kill_events_record_changes_only_with_baseline(tmp_path):
    store = HealthStore(tmp_path / "h.sqlite3")
    kill = tmp_path / "KILL"
    w = KillAccountWatch(store, local_kill=kill, heartbeat_prefix=PREFIX)
    w.run(transport(), NOW, None)
    w.run(transport(), NOW + timedelta(seconds=5), None)               # 无变化不写
    w.run(transport(kill="2026-11-23T10:00:07 拒单熔断"), NOW + timedelta(seconds=10), None)
    w.run(transport(), NOW + timedelta(seconds=40), None)              # 观测到解除
    rows = HealthStoreReader((tmp_path / "h.sqlite3",)).kill_events(NOW - timedelta(hours=1))
    assert [(r["source"], r["state"], r["baseline"]) for r in rows] == [
        ("redis", "clear", True), ("windows_gateway", "clear", True), ("linux_local", "clear", True),
        ("redis", "engaged", False), ("redis", "clear", False)]
    engaged = rows[3]
    assert engaged["reason"] == "拒单熔断" and engaged["stamp_utc"] == "2026-11-23T02:00:07+00:00"


def test_account_samples_window_interval_and_dedupe(tmp_path):
    store = HealthStore(tmp_path / "h.sqlite3")
    clock = [0.0]
    w = KillAccountWatch(store, local_kill=None, heartbeat_prefix=PREFIX, monotonic=lambda: clock[0])
    w.run(transport(), datetime(2026, 11, 23, 9, 10), {DAY})                    # 窗口前不采
    w.run(transport(), NOW, None)                                               # 日历未知不采
    w.run(transport(), NOW, {date(2026, 11, 24)})                               # 非交易日不采
    w.run(transport(), NOW, {DAY})                                              # 采
    clock[0] = 30
    w.run(transport(account_at=NOW + timedelta(seconds=30)), NOW + timedelta(seconds=30), {DAY})  # 未到 60 秒
    clock[0] = 61
    w.run(transport(), NOW + timedelta(seconds=61), {DAY})                      # 快照时刻未变：不重复写
    clock[0] = 122
    w.run(transport(account_at=NOW + timedelta(seconds=121)), NOW + timedelta(seconds=122), {DAY})
    rows = HealthStoreReader((tmp_path / "h.sqlite3",)).account_samples(
        datetime(2026, 11, 23, tzinfo=timezone.utc) - timedelta(hours=8), datetime(2026, 11, 24))
    assert [r["snapshot_at_utc"] for r in rows] == ["2026-11-23T02:00:00+00:00", "2026-11-23T02:02:01+00:00"]
    assert rows[0]["total_asset"] == 100000.0 and rows[0]["cash"] == 90000.0


def test_account_read_failure_does_not_raise(tmp_path):
    class Broken(MemoryTransport):
        def get_key(self, key):
            raise OSError("tunnel down")
    w = KillAccountWatch(HealthStore(tmp_path / "h.sqlite3"), local_kill=None, heartbeat_prefix=PREFIX)
    w.run(Broken(), NOW, {DAY})


def test_old_database_without_new_tables_reads_empty(tmp_path):
    import sqlite3
    path = tmp_path / "old.sqlite3"
    sqlite3.connect(path).execute("CREATE TABLE health_observations (id INTEGER)").connection.commit()
    r = HealthStoreReader((path,))
    assert r.kill_events(NOW) == [] and r.account_samples(NOW, NOW + timedelta(days=1)) == []
