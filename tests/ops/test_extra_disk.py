"""#126 研究盘必须独立于系统盘、数据盘和服务沙箱的只读视图。"""
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from qsys.ops import infra_watch as watch
from qsys.ops import ops_snapshot, service_checks, storage, storage_report_cli
from qsys.ops.alert_keys import KEYS
from qsys.ops.storage import GIB, DiskStatus

UUID = "12345678-1234-1234-1234-123456789abc"
MOUNT = "178 30 253:32 / /data/qsys-extra rw,relatime shared:138 - ext4 /dev/vdc rw"


@pytest.fixture
def host(monkeypatch):
    dev = os.makedev(253, 32)
    files = {"/etc/fstab": f"UUID={UUID} /data/qsys-extra ext4 defaults,nofail 0 2",
             "/proc/1/mountinfo": MOUNT}
    devices = {"/": SimpleNamespace(st_dev=1), "/data/qsys": SimpleNamespace(st_dev=2),
               "/data/qsys-extra": SimpleNamespace(st_dev=dev),
               f"/dev/disk/by-uuid/{UUID}": SimpleNamespace(st_rdev=dev, st_mode=stat.S_IFBLK)}
    original = Path.stat
    monkeypatch.setattr(Path, "read_text", lambda p: files[str(p)])
    monkeypatch.setattr(Path, "stat", lambda p, **kw: devices.get(str(p)) or original(p, **kw))
    monkeypatch.setattr(Path, "resolve", lambda p, **kw: p)
    monkeypatch.setattr(storage, "disk_status", lambda p: DiskStatus(100 * GIB, 85 * GIB, 14 * GIB))
    return files, devices


def test_healthy_mount_low_space_is_reported_separately(host):
    disk = storage.extra_disk_status()
    assert disk.free == 14 * GIB
    row, missing = ops_snapshot.extra_disk_row()
    assert row["state"] == "warning" and row["used_bytes"] == 85 * GIB and not missing
    report = storage_report_cli._extra_report()
    assert report["level"] == "warn" and report["expansion_review_required"]
    ctx = SimpleNamespace(storage_base=Path("/data/qsys"))
    assert service_checks._extra_disk_capacity(ctx).status == service_checks.WARN


@pytest.mark.parametrize("line", ["", MOUNT + "\n" + MOUNT, MOUNT.replace("253:32", "253:16"),
                                  MOUNT.replace(" / ", " /sub "), MOUNT.replace("rw,", "ro,"),
                                  MOUNT[:-2] + "ro", MOUNT.replace("ext4", "tmpfs")])
def test_bad_mount_never_reports_fallback_space(host, line):
    host[0]["/proc/1/mountinfo"] = line
    row, missing = ops_snapshot.extra_disk_row()
    assert row["state"] == "unknown" and row["free_bytes"] is None and "disk_extra" in missing
    report = storage_report_cli._extra_report()
    assert report["level"] == "unknown" and report["free"] is None
    ctx = SimpleNamespace(storage_base=Path("/data/qsys"))
    assert service_checks._extra_disk_capacity(ctx).status == service_checks.BAD


def test_uuid_and_visible_device_must_match(host):
    files, devices = host
    devices["/data/qsys-extra"] = devices["/"]
    with pytest.raises(OSError, match="采集路径"):
        storage.extra_disk_status()
    files["/etc/fstab"] = ""
    with pytest.raises(OSError, match="UUID"):
        storage.extra_disk_status()


def test_capacity_stays_open_through_mount_failure():
    tracker = watch.EdgeTracker()

    def update(**reading):
        return tracker.update(watch.survey(reading), unobserved=watch.unobserved_keys(reading))

    assert update(extra_disk_free_bytes=10 * GIB)[0].severity == watch.Severity.WARNING
    assert update(extra_disk_free_bytes=9 * GIB)[0].severity == watch.Severity.CRITICAL
    error, = update(extra_disk_error="只读")
    assert error.key == "disk:extra_mount" and error.severity == watch.Severity.CRITICAL
    assert update(extra_disk_error="只读") == []
    assert update() == []
    notices = update(extra_disk_free_bytes=20 * GIB)
    assert {n.key for n in notices if n.resolved} == {"disk:extra_mount", "disk:extra"}
    for notice in notices:
        key, subject = watch.event_key(notice.key)
        assert key in KEYS and watch.finding_key_from_event(key, subject) == notice.key


@pytest.mark.parametrize("after", ["", MOUNT.replace("rw,", "ro,"), MOUNT.replace("178 ", "179 ")])
def test_host_mount_changes_while_unit_still_sees_original_device(host, monkeypatch, after):
    def sample(path):
        host[0]["/proc/1/mountinfo"] = after
        return DiskStatus(100 * GIB, 10 * GIB, 89 * GIB)

    monkeypatch.setattr(storage, "disk_status", sample)
    row, missing = ops_snapshot.extra_disk_row()
    assert row["state"] == "unknown" and row["free_bytes"] is None
    assert "disk_extra" in missing
