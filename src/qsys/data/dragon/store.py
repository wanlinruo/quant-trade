"""独立受管根，历史版本只增不改，切换前回读。"""
from datetime import timedelta
import hashlib
import os
from uuid import uuid4

from qsys.data.events.snapshot import MAX_BYTES, check_root, clock, create, read_file

from .report import DragonReport

CURRENT = "dragon.json"


def read(root, *, fresh=True):
    check_root(root)
    fingerprint, body = read_file(root / CURRENT).split(b"\n", 1)
    if fingerprint != hashlib.sha256(body).hexdigest().encode():
        raise ValueError("快照校验失败")
    report = DragonReport.model_validate_json(body, strict=True)
    age = clock() - report.created
    if age < timedelta() or fresh and age >= timedelta(hours=25):
        raise ValueError("快照时效异常")
    return report


def publish(root, fd, report):
    if os.path.lexists(root / CURRENT):
        old = read(root, fresh=False)
        if old.created >= report.created or old.session > report.session:
            raise ValueError("拒绝版本倒退")
    body = report.model_dump_json().encode()
    DragonReport.model_validate_json(body, strict=True)
    data = hashlib.sha256(body).hexdigest().encode() + b"\n" + body
    if len(data) > MAX_BYTES:
        raise ValueError("超出快照限制")
    stamp = report.created.strftime("%Y%m%d-%H%M%S-") + uuid4().hex
    create(root / (stamp + ".json"), data)
    os.fsync(fd)
    temp = root / (stamp + ".part")
    create(temp, data)
    try:
        os.replace(temp, root / CURRENT)
        os.fsync(fd)
    finally:
        temp.unlink(missing_ok=True)
