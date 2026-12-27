import gzip
import hashlib
import json
import os
from datetime import datetime
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from scripts import auction_capture as app
from scripts import install_auction_capture as setup


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(app.shutil, "disk_usage", lambda _: Mock(free=app.MIN_FREE))
    return app.Archive(tmp_path, datetime(2026, 12, 28, tzinfo=app.CST), {"600000.SH"}, False)


def test_raw_time_and_book_are_preserved(archive, tmp_path):
    row = dict(time=archive.start, volume=0, amount=0, lastPrice=0, lastClose=10,
               **{key: [1, 2, 3, 4, 5] for key in app.BOOK})
    ns = archive.start * 1000000 + 8
    archive.add(ns, {"600000.SH": row, "000001.SH": row, "399001.SZ": row,
                     "600001.SH": dict(row, time=archive.start - 1),
                     "920001.BJ": dict(row, time=archive.start + 660000)})
    archive.add(ns + 60000000000, {"000001.SZ": row})
    archive.flush()
    assert archive.stats["stale"] == 2 and archive.stats["rows"] == 2
    assert len(archive.parts) == 2
    part = archive.parts[0]
    raw = (tmp_path / part["file"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == part["sha256"]
    assert json.loads(gzip.decompress(raw)) == [ns, "600000.SH", row]
    summary = app.coverage({"600000.SH", "920001.BJ"}, archive.latest)
    assert summary["BJ"]["missing"] == ["920001.BJ"]
    assert summary["SZ"]["extra"] == ["000001.SZ"]


def test_no_overwrite_or_partial_success(archive, tmp_path, monkeypatch):
    path = tmp_path / "sealed"
    app.seal(path, b"first")
    with pytest.raises(FileExistsError):
        app.seal(path, b"changed")
    assert path.read_bytes() == b"first"
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError))
    with pytest.raises(OSError):
        app.seal(tmp_path / "new", b"partial")
    assert not (tmp_path / "new").exists()
    assert (tmp_path / "new.partial").exists()


def test_low_disk_no_write(tmp_path, monkeypatch):
    monkeypatch.setattr(app.shutil, "disk_usage", lambda _: Mock(free=app.MIN_FREE - 1))
    with pytest.raises(OSError):
        app.seal(tmp_path / "data", b"x")
    assert not list(tmp_path.iterdir())


def test_reject_untrusted_payload(tmp_path):
    source = tmp_path.resolve() / "app"
    source.write_bytes(b"test")
    digest = hashlib.sha256(b"test").hexdigest()
    with pytest.raises(ValueError):
        setup.payload(source, "0" * 64)
    assert setup.payload(source, digest) == b"test"
    os.link(source, tmp_path / "other")
    with pytest.raises(ValueError):
        setup.payload(source, digest)


@pytest.mark.parametrize("probe", [False, True])
def test_new_task_is_disabled_and_bounded(probe):
    task = ET.fromstring(setup.task_xml(probe))
    assert task.findtext("{*}Settings/{*}Enabled") == "false"
    assert task.findtext("{*}Settings/{*}MultipleInstancesPolicy") == "IgnoreNew"
    assert task.findtext(".//{*}UserId") == "S-1-5-19"
    assert task.findtext(".//{*}ExecutionTimeLimit") == ("PT1M" if probe else "PT15M")
    assert ("--probe" in task.findtext(".//{*}Arguments")) == probe
    assert (task.find(".//{*}CalendarTrigger") is None) == probe


def test_queue_overload_and_stale_drain(archive, monkeypatch):
    inbox = app.Inbox()
    monkeypatch.setattr(app.time, "time_ns", lambda: 1)
    inbox.receive({"600000.SH": {}})
    inbox.receive(dict.fromkeys(range(48000)))
    assert inbox.overflow and inbox.count == 1
    monkeypatch.setattr(app.time, "time_ns", lambda: 6_000_000_000)
    with pytest.raises(RuntimeError, match="slow consumer"):
        inbox.consume(archive)
    assert archive.stats["rows"] == 0


def test_market_requires_intersection():
    assert not app.STOCK.fullmatch("890001.BJ")
    expected = {"600000.SH", "000001.SZ", "920001.BJ"}
    actual = {"600000.SH", "000001.SZ", "920002.BJ"}
    with pytest.raises(RuntimeError, match="missing market"):
        app.check_markets(app.coverage(expected, actual))


def test_install_fails_closed_before_writing_and_on_partial_registration(tmp_path, monkeypatch):
    source = tmp_path.resolve() / "auction_capture.py"
    source.write_bytes(b"example")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    root = source.parent / "output"
    monkeypatch.setattr(setup, "ROOT", root)
    monkeypatch.setattr(setup, "PYTHON", source)
    monkeypatch.setattr(setup, "run", lambda *a: b"unknown")
    with pytest.raises(ValueError, match="unknown task"):
        setup.install(source, digest, "a" * 40)
    assert not root.exists()

    def partial(*args):
        if "-Command" in args:
            return b"absent"
        if "/Create" in args and setup.TASK + "-probe" in args:
            raise OSError("register probe")
        return setup.task_xml(False).encode("utf-16")

    monkeypatch.setattr(setup, "run", partial)
    with pytest.raises(OSError, match="register probe"):
        setup.install(source, digest, "a" * 40)
    assert not (root / "installed.json").exists()
    assert setup.TASK in json.loads((root / "failed.json").read_text())


def test_unexpected_task_is_never_modified(tmp_path, monkeypatch):
    source = tmp_path.resolve() / "auction_capture.py"
    source.write_bytes(b"example")
    root = source.parent / "output"
    monkeypatch.setattr(setup, "ROOT", root)
    monkeypatch.setattr(setup, "PYTHON", source)
    calls = []

    def replaced(*args):
        calls.append(args)
        if "-Command" in args:
            return b"absent"
        return b"<Task><Settings><Enabled>true</Enabled></Settings></Task>"

    monkeypatch.setattr(setup, "run", replaced)
    with pytest.raises(ValueError, match="not disabled"):
        setup.install(source, hashlib.sha256(source.read_bytes()).hexdigest(), "a" * 40)
    assert not any("/Change" in call for call in calls)
    assert (root / "failed.json").is_file()
