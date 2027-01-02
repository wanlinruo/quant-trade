"""#971 验证隔离采样器的可见时序，不接入五本和交易服务。"""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from tests.research import kpl_sampling as s


def test_direct_sampler_without_observer():
    # 耗时取直接调用，前缀观察另测。
    report = s.exercise()
    assert tuple(item.point for item in report) == s.POINTS
    for item in report:
        assert item.reason is None and item.rows == len(s.SYMBOLS)
        assert item.fingerprint and not item.official and not item.group_receipts
        assert item.point < item.read_at <= item.checked_at < item.point.replace(second=59)
        assert not item.visible(item.checked_at)
        assert item.visible(item.checked_at + s.SECOND)


def test_nine_points_are_committed_and_read_in_turn(monkeypatch):
    seen = []
    original = s.read_frame

    def observed(db):
        # 测试观察者独立核对每次实际落库的前缀，防止改成预灌全天再回放。
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
            stamps = con.execute("SELECT DISTINCT published_at FROM raw ORDER BY published_at").fetchall()
        assert stamps == [((p - timedelta(seconds=1)).isoformat(),) for p in s.POINTS[:len(seen) + 1]]
        seen.append(db)
        return original(db)

    monkeypatch.setattr(s, "read_frame", observed)
    report = s.exercise()
    assert [item.point.strftime("%H:%M:%S") for item in report] == [
        "09:20:15", "09:22:00", "09:24:00", "09:25:15",
        "09:32:00", "09:35:00", "09:45:00", "14:45:00", "14:55:00",
    ]
    assert len(seen) == 9 and len(set(seen)) == 1 and not seen[0].exists()
    assert len({item.fingerprint for item in report}) == 9
    for item in report:
        assert item.reason is None and item.rows == 5667
        assert item.published < item.point < item.read_at <= item.checked_at
        assert item.started_wall <= item.read_wall <= item.checked_wall
        assert 0 < item.read_ns <= item.total_ns
        same = item.checked_at.replace(microsecond=999999)
        assert not item.visible(same)
        assert item.visible(same + timedelta(microseconds=1))
        assert not item.official and item.group_receipts == ()


def blocked(reason, index=0):
    report = s.exercise()
    assert len(report) == len(s.POINTS)
    assert all(item.reason is None for item in report[:index])
    failed = report[index]
    assert reason in failed.reason
    assert not failed.visible(datetime.combine(s.DAY, datetime.max.time()))
    assert all(item.reason == "前序阻断" and item.read_ns is None for item in report[index + 1:])
    return failed


@pytest.mark.parametrize("sql,reason", [
    ("DELETE FROM raw", "缺帧"),
    ("DELETE FROM raw WHERE symbol='600000.SH'", "coverage_review"),
    ("UPDATE raw SET symbol='609999.SH' WHERE symbol='600000.SH'", "coverage_review"),
    ("UPDATE raw SET published_at='2027-01-04T09:20:16' WHERE symbol='600000.SH'", "发布时间异常"),
    ("UPDATE raw SET published_at='2027-01-03T09:20:14'", "发布时间异常"),
    ("UPDATE raw SET published_at='2027-01-04T09:19:44'", "stale"),
    ("UPDATE raw SET at='2027-01-04T09:20:15' WHERE symbol='600000.SH'", "source_time"),
    ("UPDATE raw SET at='2027-01-04T09:19:44' WHERE symbol='600000.SH'", "逐股报价过期"),
    ("UPDATE raw SET price=11 WHERE symbol='600000.SH'", "整帧与冻结输入不符"),
    ("UPDATE raw SET amount=1e400 WHERE symbol='600000.SH'", "Out of range"),
])
def test_bad_commit_is_not_usable(monkeypatch, sql, reason):
    append = s.BoardStore.append_raw

    def changed(store, day, published, quotes):
        assert append(store, day, published, quotes)
        with closing(sqlite3.connect(store.raw_path(day))) as con, con:
            con.execute(sql)
        return True

    monkeypatch.setattr(s.BoardStore, "append_raw", changed)
    failed = blocked(reason)
    assert failed.read_ns > 0 and failed.checked_wall >= failed.read_wall
    assert failed.fingerprint is None and failed.published is None


@pytest.mark.parametrize("offset", [0, -1])
def test_duplicate_or_reordered_commit_stops_before_read(monkeypatch, offset):
    append = s.BoardStore.append_raw
    calls = []

    def repeated(store, day, published, quotes):
        if calls:
            published = calls[0] + offset * s.SECOND
        calls.append(published)
        return append(store, day, published, quotes)

    monkeypatch.setattr(s.BoardStore, "append_raw", repeated)
    assert blocked("写入重复或乱序", 1).read_wall is None
    assert len(calls) == 2


def test_commit_during_validation_is_not_retried(monkeypatch):
    validate = s._validate
    calls = []
    original = s.read_frame

    def read(db):
        calls.append(db)
        return original(db)

    def changed(*args):
        # 读事务已关闭，另一个写者可以提交。即使原内存副本匹配，也不得再放行。
        with closing(sqlite3.connect(calls[0], timeout=0)) as con, con:
            con.execute("UPDATE raw SET price=11 WHERE symbol='600000.SH'")
        return validate(*args)

    monkeypatch.setattr(s, "read_frame", read)
    monkeypatch.setattr(s, "_validate", changed)
    blocked("读取期间原库变更")
    assert len(calls) == 1


def test_reader_is_read_only_and_never_retries_a_lock(monkeypatch):
    original = s.read_frame
    attempts = []

    def locked(db):
        with s.evidence._reader(db) as reader:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.execute("DELETE FROM raw")
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            attempts.append(db)
            return original(db)

    monkeypatch.setattr(s, "read_frame", locked)
    assert blocked("locked").read_ns is None
    assert len(attempts) == 1


def test_same_bytes_from_a_different_file_are_not_accepted(monkeypatch):
    append = s.BoardStore.append_raw

    def replaced(store, day, published, quotes):
        assert append(store, day, published, quotes)
        db = store.raw_path(day)
        other = db.with_suffix(".other")
        other.write_bytes(db.read_bytes())
        other.replace(db)
        return True

    monkeypatch.setattr(s.BoardStore, "append_raw", replaced)
    assert blocked("测试库被替换").read_ns is None


@pytest.mark.parametrize("change", ["link", "symlink", "sidecar", "missing"])
def test_path_changed_before_read(monkeypatch, change):
    append = s.BoardStore.append_raw
    injected = []

    def altered(store, day, published, quotes):
        assert append(store, day, published, quotes)
        db = store.raw_path(day)
        other = db.with_suffix(".other")
        if change == "link":
            other.hardlink_to(db)
        elif change == "symlink":
            db.rename(other)
            db.symlink_to(other)
        elif change == "sidecar":
            db.with_name(db.name + "-journal").symlink_to(other)
        else:
            db.unlink()
        injected.append(change)
        return True

    monkeypatch.setattr(s.BoardStore, "append_raw", altered)
    first, *rest = s.exercise()
    assert injected == [change]
    expected = {"link": "文件异常", "symlink": "路径异常",
                "sidecar": "测试原库存在旁路文件", "missing": "测试原库缺失"}
    assert first.reason.startswith(expected[change])
    assert first.reason and first.read_ns is None
    assert all(item.reason == "前序阻断" for item in rest)


@pytest.mark.parametrize("ticks,reason,index", [
    ((0, 10, 12, 11), "点内时钟回拨", 0),
    ((0, 10, 11, 12, 11), "跨点时钟回拨", 1),
    # 09:20:15 的情景发起秒为 16。到 59 秒才完成就无法在本分钟下一秒使用。
    ((0, 0, 1, 43_000_000_000), "本分钟无后续可见秒", 0),
    ((0, 0, 45_000_000_000, 46_000_000_000), "本分钟无后续可见秒", 0),
])
def test_clock_anomalies(monkeypatch, ticks, reason, index):
    monkeypatch.setattr(s, "monotonic_ns", iter(ticks).__next__)
    blocked(reason, index)


def test_wall_clock_rollback_rejected_with_increasing_elapsed(monkeypatch):
    start = s._wall()
    monkeypatch.setattr(s, "_wall", iter([start, start, start + s.SECOND, start]).__next__)
    blocked("点内时钟回拨")


def test_mixed_frame_with_previous_quote_blocks_the_next_point(monkeypatch):
    append = s.BoardStore.append_raw
    earlier = []

    def mix(store, day, published, quotes):
        if earlier:
            quotes[s.SYMBOLS[0]] = earlier[0]
        earlier.append(quotes[s.SYMBOLS[0]])
        return append(store, day, published, quotes)

    monkeypatch.setattr(s.BoardStore, "append_raw", mix)
    failed = blocked("逐股报价过期", 1)
    assert failed.rows == len(s.SYMBOLS)
    assert len(earlier) == 2


def test_distinct_read_and_validation_seconds_do_not_leak(monkeypatch):
    # 先读完，校验跨秒。第二点回拨使本次演练停止。
    ticks = iter([0, 1, 500_000_001, 2_200_000_001, 2])
    monkeypatch.setattr(s, "monotonic_ns", ticks.__next__)
    first, second, *_ = s.exercise()
    assert first.reason is None
    assert first.read_at == first.point + timedelta(seconds=1.5)
    assert first.checked_at == first.point + timedelta(seconds=3.2)
    assert not first.visible(first.point + 2 * s.SECOND)
    assert not first.visible(first.point + timedelta(seconds=3.9))
    assert first.visible(first.point + 4 * s.SECOND)
    assert second.reason == "跨点时钟回拨"


def test_quote_expires_before_its_first_visible_second(monkeypatch):
    ticks = iter([0, 0, 500_000_000, 27_000_000_000])
    monkeypatch.setattr(s, "monotonic_ns", ticks.__next__)
    failed = blocked("可见时报价过期")
    assert failed.checked_at == failed.point + 28 * s.SECOND
