"""独立目录内的追加式资讯账本。Web 仅打开已有数据库的只读连接。"""
from contextlib import closing, contextmanager
from datetime import UTC, datetime
import os
from pathlib import Path
import sqlite3
import stat

from .models import Article, Channel, Submission


def database(root: Path, *, writing: bool) -> Path:
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("须使用规范绝对目录")
    for parent in (root, *root.parents):
        mode = parent.stat().st_mode
        if not stat.S_ISDIR(mode) or (mode & 0o022 and (parent == root or not mode & stat.S_ISVTX)):
            raise ValueError("目录可被其他用户修改")
    if writing and root.stat().st_uid != os.geteuid():
        raise ValueError("仅目录所有者可写")
    db = root / "news.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        path = root / (db.name + suffix)
        try:
            st = path.lstat()
        except FileNotFoundError:
            if not writing and not suffix:
                raise
            continue
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_mode & 0o022
                or st.st_uid != root.stat().st_uid or (not suffix and not st.st_size)):
            raise ValueError("不安全的数据库路径")
    return db


@contextmanager
def collector(root: Path):
    """整个采集周期互斥。下载时不持有 Web 共用的目录锁。"""
    import fcntl

    database(root, writing=True)
    path = root / ".collector.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
                or st.st_mode & 0o077 or not os.path.samestat(st, path.lstat())):
            raise ValueError("采集锁不安全")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@contextmanager
def writer(root: Path):
    import fcntl

    path = database(root, writing=True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(fd), root.stat()):
            raise ValueError("目录身份变化")
        database(root, writing=True)
        new = not path.exists()
        with closing(sqlite3.connect(path, timeout=1)) as db:
            if not new and db.execute("PRAGMA user_version").fetchone()[0] != 87901:
                raise ValueError("非受管资讯库")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS editions(
                    id INTEGER PRIMARY KEY, channel TEXT NOT NULL, link TEXT NOT NULL,
                    revision INTEGER NOT NULL, body TEXT NOT NULL, raw_time TEXT NOT NULL,
                    first_received TEXT NOT NULL, received TEXT NOT NULL, available TEXT NOT NULL,
                    UNIQUE(channel,link,revision));
                CREATE INDEX IF NOT EXISTS by_available ON editions(available);
                CREATE TABLE IF NOT EXISTS checks(
                    channel TEXT PRIMARY KEY, attempted TEXT NOT NULL, success TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS polls(
                    started TEXT NOT NULL, channel TEXT NOT NULL, finished TEXT,
                    seen INTEGER, added INTEGER, retries INTEGER, elapsed_ms INTEGER,
                    error TEXT, PRIMARY KEY(started, channel));
                CREATE INDEX IF NOT EXISTS unfinished_polls ON polls(channel,started)
                    WHERE finished IS NULL;
                PRAGMA user_version=87901;
                COMMIT;
            """)
            yield db
    finally:
        os.close(fd)


def clock() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def complete(db, channel, poll, finished, seen=None, added=None, error=None):
    if poll is None:
        return
    started, retries, elapsed = poll
    result = db.execute("""UPDATE polls SET finished=?,seen=?,added=?,retries=?,elapsed_ms=?,error=?
                           WHERE started=? AND channel=? AND finished IS NULL AND started<=?""",
                        (finished, seen, added, retries, elapsed, error, started, channel, finished))
    if result.rowcount != 1:
        raise ValueError("轮询身份或时钟异常")


def failed(db, channel: Channel, error: str, *, poll=None):
    with db:
        at = clock()
        complete(db, channel, poll, at, error=error)
        db.execute("""INSERT INTO checks VALUES(?,?,NULL,?) ON CONFLICT(channel)
                      DO UPDATE SET attempted=max(attempted,excluded.attempted),error=excluded.error""",
                   (channel, at, error))


def publish(db, channel: Channel, batch: list[tuple[Article, str]], received: str, *, poll=None) -> int:
    if not batch or len({item.link for item, _ in batch}) != len(batch):
        raise ValueError("空批次或原文重复")
    receipt = datetime.fromisoformat(received)
    pending = []
    with db:
        db.execute("BEGIN IMMEDIATE")
        for item, raw in batch:
            item.check_received(receipt)
            body = item.model_dump_json(exclude={"revision"})
            manual = isinstance(item, Submission)
            if manual != (channel == "manual"):
                raise ValueError("来源不匹配")
            row = db.execute("""SELECT channel,revision,body,raw_time,first_received FROM editions
                                WHERE channel=? AND link=? ORDER BY revision DESC LIMIT 1""",
                             (channel, item.link)).fetchone()
            revision = item.revision if manual else (row[1]+1 if row else 1)
            if row:
                previous = Article.model_validate_json(row[2])
                # 原始时分只用于发现同一源序列倒退，不能赋予公告盘中可见性。
                if not manual and (item.published < previous.published or (
                    channel in ("release", "analysis") and datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
                    < datetime.strptime(row[3], "%Y-%m-%d %H:%M:%S")
                )):
                    raise ValueError("来源发布时间回退")
                if manual and previous.withdrawn and "withdrawn" not in item.model_fields_set:
                    raise ValueError("撤稿后的版本必须明确状态")
                if (body, raw) == row[2:4] and (not manual or revision == row[1]):
                    continue
                if manual and revision <= row[1]:
                    raise ValueError("旧版或同版冲突")
                if not manual and db.execute(
                    "SELECT 1 FROM editions WHERE channel=? AND link=? AND body=? AND raw_time=?",
                    (channel, item.link, body, raw),
                ).fetchone():
                    raise ValueError("RSS 回退到旧版本")
            pending.append((channel, item.link, revision, body, raw, row[4] if row else received, received))
        available = clock()
        last = db.execute("""SELECT max(stamp) FROM (
            SELECT max(available) AS stamp FROM editions
            UNION ALL SELECT max(success) FROM checks
            UNION ALL SELECT max(attempted) FROM checks)""").fetchone()[0]
        if available < received or (last and received <= last):
            raise ValueError("时钟回退")
        db.executemany("""INSERT INTO editions(channel,link,revision,body,raw_time,
                        first_received,received,available) VALUES(?,?,?,?,?,?,?,?)""",
                       [(*values, available) for values in pending])
        db.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?,NULL)", (channel, available, available))
        complete(db, channel, poll, available, len(batch), len(pending))
    return len(pending)
