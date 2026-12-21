"""#881 真实受管入口、跨写者绑定、N-1 和失败关闭。"""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from qsys.data import catalog_verify_cli as catalog, tushare_sync_cli as sync
from qsys.data.catalog.health import HealthStatus
from qsys.data.catalog.verification import VerificationSummary
from qsys.data.pipeline import sector_epoch as epoch
from qsys.ops import services
from tests.data.pipeline.test_sync_attempts import DAY, START, attempt
from tests.scripts.test_catalog_verify_cli import _Calendar, _health

SYNC = "tushare-sync"
CAT = "catalog-verify"
LATE = START + timedelta(minutes=40)
END = START + timedelta(hours=1)


def clock(monkeypatch, when):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return when
    monkeypatch.setattr(services, "datetime", Clock)


def marker(root, service=SYNC):
    return root / service / f".sector-{service}.epoch"


def configure(monkeypatch, root):
    argv = ["sync", "--day", DAY.isoformat(), "--warehouse", str(root / "wh"),
            "--service-runs", str(root / SYNC)]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sync, "load_tushare_config", lambda _: SimpleNamespace(token="fixture"))
    monkeypatch.setattr(sync, "TushareClient", lambda *_: object())
    monkeypatch.setattr(sync, "TushareProvider", lambda *_: object())
    clock(monkeypatch, START)


def completed_sync(root, monkeypatch, start=START):
    clock(monkeypatch, start)
    with services.ServiceRun.open(root / SYNC, SYNC) as run:
        with run.step("确定交易日") as step:
            step.detail = str(DAY)
        run.session = DAY
        epoch.invalidate(run)
    # 使用多轮校验器的同批次夹具补齐外围步骤，保留实际生成的首步凭证。
    record = attempt(start)
    record["pid"] = os.getpid()
    record["steps"][0]["progress"] = step.progress
    run.path.write_text(json.dumps(record).replace(f"{SYNC}-{start:%H%M%S}-123", run.run_id))
    return run.path


def verify(root, monkeypatch, *, when=LATE, warning=False):
    clock(monkeypatch, when)
    monkeypatch.setattr(catalog, "load_trading_calendar", lambda _: _Calendar())
    monkeypatch.setattr(_Calendar, "is_trading_day", lambda *_: True)
    monkeypatch.setattr(catalog, "refresh_session_health", lambda *_: _health(HealthStatus.GREEN))

    def check(*args, **kwargs):
        bound = json.loads(marker(root, CAT).read_bytes())
        assert bound["service"] == CAT and bound["session"] == str(DAY)
        with pytest.raises(epoch.EpochUnavailable):
            epoch.read_pair(root, DAY, END)
        return VerificationSummary(DAY, "test", 3, 0, int(warning), ())

    monkeypatch.setattr(catalog, "verify_session", check)
    assert catalog.main(["--day", str(DAY), "--warehouse", str(root / "wh"),
                         "--service-runs", str(root / CAT), "--service-runs-input", str(root)]) == 0


def test_rewrite_identical_sync_requires_fresh_catalog(tmp_path, monkeypatch):
    root = tmp_path
    completed_sync(root, monkeypatch)
    verify(root, monkeypatch, warning=True)
    first = epoch.read_pair(root, DAY, END)
    assert first.catalog_status == "warning"
    assert first.sync_sha256 == hashlib.sha256(marker(root).read_bytes()).hexdigest()
    completed_sync(root, monkeypatch)  # 时间、PID 和业务输入都相同
    assert first.sync_sha256 != hashlib.sha256(marker(root).read_bytes()).hexdigest()
    with pytest.raises(epoch.EpochUnavailable):
        epoch.read_pair(root, DAY, END)
    verify(root, monkeypatch)
    second = epoch.read_pair(root, DAY, END)
    assert second.catalog_status == "succeeded" and second != first


def test_missing_sync_allows_catalog_without_binding(tmp_path, monkeypatch):
    verify(tmp_path, monkeypatch)
    assert json.loads(marker(tmp_path, CAT).read_bytes())["sync_sha256"] is None
    with pytest.raises(epoch.EpochUnavailable):
        epoch.read_pair(tmp_path, DAY, END)


def test_same_second_is_not_ordered(tmp_path, monkeypatch):
    completed_sync(tmp_path, monkeypatch)
    verify(tmp_path, monkeypatch, when=START + timedelta(minutes=6))
    with pytest.raises(epoch.EpochUnavailable):
        epoch.read_pair(tmp_path, DAY, END)


def test_sync_rotates_before_first_write_and_failure_does_not_restore(tmp_path, monkeypatch):
    completed_sync(tmp_path, monkeypatch)
    verify(tmp_path, monkeypatch)
    old = marker(tmp_path).read_bytes()
    configure(monkeypatch, tmp_path)

    def fail(provider, wh, day, run, **kwargs):
        current = marker(tmp_path).read_bytes()
        assert current != old
        assert json.loads(current) == json.loads(run.path.read_bytes())["steps"][0]["progress"]["sector_epoch"]
        assert marker(tmp_path).stat().st_mode & 0o777 == 0o640
        raise RuntimeError("partial")

    monkeypatch.setattr(sync, "sync", fail)
    with pytest.raises(RuntimeError, match="partial"):
        sync.main()
    assert marker(tmp_path).read_bytes() != old
    with pytest.raises(epoch.EpochUnavailable):
        epoch.read_pair(tmp_path, DAY, END)


@pytest.mark.parametrize("fault", ["record", "fsync", "directory", "replace", "alias", "link"])
def test_persistence_failure_prevents_first_business_write(tmp_path, monkeypatch, fault):
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(sync, "sync", lambda *a, **kw: pytest.fail("不应写仓库"))
    target = marker(tmp_path)
    target.parent.mkdir()
    if fault == "record":
        monkeypatch.setattr(services.ServiceRun, "_save", lambda *_: None)
    elif fault in ("fsync", "directory"):
        real = os.fsync
        def fail(fd):
            if fault == "fsync" or epoch.stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("forced")
            real(fd)
        monkeypatch.setattr(os, "fsync", fail)
    elif fault == "replace":
        real = os.replace
        def reject(src, dst):
            if dst == target:
                raise OSError("forced")
            return real(src, dst)
        monkeypatch.setattr(os, "replace", reject)
    else:
        outside = tmp_path / "other"
        outside.write_bytes(b"original")
        (target.symlink_to if fault == "alias" else target.hardlink_to)(outside)
    with pytest.raises((OSError, epoch.EpochUnavailable)):
        sync.main()
    assert not (tmp_path / "wh").exists()
    assert not list(target.parent.glob("*.tmp"))
    if fault in ("alias", "link"):
        assert outside.read_bytes() == b"original"


def test_production_paths_are_bound_in_both_directions(tmp_path, monkeypatch):
    wh = tmp_path / "production"
    runs = tmp_path / "receipts"
    wh.mkdir()
    (runs / SYNC).mkdir(parents=True)
    (runs / CAT).mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(wh)
    monkeypatch.setattr(epoch, "_WAREHOUSE", wh)
    monkeypatch.setattr(epoch, "_RUNS", runs)
    epoch.validate_roots(wh, runs / SYNC, SYNC)
    epoch.validate_roots(wh, runs / CAT, CAT, runs)
    for warehouse, out in [(tmp_path, runs / SYNC), (wh, tmp_path), (wh, runs / CAT),
                           (wh / "part", runs / SYNC), (alias, runs / SYNC)]:
        with pytest.raises(epoch.EpochUnavailable):
            epoch.validate_roots(warehouse, out, SYNC)
    with pytest.raises(epoch.EpochUnavailable):
        epoch.validate_roots(wh, runs / CAT, CAT, tmp_path)


def test_changed_during_read_and_skipped_step_rejected(tmp_path, monkeypatch):
    completed_sync(tmp_path, monkeypatch)
    verify(tmp_path, monkeypatch)
    before = epoch.read_pair(tmp_path, DAY, END)
    orig = epoch._read
    def race(path, *args):
        data = orig(path, *args)
        if path == marker(tmp_path, CAT):
            marker(tmp_path).write_bytes(b"{}")
        return data
    raw = marker(tmp_path).read_bytes()
    with monkeypatch.context() as m:
        m.setattr(epoch, "_read", race)
        with pytest.raises(epoch.EpochUnavailable):
            epoch.read_pair(tmp_path, DAY, END)
    marker(tmp_path).write_bytes(raw)
    assert before == epoch.read_pair(tmp_path, DAY, END)
    path, = (tmp_path / CAT).rglob("*.json")
    record = json.loads(path.read_bytes())
    record["steps"][1]["status"] = "skipped"
    path.write_text(json.dumps(record))
    with pytest.raises(epoch.EpochUnavailable):
        epoch.read_pair(tmp_path, DAY, END)


def test_crash_does_not_revive_old_epoch(tmp_path, monkeypatch):
    completed_sync(tmp_path, monkeypatch)
    verify(tmp_path, monkeypatch)
    original = epoch.read_pair(tmp_path, DAY, END)
    script = """
import os, sys
from datetime import date
from pathlib import Path
from qsys.ops.services import ServiceRun
from qsys.data.pipeline.sector_epoch import invalidate
with ServiceRun.open(Path(sys.argv[1]), "tushare-sync") as run:
    run.session = date.fromisoformat(sys.argv[2])
    with run.step("确定交易日") as step:
        step.detail = sys.argv[2]
    invalidate(run)
    os._exit(18)
"""
    proc = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path / SYNC), str(DAY)], timeout=30)
    assert proc.returncode == 18
    assert hashlib.sha256(marker(tmp_path).read_bytes()).hexdigest() != original.sync_sha256
    with pytest.raises(epoch.EpochUnavailable):
        epoch.read_pair(tmp_path, DAY, END)


def test_catalog_skipped_by_running_sync_preserves_marker(tmp_path, monkeypatch):
    completed_sync(tmp_path, monkeypatch)
    verify(tmp_path, monkeypatch)
    old = marker(tmp_path, CAT).read_bytes()
    monkeypatch.setattr(catalog, "load_runs", lambda *_: [{"service": SYNC, "run_id": "busy"}])
    monkeypatch.setattr(catalog, "effective_status", lambda *a, **kw: "running")
    verify(tmp_path, monkeypatch, when=LATE + timedelta(minutes=1))
    assert marker(tmp_path, CAT).read_bytes() == old


def test_catalog_publication_error_prevents_verification(tmp_path, monkeypatch):
    completed_sync(tmp_path, monkeypatch)
    def deny(*args):
        raise OSError("publication failed")
    monkeypatch.setattr(epoch, "_publish", deny)
    with pytest.raises(OSError, match="publication failed"):
        verify(tmp_path, monkeypatch)
    assert not marker(tmp_path, CAT).exists()
    record, = (tmp_path / CAT).rglob("*.json")
    assert json.loads(record.read_bytes())["status"] == "failed"
