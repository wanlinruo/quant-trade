"""#879 单轮巡检。网络重试不跨入事务，进程中断留下未完成记录。"""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import sqlite3
from time import monotonic, sleep
from xml.etree.ElementTree import ParseError

from requests import RequestException

from .feed import deadline, download, parse
from .models import FEEDS
from .store import clock, failed, publish, writer


@contextmanager
def _write(root):
    # 不在已开始写入后重放，只等待短暂的只读查询释放目录锁。
    with ExitStack() as stack:
        for attempt in range(21):
            try:
                db = stack.enter_context(writer(root))
                break
            except BlockingIOError:
                if attempt == 20:
                    raise
                sleep(0.1)
        yield db


def _source(root, started, channel):
    begin = monotonic()
    retries = 0

    def evidence():
        return started, retries, int((monotonic() - begin) * 1000)

    try:
        for retries in range(2):
            try:
                with deadline():
                    body = download(channel)
                    received = clock()
                    batch = parse(channel, body)
                break
            except (RequestException, TimeoutError):
                if retries:
                    raise
                sleep(3)
        with _write(root) as db:
            count = publish(db, channel, batch, received, poll=evidence())
    except (ValueError, OSError, ParseError, RequestException, OverflowError,
            RecursionError, TypeError, IndexError) as exc:
        with _write(root) as db:
            failed(db, channel, type(exc).__name__, poll=evidence())
        print(f"{channel} 采集失败 {type(exc).__name__}")
        return False
    print(f"{channel} 收到 {len(batch)} 新增版本 {count} 重试 {retries}")
    return True


def run(root: Path) -> int:
    started = clock()
    with _write(root) as db, db:
        db.executemany("INSERT INTO polls(started,channel) VALUES(?,?)",
                       [(started, channel) for channel in FEEDS])
    success = True
    for channel in FEEDS:
        try:
            if not _source(root, started, channel):
                success = False
        except (OSError, sqlite3.Error, ValueError) as exc:
            # 落盘失败保留预登记记录，由观察端判中断。
            print(f"{channel} 未能确认事务 {type(exc).__name__}")
            success = False
    return 0 if success else 1
