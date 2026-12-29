"""本机影子研究的独占快照。仅在十本全量对账成功后发布一个文件。"""

from contextlib import closing, contextmanager
import sqlite3
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from .parallel import observe, summary


def _encode(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode()


def _private(directory):
    if directory != directory.resolve(strict=True):
        raise ValueError("必须提供无软链接的绝对路径")
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("仅接受当前用户私有目录")


def _publish(directory, name, content):
    target = directory / name
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".staging-") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, target)
    return target


def _stage_observation(directory: Path, history, sessions, signals):
    """首次可整段导入。后续必须逐日追加或精确复核最近一日，失败不覆盖旧版。"""
    _private(directory)
    rows = observe(history, sessions, signals)
    full = dict(schema="kpl-observation-ledger-v1", previous=str(sessions[0]), days=rows)
    encoded = _encode(full)
    name = rows[-1]["day"] + ".json"
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        names = sorted(p.name for p in directory.iterdir() if not p.name.startswith(".staging-"))
        if names:
            expected_names = [r["day"] + ".json" for r in rows]
            end = len(rows) if names[-1] == name else len(rows) - 1
            if end < len(names) or names != expected_names[end - len(names):end]:
                raise ValueError("账期不连续或目录包含未知文件")
            for file in names:
                path = directory / file
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_mode & 0o077):
                    raise ValueError("非法账本文件")
                n = expected_names.index(file) + 1
                if path.read_bytes() != _encode(dict(full, days=rows[:n])):
                    raise ValueError("冻结账本或历史输入发生变化")
        if not names or names[-1] != name:
            _publish(directory, name, encoded)
            os.fsync(fd)
        if (directory / name).read_bytes() != encoded:
            raise ValueError("写后核对失败")
        return dict(summary(rows), ledger_sha256=hashlib.sha256(encoded).hexdigest())
    finally:
        os.close(fd)


# 暂存区的文件不代表成功。只有 SQLite 完成事务的清单才是可消费的版本。

VERSION = "parallel-v1"


@contextmanager
def _locked(root, create=False):
    _private(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = root / "registry.sqlite"
        if create:
            if any(root.iterdir()):
                raise ValueError("登记必须使用新的空目录")
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            (root / "books").mkdir(mode=0o700)
            os.fsync(fd)
        names = {p.name for p in root.iterdir()}
        if names - {"registry.sqlite-journal"} != {"registry.sqlite", "books"}:
            raise ValueError("登记目录异常")
        _private(root / "books")
        for name in names - {"books"}:
            info = (root / name).lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise ValueError("非法登记文件")
        with closing(sqlite3.connect(path)) as db:
            if db.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ValueError("无法确认登记日志模式")
            db.execute("PRAGMA synchronous=EXTRA")
            if db.execute("PRAGMA synchronous").fetchone() != (3,):
                raise ValueError("无法确认登记同步模式")
            yield db
    finally:
        os.close(fd)


def _read(db):
    [(blob, digest)] = db.execute("SELECT payload, digest FROM registry")
    state = json.loads(blob)
    if hashlib.sha256(blob).hexdigest() != digest or state["version"] != VERSION:
        raise ValueError("登记损坏或版本不同")
    return state


def _save(db, state):
    blob = _encode(state)
    with db:
        db.execute("DELETE FROM registry")
        db.execute("INSERT INTO registry VALUES (?, ?)", (blob, hashlib.sha256(blob).hexdigest()))
        if _read(db) != state:
            raise ValueError("登记回读失败")


def _calendar(sessions):
    if len(sessions) < 2 or list(sessions) != sorted(set(sessions)):
        raise ValueError("登记日历异常")
    return [d.isoformat() for d in sessions]


def _check(books, state, *, recovery=False):
    if not recovery and sorted(p.name for p in books.iterdir()) != sorted(state["files"]):
        raise ValueError("历史快照清单异常")
    for name, digest in state["files"].items():
        path = books / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
            raise ValueError("历史快照异常")


def register(root: Path, sessions, *, recover_from=None):
    """预登记独立日历。恢复只复制已确认的前缀，必须重算至原断点。"""
    dates = _calendar(sessions)
    state = dict(version=VERSION, dates=dates, files={}, pending=None, recovery=None)
    with _locked(root, create=True) as db:
        if recover_from is not None:
            with _locked(recover_from) as old:
                prior = _read(old)
                if prior["pending"] != dates:
                    raise ValueError("恢复日历必须匹配原断点")
                _check(recover_from / "books", prior, recovery=True)
                state["recovery"] = hashlib.sha256(_encode(prior)).hexdigest()
                state["files"] = prior["files"]
                for name in prior["files"]:
                    _publish(root / "books", name, (recover_from / "books" / name).read_bytes())
                fd = os.open(root / "books", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                _check(root / "books", state)
        db.execute("CREATE TABLE registry(payload BLOB NOT NULL, digest TEXT NOT NULL)")
        _save(db, state)


def settle_observation(root: Path, history, sessions, signals):
    """同一目录只允许精确复核或逐交易日追加。异常后保留 pending 供新目录恢复。"""
    dates = _calendar(sessions)
    books = root / "books"
    with _locked(root) as db:
        state = _read(db)
        if state["pending"]:
            raise ValueError("存在未确认批次，必须新目录恢复")
        if dates != state["dates"] and not (
            dates[:-1] == state["dates"] and state["dates"][-1] + ".json" in state["files"]
        ):
            raise ValueError("与登记日历不连续")
        state["pending"] = dates
        _save(db, state)
        _check(books, state)
        result = _stage_observation(books, history, sessions, signals)
        state["files"][dates[-1] + ".json"] = result["ledger_sha256"]
        _check(books, state)
        state.update(dates=dates, pending=None)
        _save(db, state)
        return result
