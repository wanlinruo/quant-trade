"""板块复盘写入代次实验。仅用于隔离目录，不授予生产定版资格。"""

import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


@dataclass(frozen=True)
class Generation:
    number: int
    token: str


class Unavailable(RuntimeError):
    """缺证、写入中或代次过期。"""


def initialize(path: Path) -> None:
    """仅在全新的受控实验目录显式初始化，禁止覆盖旧状态。"""
    if not path.is_absolute() or path.parent.resolve(strict=True) != path.parent:
        raise Unavailable("非受控目录")
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with _transaction(path, write=True) as con:
        con.execute("""CREATE TABLE gate(
            id INTEGER PRIMARY KEY CHECK(id=1), generation INTEGER NOT NULL,
            token TEXT NOT NULL, phase TEXT NOT NULL, version TEXT NOT NULL
        )""")
        con.execute("INSERT INTO gate VALUES(1,0,'','empty','')")


@contextmanager
def _transaction(path: Path, *, write: bool):
    if path.resolve(strict=True) != path.absolute() or not path.is_file():
        raise Unavailable("非受控状态文件")
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as con:
        if write:
            con.execute("PRAGMA synchronous=FULL")
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield con
        con.commit()


def _state(con: sqlite3.Connection):
    rows = con.execute("SELECT id,generation,token,phase,version FROM gate").fetchall()
    if len(rows) != 1 or rows[0][0] != 1:
        raise Unavailable("状态行异常")
    _, n, token, phase, version = rows[0]
    if (n, token, phase, version) == (0, "", "empty", ""):
        return Generation(0, ""), phase, version
    if (type(n) is not int or n < 1 or not re.fullmatch("[0-9a-f]{32}", token)
            or not (phase == "writing" and version == "" or
                    phase == "published" and re.fullmatch("[0-9a-f]{64}", version))):
        raise Unavailable("代次状态无效")
    return Generation(n, token), phase, version


def begin_write(path: Path) -> Generation:
    """只有成功返回后才能写业务数据。崩溃后保留 writing，不自动接管。"""
    with _transaction(path, write=True) as con:
        old, phase, _ = _state(con)
        if phase == "writing":
            raise Unavailable("上一次写入未完成")
        new = Generation(old.number + 1, uuid4().hex)
        con.execute("UPDATE gate SET generation=?, token=?, phase='writing', version=''",
                    (new.number, new.token))
        if _state(con) != (new, "writing", ""):
            raise Unavailable("失效未落库")
    return new


def publish(path: Path, generation: Generation, version: str) -> None:
    """调用者须持有写入身份并已完成该代次的全量核验。"""
    with _transaction(path, write=True) as con:
        if _state(con) != (generation, "writing", ""):
            raise Unavailable("旧代次或重复发布")
        con.execute("UPDATE gate SET phase='published', version=?", (version,))
        if _state(con) != (generation, "published", version):
            raise Unavailable("发布未落库")


def verify(path: Path, generation: Generation, version: str) -> None:
    with _transaction(path, write=False) as con:
        current = _state(con)
        if current[1] != "published" or current != (generation, "published", version):
            raise Unavailable("未发布或版本已变更")
