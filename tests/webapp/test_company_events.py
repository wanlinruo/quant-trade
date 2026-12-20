from datetime import timedelta
import os

from fastapi.testclient import TestClient
import pytest

from qsys.data.events.snapshot import CURRENT, CompanyEvents, clock, publish, read, writer
from qsys.data.events.sources import collect_batches
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.live_kill_status import LiveKillReader


def sample(age=0):
    at = clock() - timedelta(hours=age)
    batches = list(collect_batches(lambda *args: [], at.date(), [], lambda: at))
    return CompanyEvents(schema_version=1, created=at, batches=batches, scan=None, scan_error="行情批次缺失")


def test_api_is_read_only_and_time_bound(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("QSYS_EVENTS_ROOT", str(root))
    app = create_app(WebappDeps(live_kill=LiveKillReader(None, None)))
    uri = "/api/app/company-events"
    with TestClient(app) as c, writer(root) as fd:
        assert "reason" in c.get(uri).json()
        publish(root, fd, sample(15))
        assert "reason" in c.get(uri).json()
        view = sample()
        publish(root, fd, view)
        res = c.get(uri)
        assert res.headers["cache-control"] == "no-store"
        assert res.json() == view.model_dump(mode="json")
        assert "reason" in c.get(uri + "?day=2026-12-16").json()
        assert c.post(uri).status_code == 405
        assert len(list(root.glob("*.json"))) == 3
        with pytest.raises(BlockingIOError):
            with writer(root):
                pytest.fail("并发写入")
        (root / CURRENT).write_bytes(b"invalid")
        assert "reason" in c.get(uri).json()


def test_path_checks_and_old_version_survives(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    with writer(root) as fd:
        original = sample(1)
        publish(root, fd, original)
        def fail(*args):
            raise OSError("write failed")
        monkeypatch.setattr(os, "replace", fail)
        with pytest.raises(OSError):
            publish(root, fd, sample())
        assert read(root) == original
        path = root / CURRENT
        path.chmod(0o666)
        with pytest.raises(ValueError):
            read(root)
        path.unlink()
        path.symlink_to(next(p for p in root.glob("*.json") if p != path))
        with pytest.raises(OSError):
            read(root)
        with pytest.raises(OSError):
            publish(root, fd, sample())
        assert path.is_symlink()
