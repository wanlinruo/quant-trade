"""只读单日分区。缓存命中仍重验路径、权限、inode 和版本。"""
import hashlib
import math
import os
import stat
from functools import lru_cache
from threading import Lock

import polars as pl

from qsys.research.kpl_auction_shadow.workbench_review import MINUTES, valid_bars
from qsys.webapp.contracts.ailu import KplMinute

_LOCK = Lock()
_ERRORS = (OSError, RuntimeError, ValueError, TypeError, ArithmeticError, pl.exceptions.PolarsError)


def _version(info):
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o002 or not info.st_size:
        raise ValueError("分区路径异常")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _pin(path):
    if path.resolve(strict=True) != path:
        raise ValueError("分区路径异常")
    return _version(path.lstat())


@lru_cache(maxsize=2)
def _load(path, version, day, digest):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if _version(os.fstat(stream.fileno())) != version:
            raise ValueError("打开时分区变化")
        raw = stream.read(version[2] + 1)
        if len(raw) != version[2] or _version(os.fstat(stream.fileno())) != version:
            raise ValueError("分区读取异常")
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("分钟分区与归档不一致")
    data = pl.read_parquet(raw, columns=["symbol", "ts", "source", "visible_at", "close", "volume", "amount"])
    return data


def _read(path, day, digest):
    with _LOCK:
        version = _pin(path)
        data = _load(path, version, day, digest)
        if _pin(path) != version:
            raise ValueError("读取时分区变化")
        return data


def minutes(root, day, digest, symbol):
    try:
        base = root.resolve(strict=True)
        mode = base.lstat().st_mode
        if not stat.S_ISDIR(mode) or mode & stat.S_IWOTH:
            return None
        path = base / f"bar_minute_1m/year={day.year}/date={day:%Y%m%d}/part.parquet"
        selected = _read(path, day, digest).filter(pl.col("symbol") == symbol)
        bars = valid_bars(selected, day).select("symbol", "clock", "close", "volume", "amount")
        values = {}
        for _, clock, close, volume, amount in bars.iter_rows():
            if all(v is not None and math.isfinite(v) and v > 0 for v in (close, volume, amount)):
                values[clock] = (close, amount)
            elif volume == 0 and amount == 0:
                values[clock] = (None, amount)
        if values:
            return [KplMinute(clock=k, price=values.get(k, (None, None))[0],
                              amount=values.get(k, (None, None))[1]) for k in MINUTES]
    except _ERRORS:
        return None
    return None
