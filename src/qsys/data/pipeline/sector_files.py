"""板块收盘材料的物理版本。仅供维护核验，不授予排名资格。

依赖受管写者全程独占仓库锁、不可变制品及可信回执。人工恢复也须独占锁，
恢复后重做同步再质检。无锁并发、父级或整机快照回退须另行管控。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import pyarrow.parquet as pq

from qsys.data.pipeline import sector_epoch as epoch
from qsys.data.pipeline.sector_epoch import EpochUnavailable, _CATALOG, _SYNC, _require
from qsys.data.storage import Warehouse
from qsys.ops.services import ServiceRun

_KEY = "sector_files"
_LOCK = Path("/home/ubuntu/qsys/var/warehouse-write.lock")
_RELEASES = {
    _SYNC: (Path("/opt/qsys/components/tushare-sync/current"),
            Path("/opt/qsys/components/tushare-sync/releases")),
    _CATALOG: (Path("/opt/qsys-data/catalog-verify/current"),
               Path("/opt/qsys-data/releases/catalog-verify")),
}
_DATA = ("bar_daily", "tushare_daily", "stock_st_daily", "daily_flags", "delisting_pool",
         "security_status_daily", "market_flags_daily", "limit_list_daily",
         "trading_calendar", "security_name_history")
_CHECKS = ("metric_checks", "dataset_checks", "relation_checks")


def _hash(*values) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _identity(path: Path, kind=stat.S_ISREG) -> tuple:
    info = path.lstat()
    _require(kind(info.st_mode) and (kind != stat.S_ISREG or info.st_size > 0))
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size,
            info.st_mode, info.st_uid, info.st_gid, info.st_nlink)


def _lock_identity():
    info = _LOCK.lstat()
    _require(_LOCK.resolve(strict=True) == _LOCK and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info.st_dev, info.st_ino, info.st_ctime_ns


def _exclusive(lock: tuple) -> int:
    # flock 命令可由父进程持锁。只认本进程继承的同一文件描述符上的已授予整文件写锁。
    dev, ino, _ = lock
    for entry in Path("/proc/self/fdinfo").iterdir():
        fd = int(entry.name)
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        if (info.st_dev, info.st_ino) != (dev, ino):
            continue
        for line in entry.read_text().splitlines():
            parts = line.split()
            if (len(parts) == 9 and parts[0] == "lock:" and parts[2:5] == ["FLOCK", "ADVISORY", "WRITE"]
                    and parts[5].isdigit() and parts[7:] == ["0", "EOF"]):
                major, minor, number = parts[6].split(":")
                if (int(major, 16), int(minor, 16), int(number)) == (os.major(dev), os.minor(dev), ino):
                    return fd
    raise EpochUnavailable("未观察到受管仓库写锁")


def _release(service, writer):
    link, releases = _RELEASES[service]
    identity = _identity(link, stat.S_ISLNK)
    target = link.readlink()
    _require(link.parent.resolve(strict=True) == link.parent and target.parent == releases
             and re.fullmatch("[a-f0-9]{40}", target.name) and target.resolve(strict=True) == target)
    if service == writer:
        prefix = target / "venv"
        _require(Path(sys.prefix) == prefix and prefix.resolve(strict=True) == prefix
                 and Path(__file__).resolve().is_relative_to(prefix))
    _require(identity == _identity(link, stat.S_ISLNK))
    return identity, str(target), _identity(target, stat.S_ISDIR)


def _marker(service):
    path = epoch._marker(epoch._RUNS / service, service)
    identity = _identity(path)
    raw = epoch._read(path, 2048)
    _require(identity == _identity(path))
    return identity, raw


def _anchor(writer=None):
    root = epoch._WAREHOUSE
    _require(root.resolve(strict=True) == root)
    lock = _lock_identity()
    fd = _exclusive(lock) if writer else None
    releases = [_release(s, writer) for s in _RELEASES]
    identity, raw = _marker(_SYNC)
    return _hash(lock, releases, _identity(root, stat.S_ISDIR), identity, raw.hex()), fd


def _quality(path):
    return _identity(path.parent, stat.S_ISDIR), _identity(path)


@dataclass(frozen=True)
class _Files:
    stable: str
    quality: dict

    @property
    def digest(self):
        return _hash(1, self.stable, self.quality)


def _files(day: date, anchor: str) -> _Files:
    # 与 WarehouseQuery 的 year=*/part.parquet 范围一致，不能只检查目标年。
    stable, quality = {}, {}
    for name in (*_DATA, *_CHECKS):
        folder = epoch._WAREHOUSE / name
        stable[name] = _identity(folder, stat.S_ISDIR)
        if name == "security_name_history":
            paths = [folder / "part.parquet"]
        else:
            paths = [p / "part.parquet" for p in folder.iterdir() if p.name.startswith("year=")]
            _require(paths and any(p.parent.name == f"year={day.year}" for p in paths))
        for path in paths:
            key = str(path.relative_to(epoch._WAREHOUSE))
            if name != "security_name_history":
                _require(re.fullmatch(r"year=[0-9]{4}", path.parent.name))
            directory, file = _quality(path)
            _require(os.access(path, os.R_OK))
            if name in _CHECKS and path.parent.name == f"year={day.year}":
                # 质检允许原子替换文件，不能连同分区目录一起换掉。
                stable[key] = directory[:2]
                quality[name] = directory, file
            else:
                stable[key] = directory, file
    return _Files(_hash(anchor, stable), quality)


def _sync_record(day):
    path, raw, record = epoch._bound_record(epoch._RUNS / _SYNC, _SYNC, day, _marker(_SYNC)[1], None)
    proof = record["steps"][0]["progress"][_KEY]
    _require(isinstance(proof, str) and re.fullmatch("[0-9a-f]{64}", proof))
    return proof, _identity(path), hashlib.sha256(raw).hexdigest()


def _writer(run):
    _require(run.root == epoch._RUNS / run.service and run.started_at.date() == run.session)
    anchor, fd = _anchor(run.service)
    identity, raw = _marker(run.service)
    _require(json.dumps(run.steps[0].progress[epoch._KEY], sort_keys=True).encode() == raw)
    return anchor, fd, identity


def begin_sync(run: ServiceRun):
    try:
        return _writer(run)
    except Exception:
        return None


def finish_sync(run: ServiceRun, before) -> None:
    try:
        if before is not None and "sync_consistency" in run.steps[-1].progress:
            files = _files(run.session, before[0])
            _require(before == _writer(run))
            run.steps[0].progress[_KEY] = files.digest
    except Exception:
        # 与 record_consistency 一样，附加观察失败不得触发同步重跑。
        return


def _catalog_seal(day, files, ids, sync):
    marker, raw = _marker(_CATALOG)
    _require(set(ids) == set(_CHECKS) and ids["dataset_checks"] == ids["relation_checks"]
             and re.fullmatch(day.strftime("%Y%m%d") + r"T[0-9]{12}", ids["metric_checks"])
             and re.fullmatch(day.strftime("cutover-%Y%m%d") + r"T[0-9]{12}", ids["dataset_checks"]))
    return dict(ids=ids, digest=_hash(1, files.digest, ids, sync, marker, raw.hex()))


class CatalogWarehouse(Warehouse):
    """只观察本轮实际追加的质检分区。读写、异常及返回值仍由 Warehouse 处理。"""

    def __init__(self, root: Path, run: ServiceRun):
        super().__init__(root)
        self._ready = False
        self._writes = {}
        try:
            _require(root == epoch._WAREHOUSE)
            self._before = _writer(run)
            self._inputs = _files(run.session, self._before[0])
            self._sync = _sync_record(run.session)
            _require(self._sync[0] == self._inputs.digest)
            self._year = run.session.year
            self._ready = True
        except Exception:
            return

    def write(self, dataset, table, *, year=None):
        if self._ready:
            try:
                _require(year == self._year and dataset not in self._writes)
                path = self.path_for(dataset, year)
                _require(_quality(path) == self._inputs.quality[dataset])
                previous = pq.read_metadata(path).num_rows
            except Exception:
                self._ready = False
        result = super().write(dataset, table, year=year)
        if self._ready:
            try:
                observed = _quality(result)
                _require(result == path and table.num_rows > previous
                         and observed[1][:2] != self._inputs.quality[dataset][1][:2])
                self._writes[dataset] = observed, table.column("run_id")[-1].as_py()
            except Exception:
                self._ready = False
        return result

    def finish(self, run: ServiceRun, verification_id: str) -> None:
        if not self._ready:
            return
        try:
            files = _files(run.session, self._before[0])
            _require(files.stable == self._inputs.stable and self._sync == _sync_record(run.session)
                     and files.quality == {k: v[0] for k, v in self._writes.items()})
            ids = {k: v[1] for k, v in self._writes.items()}
            _require(ids["metric_checks"] == verification_id)
            seal = _catalog_seal(run.session, files, ids, self._sync)
            _require(self._before == _writer(run))
            run.steps[0].progress[_KEY] = seal
        except Exception:
            return


def _check(day, cutoff, fd):
    try:
        info = os.fstat(fd)
        _require((info.st_dev, info.st_ino, info.st_ctime_ns) == _lock_identity())
        pair = epoch.read_pair(epoch._RUNS, day, cutoff)
        anchor, _ = _anchor()
        files = _files(day, anchor)
        sync = _sync_record(day)
        cp, raw, catalog = epoch._bound_record(epoch._RUNS / _CATALOG, _CATALOG, day,
                                               _marker(_CATALOG)[1], pair.sync_sha256)
        seal = catalog["steps"][0]["progress"][_KEY]
        _require(sync[2] == pair.sync_record_sha256 and hashlib.sha256(raw).hexdigest() == pair.catalog_record_sha256
                 and seal == _catalog_seal(day, files, seal["ids"], sync)
                 and anchor == _anchor()[0])
        return pair, _identity(cp)
    except (OSError, KeyError, ValueError, TypeError, IndexError, RecursionError):
        raise EpochUnavailable("板块收盘材料缺失或版本已变") from None


@contextmanager
def read_snapshot(day: date, cutoff: datetime):
    """限避开全部定时写入的短维护核验。退出成功后才可使用结果，禁止 Web 持锁。"""
    import fcntl

    try:
        _lock_identity()
        fd = os.open(_LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise EpochUnavailable("仓库锁缺失") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            raise EpochUnavailable("仓库锁不可用") from None
        before = _check(day, cutoff, fd)
        yield before[0]
        _require(before == _check(day, cutoff, fd))
    finally:
        os.close(fd)
