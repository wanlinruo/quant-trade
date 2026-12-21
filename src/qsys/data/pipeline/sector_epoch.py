"""#881 两个受管写者的写前失效凭证。调用方持有对应仓库锁。

只证明本次观察到的写入身份，不替代全量回执、部署版本、仓库内容及对账核验。
旧版写者、直接文件恢复或未纳管的重建可能绕过此协议，不能据此开启正式榜。
"""

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

from qsys.data.pipeline.sync_attempts import _time, _unique, check_attempts
from qsys.ops.services import RUNNING, SUCCEEDED, WARNING, ServiceRun

_WAREHOUSE = Path("/data/qsys/warehouse")
_RUNS = Path("/home/ubuntu/qsys/var/service-runs")
_SYNC = "tushare-sync"
_CATALOG = "catalog-verify"
_KEY = "sector_epoch"


class EpochUnavailable(RuntimeError):
    """写入身份不可确认。消息不得包含回执或配置原文。"""


def _require(condition):
    if not condition:
        raise EpochUnavailable("板块输入写入身份或路径不符")


def validate_roots(warehouse: Path, runs: Path, service: str, inputs: Path | None = None) -> None:
    """ServiceRun 首次保存前检查生产仓库和记录根，测试目录不能指向生产记录。"""
    _require(service in (_SYNC, _CATALOG))
    paths = (warehouse, runs) if inputs is None else (warehouse, runs, inputs)
    resolved = tuple(p.resolve() for p in paths)
    _require(all(p.absolute() == real for p, real in zip(paths, resolved, strict=True)))
    if any(p.is_relative_to(base) for p in resolved for base in (_WAREHOUSE, _RUNS)):
        _require(warehouse == _WAREHOUSE and runs == _RUNS / service)
        _require(inputs == (_RUNS if service == _CATALOG else None))
        _require(all(p.is_dir() for p in paths))


def _marker(root: Path, service: str) -> Path:
    return root / f".sector-{service}.epoch"


def _read(path: Path, limit: int = 8 * 1024**2) -> bytes:
    info = path.lstat()
    _require(path.resolve(strict=True) == path.absolute() and stat.S_ISREG(info.st_mode)
             and info.st_nlink == 1 and 0 < info.st_size <= limit)
    with path.open("rb") as fd:
        raw = fd.read(limit + 1)
    _require(len(raw) == info.st_size)
    return raw


def _publish(path: Path, raw: bytes) -> None:
    # 临时文件继承受管目录的 observer ACL，禁止借用现有链接或临时文件。
    try:
        _read(path, 2048)
    except FileNotFoundError:
        if path.is_symlink():
            raise EpochUnavailable("凭证为悬空链接") from None
    tmp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o640)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _require(_read(tmp, 2048) == raw and stat.S_IMODE(tmp.stat().st_mode) == 0o640)
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        _require(_read(path, 2048) == raw)
    finally:
        tmp.unlink(missing_ok=True)


def invalidate(run: ServiceRun, inputs: Path | None = None) -> None:
    """跳过判断之后、首个仓库写入之前调用。任何后续异常均不恢复旧凭证。"""
    _require(run.steps and run.root is not None and run.path is not None and run.session is not None
             and run.service in (_SYNC, _CATALOG) and run.status == RUNNING
             and run.steps[0].status == SUCCEEDED and _KEY not in run.steps[0].progress)
    upstream = None
    if run.service == _CATALOG:
        root = inputs / _SYNC if inputs is not None else run.root
        try:
            upstream = hashlib.sha256(_read(_marker(root, _SYNC), 2048)).hexdigest()
        except FileNotFoundError:
            # N-1 同步尚未发布凭证。仍做质检，空绑定不能用于核验。
            pass
    marker = dict(version=1, service=run.service, run_id=run.run_id,
                  started_at=run.started_at.isoformat(timespec="seconds"),
                  session=run.session.isoformat(), token=uuid4().hex, sync_sha256=upstream)
    run.update_step(run.steps[0], progress={**run.steps[0].progress, _KEY: marker})
    # ServiceRun._save 为普通服务容忍 OSError，这里必须检查真实落盘内容。
    _require(_read(run.path) == json.dumps(run.as_dict(), ensure_ascii=False, indent=1).encode())
    _publish(_marker(run.root, run.service), json.dumps(marker, sort_keys=True).encode())


@dataclass(frozen=True)
class EpochPair:
    sync_sha256: str
    catalog_sha256: str
    sync_record_sha256: str
    catalog_record_sha256: str
    catalog_status: str


def _bound_record(folder, service, day, raw, upstream):
    marker = json.loads(raw, object_pairs_hook=_unique)
    started = _time(marker["started_at"])
    name = marker["run_id"]
    _require(set(marker) == {"version", "service", "run_id", "started_at", "session", "token", "sync_sha256"})
    _require(type(marker["version"]) is int and marker["version"] == 1
             and marker["service"] == service and marker["session"] == day.isoformat()
             and marker["sync_sha256"] == upstream and started.date() == day
             and re.fullmatch("[0-9a-f]{32}", marker["token"])
             and re.fullmatch(f"{service}-{started:%H%M%S}-[1-9][0-9]{{0,11}}", name))
    path = folder / day.strftime("%Y/%m/%d") / (name + ".json")
    data = _read(path)
    record = json.loads(data, object_pairs_hook=_unique)
    first = record["steps"][0]
    _require(all(marker[k] == record[k] for k in ("service", "run_id", "started_at", "session"))
             and type(record["pid"]) is int and 0 < record["pid"] < 10**12 and name.endswith(f"-{record['pid']}")
             and first["name"] == "确定交易日" and first["detail"] == day.isoformat()
             and first["status"] == SUCCEEDED
             and json.dumps(first["progress"][_KEY], sort_keys=True).encode() == raw)
    return path, data, record


def _catalog_status(record, after, cutoff):
    steps = record["steps"]
    tables = [None, "metric_checks", "dataset_checks,relation_checks", "relation_checks"]
    previous = _time(record["started_at"])
    _require(after < previous and [s["table"] for s in steps] == tables and record["error"] == "")
    for step in steps:
        if step["table"] is not None:
            _require(type(step["rows"]) is int and step["rows"] > 0)
        end = _time(step["finished_at"])
        _require(previous <= _time(step["started_at"]) <= end and step["affects_run"] is True
                 and step["status"] in (SUCCEEDED, WARNING) and step["error"] == "")
        previous = end
    status = WARNING if any(s["status"] == WARNING for s in steps) else SUCCEEDED
    _require(record["status"] == status and previous <= _time(record["finished_at"]) <= cutoff)
    return status


def read_pair(root: Path, day: date, cutoff: datetime) -> EpochPair:
    """只读核对同日两写者。调用方须在读取业务材料前后比较，不得视为持锁租约。"""
    try:
        sync = _marker(root / _SYNC, _SYNC)
        catalog = _marker(root / _CATALOG, _CATALOG)
        sr, cr = _read(sync, 2048), _read(catalog, 2048)
        digest = hashlib.sha256(sr).hexdigest()
        sp, sb, _ = _bound_record(sync.parent, _SYNC, day, sr, None)
        cp, cb, record = _bound_record(catalog.parent, _CATALOG, day, cr, digest)
        key = sp.relative_to(root).as_posix()
        attempt = check_attempts(day, first_day=day, cutoff=cutoff, inventory=(key,), records={key: sb})
        _require(attempt.status == "candidate_consistent" and attempt.finished_at is not None)
        status = _catalog_status(record, attempt.finished_at, cutoff)
        _require((_read(sp), _read(cp), _read(sync, 2048), _read(catalog, 2048)) == (sb, cb, sr, cr))
        return EpochPair(digest, hashlib.sha256(cr).hexdigest(), hashlib.sha256(sb).hexdigest(),
                         hashlib.sha256(cb).hexdigest(), status)
    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
        raise EpochUnavailable("缺少可信的同步和质检写入凭证") from None
