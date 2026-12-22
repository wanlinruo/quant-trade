"""真实文件换代、CLI 写入边界与旧证据恢复。"""

import fcntl
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pytest

from qsys.data import catalog_verify_cli as catalog, schema
from qsys.data.catalog.health import HealthStatus
from qsys.data.catalog.verification import VerificationSummary
from qsys.data.pipeline import sector_epoch as epoch, sector_files as files
from qsys.data.storage import Warehouse
from qsys.ops import services
from tests.data.pipeline.test_sector_epoch import CAT, DAY, END, LATE, START, SYNC, attempt, clock
from tests.scripts.test_catalog_verify_cli import _Calendar, _health

METRIC = "20261216T194000000000"
HEALTH = "cutover-20261216T194001000000"


def replace(path):
    tmp = path.with_suffix(".new")
    tmp.write_bytes(path.read_bytes())
    info = path.stat()
    os.utime(tmp, ns=(info.st_atime_ns, info.st_mtime_ns))
    tmp.replace(path)


def switch_back(link):
    original = link.readlink()
    other = original.with_name("b" * 40)
    other.mkdir()
    link.unlink()
    link.symlink_to(other)
    link.unlink()
    link.symlink_to(original)


def table(name, *ids):
    return pa.Table.from_pylist([{"run_id": key} for key in ids], schema=schema.ALL[name])


@dataclass
class Setup:
    root: Path
    patch: pytest.MonkeyPatch

    def install(self, service):
        prefix = files._RELEASES[service][0].resolve() / "venv"
        self.patch.setattr(files, "sys", SimpleNamespace(prefix=str(prefix)))
        self.patch.setattr(files, "__file__", str(prefix / "sector_files.py"))

    def sync(self, change=None):
        self.install(SYNC)
        clock(self.patch, START)
        with services.ServiceRun.open(epoch._RUNS / SYNC, SYNC) as run:
            with run.step("确定交易日") as step:
                step.detail = DAY.isoformat()
            run.session = DAY
            epoch.invalidate(run)
            before = files.begin_sync(run)
            if change:
                change()
            record = attempt()
            with run.step("增量验证", table="metric_checks") as last:
                last.progress = record["steps"][-1]["progress"]
            files.finish_sync(run, before)
        # 与 test_sector_epoch 相同，只补齐外围业务步骤，保留真实首步和落盘的附证。
        saved = json.loads(run.path.read_bytes())
        record["pid"] = os.getpid()
        record["steps"][0] = saved["steps"][0]
        run.path.write_text(json.dumps(record).replace(record["run_id"], run.run_id))
        return run.path

    def catalog(self, change=None, *, empty=False, bad_id=False):
        self.install(CAT)
        clock(self.patch, LATE)
        self.patch.setattr(catalog, "load_trading_calendar", lambda _: _Calendar())
        self.patch.setattr(_Calendar, "is_trading_day", lambda *_: True)

        def check(wh, day, **kwargs):
            ids = [METRIC] if empty else ["old", METRIC]
            wh.write("metric_checks", table("metric_checks", *ids), year=DAY.year)
            if change:
                change()
            return VerificationSummary(day, METRIC if not bad_id else "other", 1, 0, 1, ())

        def refresh(wh, day, config):
            for name in files._CHECKS[1:]:
                wh.write(name, table(name, "old", HEALTH), year=DAY.year)
            return _health(HealthStatus.GREEN)

        self.patch.setattr(catalog, "verify_session", check)
        self.patch.setattr(catalog, "refresh_session_health", refresh)
        assert catalog.main(["--day", DAY.isoformat(), "--warehouse", str(epoch._WAREHOUSE),
                             "--service-runs", str(epoch._RUNS / CAT),
                             "--service-runs-input", str(epoch._RUNS)]) == 0
        record, = (epoch._RUNS / CAT).rglob("*.json")
        data = json.loads(record.read_bytes())
        assert data["status"] == "warning"
        return data["steps"][0]["progress"]

    def file(self, name="bar_daily"):
        return Warehouse(epoch._WAREHOUSE).path_for(name, DAY.year)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    wh = root / "wh"
    runs = root / "runs"
    releases = {}
    for name in (SYNC, CAT):
        (runs / name).mkdir(parents=True)
        folder = root / name / "releases"
        target = folder / ("a" * 40)
        (target / "venv").mkdir(parents=True)
        link = root / name / "current"
        link.symlink_to(target)
        releases[name] = link, folder
    monkeypatch.setattr(files, "_RELEASES", releases)
    monkeypatch.setattr(files, "_LOCK", root / "lock")
    monkeypatch.setattr(epoch, "_WAREHOUSE", wh)
    monkeypatch.setattr(epoch, "_RUNS", runs)
    if sys.platform != "linux":  # fdinfo 只在 Linux CI 和实际节点验证
        monkeypatch.setattr(files, "_exclusive", lambda _: 3)
    for name in (*files._DATA, *files._CHECKS):
        Warehouse(wh).write(name, table(name, "old"), year=None if name == "security_name_history" else DAY.year)
    Warehouse(wh).write("metric_checks", table("metric_checks", "old"), year=2025)
    (root / "backup").hardlink_to(wh / "metric_checks/year=2025/part.parquet")
    files._LOCK.touch()
    return Setup(root, monkeypatch)


@pytest.fixture
def writer(setup):
    with files._LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield setup


@pytest.fixture
def completed(setup):
    with files._LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        setup.sync()
        assert setup.catalog()["sector_files"]["ids"]["metric_checks"] == METRIC
    with files.read_snapshot(DAY, END) as pair:
        assert pair.catalog_status == "warning"
    return setup


def rejected():
    with pytest.raises(epoch.EpochUnavailable):
        with files.read_snapshot(DAY, END):
            pytest.fail("不得接受不匹配的清单")


@pytest.mark.parametrize("fault", [
    "same", "directory", "historical", "marker", "release", "symlink", "missing", "lock", "record",
])
def test_old_snapshot_rejected_after_restore(completed, fault):
    path = completed.file()
    with files._LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if fault == "same":
            replace(path)
        elif fault == "directory":
            moved = epoch._WAREHOUSE.rename(completed.root / "copy")
            epoch._WAREHOUSE.mkdir()
            epoch._WAREHOUSE.rmdir()
            time.sleep(0.01)
            moved.rename(epoch._WAREHOUSE)
        elif fault == "historical":
            replace(epoch._WAREHOUSE / "metric_checks/year=2025/part.parquet")
        elif fault == "marker":
            replace(epoch._marker(epoch._RUNS / CAT, CAT))
        elif fault == "release":
            switch_back(files._RELEASES[SYNC][0])
        elif fault == "symlink":
            moved = path.rename(completed.root / "renamed")
            path.symlink_to(moved)
        elif fault == "missing":
            path.unlink()
        elif fault == "lock":
            replace(files._LOCK)
        else:
            replace(next((epoch._RUNS / SYNC).rglob("*.json")))
    rejected()


def test_lock_and_uncooperative_writer_during_read(completed):
    with files._LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rejected()
    with pytest.raises(epoch.EpochUnavailable):
        with files.read_snapshot(DAY, END):
            replace(completed.file("metric_checks"))
    rejected()


@pytest.mark.parametrize("fault", ["before", "business", "overwritten", "empty", "id", "release", "old"])
def test_catalog_does_not_reseal_changed_inputs(writer, fault):
    writer.sync()
    change = None
    if fault == "before":
        replace(writer.file())
    if fault == "business":
        change = lambda: replace(writer.file())
    if fault == "overwritten":
        change = lambda: replace(writer.file("metric_checks"))
    if fault == "release":
        change = lambda: switch_back(files._RELEASES[CAT][0])
    if fault == "old":
        change = lambda: replace(epoch._WAREHOUSE / "metric_checks/year=2025/part.parquet")
    assert "sector_files" not in writer.catalog(change, empty=fault == "empty", bad_id=fault == "id")


def test_switch_back_during_sync_and_n_minus_one(writer):
    p = writer.sync(lambda: switch_back(files._RELEASES[CAT][0]))
    assert "sector_files" not in json.loads(p.read_bytes())["steps"][0]["progress"]
    assert "sector_files" not in writer.catalog()


def test_observation_error_does_not_block_real_writes(writer, monkeypatch):
    writer.sync()
    monkeypatch.setattr(files.pq, "read_metadata", lambda _: (_ for _ in ()).throw(OSError()))
    assert "sector_files" not in writer.catalog()
    assert files.pq.ParquetFile(writer.file("metric_checks")).metadata.num_rows == 2


def test_second_catalog_needs_new_sync(completed):
    with files._LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert "sector_files" not in completed.catalog()
    rejected()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux 生产 flock FD")
def test_lock_proof_requires_granted_whole_file_exclusive(setup):
    with files._LOCK.open("rb") as lock:
        for state in (fcntl.LOCK_UN, fcntl.LOCK_SH):
            fcntl.flock(lock, state)
            with pytest.raises(epoch.EpochUnavailable):
                files._exclusive(files._lock_identity())
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert files._exclusive(files._lock_identity()) == lock.fileno()


def test_missing_lock_and_mismatched_running_release(writer, monkeypatch):
    monkeypatch.setattr(writer, "install", lambda _: None)
    path = writer.sync()
    assert "sector_files" not in json.loads(path.read_bytes())["steps"][0]["progress"]
    assert "sector_files" not in writer.catalog()
    files._LOCK.unlink()
    rejected()
    assert not files._LOCK.exists()


def test_real_write_error_keeps_original_failure(writer, monkeypatch):
    writer.sync()

    def reject(*args, **kwargs):
        raise OSError("write failed")

    monkeypatch.setattr(Warehouse, "write", reject)
    with pytest.raises(OSError, match="write failed"):
        writer.catalog()
    record = json.loads(next((epoch._RUNS / CAT).rglob("*.json")).read_bytes())
    assert record["status"] == "failed"
    assert "sector_files" not in record["steps"][0]["progress"]


def test_warehouse_scope_matches_actual_reader():
    from qsys.webapp.queries.sector_archive import _DATASETS
    assert set(files._DATA) | {"metric_checks"} == set(_DATASETS)


def test_new_sync_and_catalog_recover_after_rebuild(completed):
    with files._LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        replace(completed.file())
        # 新一轮重写同步及质检夹具的初始分区。
        for name in files._CHECKS:
            Warehouse(epoch._WAREHOUSE).write(name, table(name, "new"), year=DAY.year)
        completed.sync()
        assert "sector_files" in completed.catalog()
    with files.read_snapshot(DAY, END) as pair:
        assert pair.catalog_status == "warning"
