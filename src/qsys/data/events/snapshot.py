"""独立快照。只读者验证文件身份与散列，不使用采集凭证。"""
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import stat
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, model_validator

from .models import EventBatch, Record
from .moves import MoveScan

LOCAL = ZoneInfo("Asia/Shanghai")
MAX_BYTES = 8 * 1024 * 1024
CURRENT = "current.json"


class CompanyEvents(Record):
    schema_version: Literal[1]
    created: AwareDatetime
    batches: list[EventBatch]
    scan: MoveScan | None
    scan_error: str | None

    @model_validator(mode="after")
    def complete(self):
        from .sources import SOURCES
        if (self.scan is None) != bool(self.scan_error):
            raise ValueError("测算状态冲突")
        days = {self.created.astimezone(LOCAL).date() - timedelta(days=i) for i in range(7)}
        if len(self.batches) != 35 or {(b.announced, b.source) for b in self.batches} != {
            (day, source) for day in days for source in SOURCES
        }:
            raise ValueError("缺少批次")
        for b in self.batches:
            if (not b.error and (b.rejected or not b.received or not b.changed or not b.fingerprint)
                    or b.received and b.received > self.created
                    or b.changed and (not b.received or b.changed > b.received)):
                raise ValueError("无效采集状态")
        return self


def clock():
    return datetime.now(LOCAL)


def check_root(root: Path):
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("路径不受管")
    for path in (root, *root.parents):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or (info.st_mode & 0o022 and
                (path == root or not info.st_mode & stat.S_ISVTX or info.st_uid != 0)):
            raise ValueError("目录可被替换")


@contextmanager
def writer(root):
    import fcntl
    check_root(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def read_file(path):
    owner = path.parent.stat()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != owner.st_uid
                or info.st_gid != owner.st_gid or stat.S_IMODE(info.st_mode) != 0o640
                or not 0 < info.st_size <= MAX_BYTES):
            raise ValueError("不受管文件")
        data = handle.read(MAX_BYTES + 1)
        if len(data) != info.st_size:
            raise ValueError("文件已变化")
        return data


def read(root, *, fresh=True):
    check_root(root)
    data = read_file(root / CURRENT)
    fingerprint, body = data.split(b"\n", 1)
    if fingerprint != hashlib.sha256(body).hexdigest().encode():
        raise ValueError("校验失败")
    view = CompanyEvents.model_validate_json(body, strict=True)
    age = clock() - view.created
    if age < timedelta() or (fresh and age > timedelta(hours=14)):
        raise ValueError("快照时效异常")
    return view


def create(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(fd, 0o640)
        handle.write(data)
        handle.flush()
        os.fsync(fd)
    if read_file(path) != data:
        raise ValueError("写后校验失败")


def publish(root, directory_fd, view):
    body = view.model_dump_json().encode()
    data = hashlib.sha256(body).hexdigest().encode() + b"\n" + body
    if len(data) > MAX_BYTES:
        raise ValueError("快照过大")
    stamp = view.created.strftime("%Y%m%d-%H%M%S-") + uuid4().hex
    if os.path.lexists(root / CURRENT):
        if read(root, fresh=False).created >= view.created:
            raise ValueError("时间未递增")
    create(root / (stamp + ".json"), data)
    os.fsync(directory_fd)
    temp = root / (stamp + ".part")
    create(temp, data)
    try:
        os.replace(temp, root / CURRENT)
        os.fsync(directory_fd)
    finally:
        temp.unlink(missing_ok=True)
