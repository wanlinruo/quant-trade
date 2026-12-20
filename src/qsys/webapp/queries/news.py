"""#879 限时读取独立资讯库，按用户当时实际可见的版本裁决。"""
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, time, timedelta
import os
from pathlib import Path
import sqlite3
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from qsys.data.news.models import Article, SOURCES
from qsys.data.news.store import database
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.contracts.news import NewsEdition, NewsHealth, NewsUnavailable, NewsView

_LIMIT = 500
_BUDGET = 1.5
_STALE = timedelta(hours=2)
_BUSY = Lock()


@contextmanager
def _open(root: Path):
    import fcntl

    path = database(root, writing=False)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(fd), root.stat()):
            raise ValueError("目录身份变化")
        database(root, writing=False)
        # SQLite 可能给 WAL 库创建 -shm，Web 在打开前拒绝任何非独立回滚库。
        if any(os.path.lexists(str(path) + end) for end in ("-journal", "-wal", "-shm")):
            raise ValueError("库正在恢复")
        with path.open("rb") as f:
            header = f.read(20)
            if header[:16] != b"SQLite format 3\x00" or header[18:] != b"\x01\x01":
                raise ValueError("不支持的库格式")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32768)
            if db.execute("PRAGMA user_version").fetchone()[0] != 87901:
                raise ValueError("库版本不符")
            until = monotonic() + _BUDGET
            db.set_progress_handler(lambda: monotonic() > until, 5000)
            db.execute("BEGIN")
            yield db
    finally:
        os.close(fd)


def _stamp(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.utcoffset() != timedelta(0) or value.isoformat(timespec="microseconds") != text:
        raise ValueError("未知账本时区")
    return value


def _health(db, cutoff):
    from .news_monitor import statistics, _TIMEOUT
    stats = statistics(db, cutoff)
    checks = {row[0]: row[1:] for row in db.execute("SELECT * FROM checks ORDER BY channel")}
    # 统计窗口之外的中断也保留，新的进行中记录不能清除上次失败。
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='polls'").fetchone():
        until = (cutoff - _TIMEOUT).isoformat(timespec="microseconds")
        for channel, started in db.execute("""SELECT channel, max(started) FROM polls
                                              WHERE finished IS NULL AND started <= ? GROUP BY channel""",
                                           (until,)):
            previous = checks.get(channel)
            if not previous or started > previous[0]:
                checks[channel] = started, previous[1] if previous else None, "interrupted"
    results = []
    for channel, (attempted, success, error) in checks.items():
        last = _stamp(success) if success else None
        at = _stamp(attempted)
        if at > cutoff or (last and last > at):
            raise ValueError("采集时钟异常")
        state = "error" if error or not last else "stale" if cutoff-last > _STALE else "ok"
        results.append(NewsHealth(channel=channel, attempted=at, success=last, state=state,
                                  seven_days=stats.get(channel)))
    return results


def _edition(row, cutoff):
    channel, link, version, body, raw, first, received, available = row
    item = Article.model_validate_json(body)
    start, receipt, ready = map(_stamp, (first, received, available))
    item.check_received(receipt)
    if item.link != link or version < 1 or not start <= receipt <= ready <= cutoff:
        raise ValueError("版本证据冲突")
    return NewsEdition(
        source=SOURCES[urlsplit(link).netloc], channel=channel, revision=version,
        raw_time=None if item.withdrawn else raw, first_received=start, received=receipt,
        available=ready, article=None if item.withdrawn else item,
    )


def _read(db, day: date | None, cutoff: datetime):
    # 手工核验版对同链接具有最终裁决权，包括撤稿。先裁决再截断，禁止旧文补位。
    # 先保留下一项和未来日程，再用历史记录补足。日级事件在上海当日全天有效。
    def calendar_key(raw: str):
        stamp = _local(raw)
        if len(raw) == 10:
            past = date.fromisoformat(raw) < cutoff.astimezone(LOCAL_TZ).date()
        else:
            past = datetime.fromisoformat(raw) < cutoff
        return ("1" if past else "0") + stamp

    db.create_function("calendar_key", 1, calendar_key)
    db.create_function("local_stamp", 1, _local)
    rows = db.execute("""
        WITH visible AS (
          SELECT id, row_number() OVER (
            PARTITION BY link ORDER BY (channel='manual') DESC, revision DESC, id DESC
          ) AS priority
          FROM editions WHERE available <= ?
        ), current AS (
          SELECT *, json_extract(body,'$.scheduled') AS scheduled,
                 json_extract(body,'$.withdrawn') AS withdrawn
          FROM visible JOIN editions USING(id) WHERE priority=1
        ), ranked AS (
          SELECT *, row_number() OVER (ORDER BY
            local_stamp(CASE WHEN withdrawn THEN available ELSE json_extract(body,'$.published') END)
            DESC, available DESC, id DESC) AS feed_rank,
            row_number() OVER (ORDER BY CASE WHEN NOT withdrawn AND scheduled IS NOT NULL
              THEN calendar_key(scheduled) ELSE 'z' END, id DESC) AS calendar_rank
          FROM current
        )
        SELECT channel,link,revision,body,raw_time,first_received,received,available,
               feed_rank,calendar_rank
        FROM ranked WHERE feed_rank <= ? OR (scheduled IS NOT NULL AND calendar_rank <= ?)
        ORDER BY feed_rank
    """, (cutoff.isoformat(timespec="microseconds"), _LIMIT+1, _LIMIT+1))
    items, calendar = [], []
    for row in rows:
        event = _edition(row[:-2], cutoff)
        if row[-2] <= _LIMIT+1:
            items.append(event)
        if event.article and event.article.scheduled and row[-1] <= _LIMIT+1:
            calendar.append(event)
    calendar.sort(key=lambda e: calendar_key(e.article.scheduled))
    return NewsView(day=day, as_of=cutoff, items=items[:_LIMIT], calendar=calendar[:_LIMIT],
                    health=[] if day else _health(db, cutoff),
                    truncated=len(items) > _LIMIT or len(calendar) > _LIMIT)


def _local(raw: str) -> str:
    if len(raw) == 10:
        return raw
    return datetime.fromisoformat(raw).astimezone(LOCAL_TZ).isoformat()


def read_news(root: Path | None, day: date | None) -> NewsView | NewsUnavailable:
    if root is None:
        return NewsUnavailable(reason="资讯源尚未配置")
    if not _BUSY.acquire(blocking=False):
        return NewsUnavailable(reason="资讯读取繁忙")
    try:
        with _open(root) as db:
            now = datetime.now(UTC)
            if day and day > now.astimezone(LOCAL_TZ).date():
                return NewsUnavailable(reason="不支持未来回看")
            end = datetime.combine(day, time.max, LOCAL_TZ).astimezone(UTC) if day else now
            return _read(db, day, min(now, end))
    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError, OverflowError):
        return NewsUnavailable(reason="资讯库不可用或版本校验失败")
    finally:
        _BUSY.release()
