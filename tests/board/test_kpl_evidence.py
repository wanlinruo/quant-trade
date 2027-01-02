"""KPL 截面留存以真实 SQLite、受管日历形状和落盘回读验收。"""

import gzip
import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

from qsys.data.board import kpl_evidence as k
from qsys.data.board.store import RAW_SCHEMA
from qsys.ops.infra_watch import Severity, survey

DAY = k.FIRST
NOW = datetime.combine(DAY, time(15, 5, 20), k.ZONE)
DUE = datetime.combine(DAY, time(15, 15), k.ZONE)
INV = "a" * 32


def _write_calendar(states, year=DAY.year):
    path = k.CALENDAR / f"year={year}" / "part.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(states, schema={"market": pl.String, "dt": pl.Date, "is_open": pl.Boolean},
                 orient="row").write_parquet(path)
    return path


@pytest.fixture
def archive(tmp_path, monkeypatch):
    for name in ("RAW", "DEST", "CALENDAR"):
        root = tmp_path.resolve() / name
        root.mkdir(mode=0o700)
        monkeypatch.setattr(k, name, root)
    monkeypatch.setattr(k, "_now", lambda: NOW)
    monkeypatch.setattr(k, "MIN_FREE", 0)  # 隔离测试盘，只要有单包预算
    monkeypatch.setattr(k, "MIN_ROWS", 2)
    old = os.umask(0o077)
    try:
        _write_calendar([("SSE", DAY, True)])
        yield k.DEST / f"{DAY:%Y%m%d}"
    finally:
        os.umask(old)


def _row(stamp, name):
    return (stamp, name, stamp, 11.25, 10., 11.25, 9., 10., 200, 2000., 11., 11.25, 12, 9, 0)


def _seed():
    db = k.RAW / f"{DAY:%Y%m%d}.sqlite3"
    with closing(sqlite3.connect(db)) as con, con:
        con.executescript(RAW_SCHEMA)
        for clock in [*k.TIMES, time(10, 15)]:
            at = datetime.combine(DAY, clock)
            for micros, names in [(1, ("A", "B")), (0, ("A", "B")), (-1, ("C",))]:
                # 末帧是覆盖基准，额外加入一条晚 1 微秒的记录来检验不能拼入未来报价。
                if clock == k.TIMES[-1] and micros < 0:
                    continue
                stamp = (at - timedelta(microseconds=micros)).isoformat()
                con.executemany("INSERT INTO raw VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                [_row(stamp, name) for name in names])
    return db


def test_cutoff_contract():
    am = [time(9, m) for m in range(29, 60)] + [time(10), time(10, 1)]
    pm = [time(14, m) for m in range(29, 60)] + [time(15), time(15, 1)]
    assert k.TIMES == [time(9, 25, 15), *am, time(10, 30), time(11), time(11, 30),
                       time(13, 1), time(13, 30), time(14), *pm]
    assert (k.MIN_ROWS, k.MIN_FREE, len(k.TIMES)) == (5000, 12 * 1024**3, 73)


def test_first_week_missing_archives_remain_due(archive, capsys):
    first = date(2027, 1, 4)
    assert k.FIRST == first
    _write_calendar([("SSE", date(2027, 1, d), d <= 8) for d in range(4, 11)])
    due = datetime(2027, 1, 4, 15, 15, tzinfo=k.ZONE)
    assert k._check(due - timedelta(seconds=1)) == 0
    assert k._check(due) == 2
    assert "2027-01-04" in capsys.readouterr().err
    _seed()
    assert k._capture(first, INV) == 0
    assert (archive / "receipt.json").is_file()
    assert k._check(due) == 0
    assert k._check(datetime(2027, 1, 5, 9, tzinfo=k.ZONE)) == 0
    for now in (datetime(2027, 1, 9, 16, tzinfo=k.ZONE),
                datetime(2027, 1, 11, 9, tzinfo=k.ZONE)):
        assert k._check(now) == 2
        failures = capsys.readouterr().err.splitlines()
        assert [line.split()[0] for line in failures] == [
            "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08",
        ]


def test_whole_frame_roundtrip_survives_compaction(archive):
    db = _seed()
    before = db.read_bytes()
    assert k._capture(DAY, INV) == 0
    assert db.read_bytes() == before
    payload, meta = archive / "frames.jsonl.gz", archive / "receipt.json"
    receipt = json.loads(meta.read_bytes())
    assert receipt["official"] is False and receipt["status"] == "pending_review"
    assert receipt["received_at"] is receipt["available_at"] is None
    assert receipt["invocation"] == INV
    assert receipt["payload_sha256"] == hashlib.sha256(payload.read_bytes()).hexdigest()
    assert stat.S_IMODE(archive.stat().st_mode) == 0o700
    assert {p.name for p in archive.iterdir()} == {"frames.jsonl.gz", "receipt.json"}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in archive.iterdir())
    with gzip.open(payload, "rb") as stream:
        for clock, line, frame in zip(k.TIMES, stream, receipt["frames"], strict=True):
            stamp = datetime.combine(DAY, clock).isoformat()
            assert json.loads(line) == [clock.isoformat(), [list(_row(stamp, s)) for s in "AB"]]
            assert frame["sha256"] == hashlib.sha256(line).hexdigest()
    with pytest.raises(FileExistsError):
        k._capture(DAY, INV)
    db.unlink()  # 模拟看板合法压缩后，独立核验不能再查询原库
    assert k._check(DUE) == 0
    assert json.loads(meta.read_bytes()) == receipt


@pytest.mark.parametrize("offset", [-1, 40, 220])
def test_no_early_or_late_harvest(archive, monkeypatch, offset):
    monkeypatch.setattr(k, "_now", lambda: NOW + timedelta(seconds=offset))
    with pytest.raises(ValueError, match="超窗"):
        k._capture(DAY, INV)
    assert not archive.exists()


def test_closed_or_ambiguous_calendar(archive):
    _write_calendar([("SSE", DAY, False)])
    assert k._capture(DAY, INV) == k._check(DUE) == 0
    for states in [[("SZSE", DAY, True)], [("SSE", DAY, None)],
                   [("SSE", DAY, False), ("SSE", DAY, True)]]:
        _write_calendar(states)
        with pytest.raises(ValueError, match="日历"):
            k._capture(DAY, INV)
    assert not archive.exists()


def test_calendar_across_years(archive):
    end = DAY.replace(month=12, day=31)
    start = end + timedelta(days=1)
    _write_calendar([("SSE", end, True)])
    _write_calendar([("SSE", start, False)], start.year)
    days, hashes = k._calendar(end, start)
    assert days == [end] and set(hashes) == {end.year, start.year}


def test_calendar_shared_with_snapshot_is_read_only_for_capture_and_check(archive):
    path = _write_calendar([("SSE", DAY, True)])
    snapshot = archive.parent / "snapshot.parquet"
    os.link(path, snapshot)
    original = snapshot.read_bytes()
    version = k._version(snapshot.stat())
    _seed()
    assert k._capture(DAY, INV) == 0
    assert k._check(DUE) == 0
    r = json.loads((archive / "receipt.json").read_bytes())
    assert r["calendar_sha256"] == hashlib.sha256(original).hexdigest()
    assert snapshot.samefile(path) and path.stat().st_nlink == 2
    assert k._version(snapshot.stat()) == version and snapshot.read_bytes() == original


@pytest.mark.parametrize("fault", ["symlink", "empty", "mode", "fifo", "replace"])
def test_calendar_link_exception_rejects_invalid_or_swapped_files(archive, monkeypatch, fault):
    path = _write_calendar([("SSE", DAY, True)])
    snapshot = archive.parent / "snapshot.parquet"
    os.link(path, snapshot)
    if fault == "symlink":
        path.unlink()
        path.symlink_to(snapshot)
    elif fault == "empty":
        path.write_bytes(b"")
    elif fault == "mode":
        path.chmod(0o666)
    else:
        real_open = os.open

        def swap(name, flags, *args, **kwargs):
            if Path(name) == path:
                assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
                path.unlink()
                if fault == "fifo":
                    os.mkfifo(path)
                else:
                    path.write_bytes(snapshot.read_bytes())
            return real_open(name, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", swap)
    with pytest.raises(ValueError):
        k._calendar(DAY, DAY)
    assert not archive.exists()


@pytest.mark.parametrize("filename", ["receipt.json", "frames.jsonl.gz"])
def test_archived_files_still_reject_hardlinks(archive, filename):
    _seed()
    assert k._capture(DAY, INV) == 0
    os.link(archive / filename, archive.parent / "alias")
    assert k._check(DUE) != 0


def test_catchup_and_old_missing_even_after_long_closure(archive, capsys):
    assert k._check(DUE - timedelta(seconds=1)) == 0
    assert k._check(DUE) != 0
    assert k._check(DUE + timedelta(hours=14)) != 0
    _write_calendar([("SSE", DAY + timedelta(days=i), i == 0) for i in range(11)])
    capsys.readouterr()
    assert k._check(DUE + timedelta(days=10)) != 0
    assert str(DAY) in capsys.readouterr().err
    assert not archive.exists()


@pytest.mark.parametrize("bad", ["missing", "stale", "source_time", "coverage_review"])
def test_gaps_are_retained_and_fail(archive, bad):
    db = _seed()
    cutoff = datetime.combine(DAY, k.TIMES[0])
    with closing(sqlite3.connect(db)) as con, con:
        if bad in {"missing", "stale"}:
            con.execute("DELETE FROM raw WHERE published_at<=?", (cutoff.isoformat(),))
            if bad == "stale":
                stamp = (cutoff - timedelta(seconds=31)).isoformat()
                con.executemany("INSERT INTO raw VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                [_row(stamp, name) for name in "AB"])
        elif bad == "source_time":
            con.execute("UPDATE raw SET at=? WHERE published_at=?",
                        ((cutoff + timedelta(seconds=1)).isoformat(), cutoff.isoformat()))
        else:
            con.execute("UPDATE raw SET symbol='D' WHERE symbol='B' AND published_at=?",
                        (cutoff.isoformat(),))
    assert k._capture(DAY, INV) == 2
    r = json.loads((archive / "receipt.json").read_bytes())
    assert r["status"] == "incomplete" and r["flagged"] == 1 and r["frames"][0]["flags"] == [bad]
    assert r["payload"] == "incomplete.jsonl.gz" and (archive / r["payload"]).is_file()
    assert not (archive / "frames.jsonl.gz").exists()
    assert k._check(DUE) != 0


@pytest.mark.parametrize("bad_at", [DAY.isoformat(), f"{DAY}T09:25:16"])
def test_invalid_source_time_cannot_be_relabelled_as_good(archive, bad_at):
    with closing(sqlite3.connect(_seed())) as con, con:
        con.execute("UPDATE raw SET at=? WHERE published_at=?", (bad_at, f"{DAY}T09:25:15"))
    assert k._capture(DAY, INV) == 2
    meta = archive / "receipt.json"
    r = json.loads(meta.read_bytes())
    assert r["frames"][0]["invalid_source"] == ["A", "B"]
    assert json.loads((archive / "quarantine.json").read_bytes()) == {"09:25:15": ["source_time"]}
    assert not (archive / "frames.jsonl.gz").exists()
    (archive / "incomplete.jsonl.gz").rename(archive / "frames.jsonl.gz")
    r.update(payload="frames.jsonl.gz", status="pending_review", flagged=0)
    r["frames"][0].update(flags=[], invalid_source=[])
    meta.write_text(json.dumps(r))
    assert k._check(DUE) == 2
    for offset in (1, 10):
        later = DAY + timedelta(days=offset)
        with pytest.raises(ValueError, match="隔离"):
            k._verify(DAY, later, later)
    # 即使再移走隔离记录，最近交易日的整帧回读仍须识别原件异常。
    (archive / "quarantine.json").rename(archive.parent / "moved.json")
    assert k._check(DUE) == 2


def test_old_receipt_must_include_raw_identity(archive):
    _seed()
    assert k._capture(DAY, INV) == 0
    meta = archive / "receipt.json"
    r = json.loads(meta.read_bytes())
    r["identity"] = {"last_rows": r["identity"]["last_rows"]}
    meta.write_text(json.dumps(r))
    with pytest.raises((KeyError, ValueError)):
        k._verify(DAY, DAY + timedelta(days=10), DAY + timedelta(days=10))


@pytest.mark.parametrize("bad", ["mode", "symlink", "hardlink", "sidecar", "schema", "space", "root"])
def test_refuse_unsafe_input_or_storage(archive, bad, monkeypatch):
    db = _seed()
    if bad == "mode":
        db.chmod(0o666)
    elif bad == "symlink":
        db.symlink_to(db.rename(db.with_suffix(".other")))
    elif bad == "hardlink":
        os.link(db, db.with_suffix(".other"))
    elif bad == "sidecar":
        Path(str(db) + "-journal").touch()
    elif bad == "schema":
        with closing(sqlite3.connect(db)) as con:
            con.execute("ALTER TABLE raw ADD COLUMN extra TEXT")
    elif bad == "root":
        k.DEST.chmod(0o750)
    else:
        monkeypatch.setattr(k, "MIN_FREE", 2**63)
    with pytest.raises(ValueError):
        k._capture(DAY, INV)
    assert not archive.exists()


@pytest.mark.parametrize("fault", ["clock", "calendar", "raw", "link"])
def test_no_receipt_on_partial_failure(archive, monkeypatch, fault):
    db = _seed()
    readback = k._readback

    def disrupt(*args):
        readback(*args)
        if fault == "clock":
            monkeypatch.setattr(k, "_now", lambda: NOW.replace(minute=9))
        elif fault == "calendar":
            _write_calendar([("SSE", DAY, False)])
        elif fault == "raw":
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE raw SET price=1")
        else:
            (archive / "receipt.json").write_bytes(b"existing")

    monkeypatch.setattr(k, "_readback", disrupt)
    with pytest.raises((ValueError, FileExistsError)):
        k._capture(DAY, INV)
    meta = archive / "receipt.json"
    assert (archive / "frames.jsonl.gz").stat().st_size > 0
    if fault == "link":
        assert meta.read_bytes() == b"existing"
    else:
        assert not meta.exists()
    if fault in ("raw", "link"):
        with pytest.raises(FileExistsError):
            k._capture(DAY, INV)


@pytest.mark.parametrize("bad", ["payload", "digest", "frame", "official", "mode", "trailing"])
def test_independent_check_rejects_tampering(archive, bad):
    _seed()
    assert k._capture(DAY, INV) == 0
    package = archive / "frames.jsonl.gz"
    meta = archive / "receipt.json"
    r = json.loads(meta.read_bytes())
    if bad == "payload":
        data = package.read_bytes()
        package.write_bytes(b"!" + data[1:])
    elif bad == "digest":
        r["payload_sha256"] = "0" * 64
    elif bad == "frame":
        r["frames"][0]["sha256"] = "0" * 64
    elif bad == "official":
        r["official"] = True
    elif bad == "mode":
        package.chmod(0o644)
    else:
        with gzip.open(package, "ab") as f:
            f.write(b"trailing")
        r.update(size=package.stat().st_size,
                 payload_sha256=hashlib.sha256(package.read_bytes()).hexdigest())
    meta.write_text(json.dumps(r))
    assert k._check(DUE) == 2


@pytest.mark.parametrize("action", ["capture", "check"])
def test_timer_service_and_failed_unit_alert(action):
    check = action == "check"
    name = "qsys-kpl-evidence" + ("-check" if check else "")
    root = Path("deploy/systemd")
    timer = (root / f"{name}.timer").read_text().splitlines()
    unit = (root / f"{name}.service").read_text().splitlines()
    clock = k.CHECK if check else k.START
    assert f"OnCalendar=*-*-* {clock} Asia/Shanghai" in timer
    assert f"Unit={name}.service" in timer and "WantedBy=timers.target" in timer
    assert "RandomizedDelaySec=0" in timer and "AccuracySec=1s" in timer
    assert ("Persistent=yes" if check else "Persistent=no") in timer
    assert "User=qsys-kpl-evidence" in unit and "UMask=0077" in unit
    assert "PrivateNetwork=yes" in unit and "ProtectSystem=strict" in unit
    assert ("ExecStart=/opt/qsys/components/limit-up-board/current/venv/bin/python "
            f"-I -B -m qsys.data.board.kpl_evidence {action}") in unit
    assert [s for s in unit if s.startswith("ReadWritePaths=")] == (
        [] if check else [f"ReadWritePaths={k.DEST}"])
    if not check:
        assert "TimeoutStartSec=165s" in unit and "TimeoutStopSec=4s" in unit
        assert datetime.combine(DAY, k.LATEST) + timedelta(seconds=169) < datetime.combine(DAY, k.END)
    findings = survey({"failed_units": [f"{name}.service"]})
    assert any(f.key == f"unit:{name}.service" and f.severity == Severity.CRITICAL for f in findings)


def test_main_requires_correct_sandbox_and_dispatches_both_actions(archive, monkeypatch):
    import pwd
    from types import SimpleNamespace

    _seed()
    k.RAW.chmod(0o750)
    monkeypatch.setattr(k.sys, "argv", ["kpl_evidence", "capture"])
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid()))
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    with pytest.raises(ValueError, match="身份"):
        k.main()
    monkeypatch.setenv("INVOCATION_ID", INV)
    # 仅隔离测试的 tmp 祖先可能是全员可写目录。生产固定从 /data 开始。
    safe = k._safe

    def checked(path, **kwargs):
        if path in k.DEST.parent.parents:
            return path.stat()
        return safe(path, **kwargs)

    monkeypatch.setattr(k, "_safe", checked)
    monkeypatch.setattr(os, "access", lambda path, mode: True)
    with pytest.raises(ValueError, match="挂载"):
        k.main()
    assert not archive.exists()
    monkeypatch.setattr(os, "access", lambda path, mode: path == k.DEST)
    monkeypatch.setattr(k, "_now", lambda: datetime(2027, 1, 3, 15, 5, 20, tzinfo=k.ZONE))
    assert k.main() == 0
    assert not archive.exists()
    monkeypatch.setattr(k, "_now", lambda: datetime(2027, 1, 4, 15, 5, 20, tzinfo=k.ZONE))
    assert k.main() == 0
    assert (k.DEST / "20270104" / "receipt.json").is_file()
    monkeypatch.setattr(k.sys, "argv", ["kpl_evidence", "check"])
    monkeypatch.setattr(k, "_now", lambda: DUE)
    with pytest.raises(ValueError, match="挂载"):
        k.main()
    monkeypatch.setattr(os, "access", lambda path, mode: False)
    assert k.main() == 0


def test_review_independent_single_frame_and_no_forward_fill(archive):
    db = _seed()
    assert k.REVIEW_FIRST == DAY and k.REVIEW_TIME == time(10, 15)
    assert k._capture(DAY, INV) == 0
    review = archive.parent / "review-20270104"
    assert stat.S_IMODE(review.stat().st_mode) == 0o700
    assert {p.name for p in review.iterdir()} == {"frames.jsonl.gz", "receipt.json"}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 and p.stat().st_nlink == 1 for p in review.iterdir())
    primary = json.loads((archive / "receipt.json").read_bytes())
    extra = json.loads((review / "receipt.json").read_bytes())
    assert len(primary["frames"]) == 73 and len(extra["frames"]) == 1
    for field in ("session", "identity", "invocation", "calendar_sha256", "script_sha256"):
        assert primary[field] == extra[field]
    assert extra["status"] == "pending_review" and extra["official"] is False
    assert extra["received_at"] is extra["available_at"] is None
    stamp = "2027-01-04T10:15:00"
    line = gzip.decompress((review / "frames.jsonl.gz").read_bytes())
    assert json.loads(line) == ["10:15:00", [list(_row(stamp, name)) for name in "AB"]]
    assert hashlib.sha256(line).hexdigest() == extra["frames"][0]["sha256"]
    db.unlink()
    assert k._check(DUE) == 0


def test_review_activation_uses_day_not_presence(archive, monkeypatch):
    _seed()
    monkeypatch.setattr(k, "REVIEW_FIRST", DAY + timedelta(days=1))
    assert k._capture(DAY, INV) == 0
    assert list(k.DEST.iterdir()) == [archive]
    assert k._check(DUE) == 0
    monkeypatch.setattr(k, "REVIEW_FIRST", DAY)
    assert k._check(DUE) == 2
    assert k._verify(DAY, DAY, DAY)["status"] == "pending_review"


@pytest.mark.parametrize("seconds", [30, 31])
def test_review_age_and_isolated_failure(archive, seconds):
    db = _seed()
    cutoff = datetime.combine(DAY, time(10, 15))
    stamp = (cutoff - timedelta(seconds=seconds)).isoformat()
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DELETE FROM raw WHERE published_at BETWEEN ? AND ?",
                    ((cutoff - timedelta(seconds=60)).isoformat(), cutoff.isoformat()))
        con.executemany("INSERT INTO raw VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        [_row(stamp, name) for name in "AB"])
    code = 0 if seconds == 30 else 2
    assert k._capture(DAY, INV) == k._check(DUE) == code
    assert k._verify(DAY, DAY, DAY)["status"] == "pending_review"
    review = archive.parent / "review-20270104"
    extra = json.loads((review / "receipt.json").read_bytes())
    assert extra["frames"][0]["published"] == stamp
    if seconds == 31:
        assert extra["status"] == "incomplete" and not (review / "frames.jsonl.gz").exists()
        assert json.loads((review / "quarantine.json").read_bytes()) == {"10:15:00": ["stale"]}
        with pytest.raises(FileExistsError):
            k._capture(DAY, INV)


@pytest.mark.parametrize("fault", [
    "invocation", "identity", "calendar_sha256", "script_sha256", "captured_at", "cutoff",
    "hardlink", "symlink", "permissions", "trailing", "primary_swap",
])
def test_review_rejects_invalid_pair(archive, monkeypatch, fault):
    _seed()
    assert k._capture(DAY, INV) == 0
    review = archive.parent / "review-20270104"
    package = review / "frames.jsonl.gz"
    meta = review / "receipt.json"
    data = json.loads(meta.read_bytes())
    if fault == "identity":
        data["identity"]["inode"] += 1
    elif fault in ("invocation", "calendar_sha256", "script_sha256"):
        data[fault] = "b" * len(data[fault])
    elif fault == "captured_at":
        data[fault] = (NOW + timedelta(seconds=10)).isoformat()
        main = archive / "receipt.json"
        primary = json.loads(main.read_bytes())
        primary["captured_at"] = (NOW + timedelta(seconds=20)).isoformat()
        main.write_text(json.dumps(primary))
    elif fault == "cutoff":
        data["frames"][0]["cutoff"] = "10:15:01"
    elif fault == "hardlink":
        os.link(package, review.parent / "alias")
    elif fault == "symlink":
        package.symlink_to(package.rename(review.parent / "other"))
    elif fault == "permissions":
        package.chmod(0o640)
    elif fault == "trailing":
        with gzip.open(package, "ab") as f:
            f.write(b"trailing")
        data.update(size=package.stat().st_size, payload_sha256=hashlib.sha256(package.read_bytes()).hexdigest())
    else:
        verify = k._verify

        def replace(*args, **kwargs):
            result = verify(*args, **kwargs)
            if kwargs.get("review"):
                main = archive / "receipt.json"
                saved = main.rename(archive.parent / "original")
                main.write_bytes(saved.read_bytes())
                main.chmod(0o600)
            return result

        monkeypatch.setattr(k, "_verify", replace)
    meta.write_text(json.dumps(data))
    assert k._check(DUE) == 2
    assert k._verify(DAY, DAY, DAY)["status"] == "pending_review"


@pytest.mark.parametrize("fault", ["after_start", "end", "raw", "calendar", "script", "space", "occupied"])
def test_review_failure_never_overwrites_primary(archive, monkeypatch, fault):
    db = _seed()
    review = archive.parent / "review-20270104"
    if fault == "occupied":
        review.mkdir()
        (review / "receipt.json").write_bytes(b"existing")
    readback = k._readback

    def disrupt(*args):
        readback(*args)
        if not review.exists():
            if fault == "after_start":
                monkeypatch.setattr(k, "_now", lambda: NOW.replace(minute=6))
            if fault == "space":
                monkeypatch.setattr(k, "MIN_FREE", 2**63)
            return
        if fault == "end":
            monkeypatch.setattr(k, "_now", lambda: NOW.replace(minute=9))
        elif fault == "raw":
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE raw SET price=1")
        elif fault == "calendar":
            _write_calendar([("SSE", DAY, False)])
        elif fault == "script":
            monkeypatch.setattr(k, "__file__", str(db))

    monkeypatch.setattr(k, "_readback", disrupt)
    if fault == "after_start":
        assert k._capture(DAY, INV) == k._check(DUE) == 0
    else:
        with pytest.raises((ValueError, FileExistsError)):
            k._capture(DAY, INV)
        if fault == "occupied":
            assert (review / "receipt.json").read_bytes() == b"existing"
        else:
            assert not (review / "receipt.json").exists()
    monkeypatch.setattr(k, "_readback", readback)
    assert k._verify(DAY, DAY, DAY)["status"] == "pending_review"


def test_review_clock_rollback_rejected_before_receipt(archive, monkeypatch):
    _seed()
    readback = k._readback
    monkeypatch.setattr(k, "_now", lambda: NOW.replace(second=50))

    def rewind(*args):
        readback(*args)
        if args[-1] == [time(10, 15)]:
            monkeypatch.setattr(k, "_now", lambda: NOW.replace(second=40))

    monkeypatch.setattr(k, "_readback", rewind)
    with pytest.raises(ValueError, match="早于主包封存"):
        k._capture(DAY, INV)
    assert (archive / "receipt.json").exists()
    assert not (archive.parent / "review-20270104" / "receipt.json").exists()
    assert k._check(DUE) == 2


@pytest.mark.parametrize("fault", ["quarantine", "permission"])
def test_primary_directory_change_during_review_fails(archive, monkeypatch, fault):
    _seed()
    assert k._capture(DAY, INV) == 0
    verify = k._verify

    def mutate(*args, **kwargs):
        result = verify(*args, **kwargs)
        if kwargs.get("review"):
            if fault == "quarantine":
                (archive / "quarantine.json").write_text("{}")
            else:
                archive.chmod(0o750)
        return result

    monkeypatch.setattr(k, "_verify", mutate)
    assert k._check(DUE) == 2


def test_review_cannot_predate_primary_directory_sync(archive, monkeypatch):
    _seed()
    sync, readback = k._sync_dir, k._readback
    monkeypatch.setattr(k, "_now", lambda: NOW.replace(second=40))

    def finish(path):
        sync(path)
        if path == archive and (path / "receipt.json").is_file():
            monkeypatch.setattr(k, "_now", lambda: NOW.replace(second=50))

    def rewind(*args):
        readback(*args)
        if args[-1] == [time(10, 15)]:
            monkeypatch.setattr(k, "_now", lambda: NOW.replace(second=45))

    monkeypatch.setattr(k, "_sync_dir", finish)
    monkeypatch.setattr(k, "_readback", rewind)
    with pytest.raises(ValueError, match="早于主包封存"):
        k._capture(DAY, INV)
    assert json.loads((archive / "receipt.json").read_bytes())["captured_at"] == NOW.replace(second=40).isoformat()
    assert not (archive.parent / "review-20270104" / "receipt.json").exists()
    assert k._check(DUE) == 2


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("fault", ["timeout", "rewind", "extra_link", "replace", "write", "payload", "sync"])
def test_unsealed_receipt_is_not_consumable(archive, monkeypatch, review, fault):
    _seed()
    out, _ = k._layout(DAY, review)
    sync = k._sync_dir
    final = out / "receipt.json"
    staged = out / "receipt.part"

    def interrupt(path):
        sync(path)
        if path != out or not final.exists():
            return
        if fault == "timeout":
            monkeypatch.setattr(k, "_now", lambda: NOW.replace(minute=9))
        elif fault == "rewind":
            monkeypatch.setattr(k, "_now", lambda: NOW.replace(second=19))
        elif fault == "extra_link":
            os.link(final, out.parent / "alias")
        elif fault == "replace":
            final.unlink()
            final.write_bytes(staged.read_bytes())
        elif fault == "write":
            final.write_bytes(b"{}")
        elif fault == "payload":
            payload = out / "frames.jsonl.gz"
            data = payload.read_bytes()
            payload.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        else:
            raise OSError("同步中断")

    monkeypatch.setattr(k, "_sync_dir", interrupt)
    with pytest.raises((ValueError, OSError)):
        k._capture(DAY, INV)
    assert staged.exists() and final.exists()
    with pytest.raises(ValueError, match="非完整归档"):
        k._verify(DAY, DAY, DAY, review=review)
    assert k._check(DUE) == 2
    if review:
        assert k._verify(DAY, DAY, DAY)["invocation"] == INV
    else:
        assert not k._layout(DAY, True)[0].exists()


@pytest.mark.parametrize("review", [False, True])
def test_post_commit_sync_failure_is_not_task_success(archive, monkeypatch, review):
    _seed()
    out, _ = k._layout(DAY, review)
    sync = k._sync_dir

    def fail_last_sync(path):
        if path == out and (path / "receipt.json").exists() and not (path / "receipt.part").exists():
            raise OSError("磁盘异常")
        sync(path)

    monkeypatch.setattr(k, "_sync_dir", fail_last_sync)
    with pytest.raises(OSError, match="可见但持久化未确认"):
        k._capture(DAY, INV)
    assert k._verify(DAY, DAY, DAY, review=review)["invocation"] == INV
    assert k._check(DUE) == (0 if review else 2)
    with pytest.raises(FileExistsError):
        k._capture(DAY, INV)
