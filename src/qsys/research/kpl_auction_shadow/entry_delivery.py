"""#971 隔离测试用的终筛投递。仅接受预先冻结的测试情景，不产生交易或正式账本。

可信测试调用方独占私有临时目录，逐点发布，逐组重新开库消费。情景时间按
实测耗时推进，墙钟单列。可用秒对应校验完成后的下一秒，不代表真实提交秒。
摘要用于识别误改和截尾，不防整库回退或恶意重写。提交结果未知时只能先回读。
"""

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from tempfile import gettempdir
from time import monotonic_ns

from qsys.core.types import Market, Symbol

from . import entry_ledger as ledger
from .entry_batch import _normalize
from .io_guard import BJ_TZ

_GROUPS = {"am": "ABCDE", "pm": "CDE"}
_WINDOWS = {"am": (time(9, 25, 15), time(9, 32)), "pools": (time(14, 30), time(14, 31)),
            "pm": (time(14, 45), time(14, 46))}
_SCHEMA = (
    "CREATE TABLE deliveries (n INTEGER PRIMARY KEY, body BLOB NOT NULL)",
    "CREATE TABLE endpoint (n INTEGER PRIMARY KEY, digest BLOB NOT NULL)",
)


def _require(ok, why):
    if not ok:
        raise ValueError(why)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
                      default=lambda x: x.isoformat()).encode()


@dataclass(frozen=True)
class Event:
    event_id: str
    inputs: str  # 测试输入摘要
    lists: tuple[tuple[Symbol, ...], ...]  # 早尾终筛各一份，14:30 依次为涨停核心、主线趋势、潜在启动
    parent: str | None = None
    gate: str | None = None  # 门禁拦截原因，区别于已完成筛选且名单为空

    @property
    def digest(self):
        return hashlib.sha256(_encode(asdict(self))).hexdigest()


@dataclass(frozen=True)
class Plan:
    experiment: str
    day: date
    am: Event
    pools: Event
    pm: Event
    publisher: str = "test-kpl-source-v1"

    def book(self, group) -> ledger.Book:
        return ledger.Book(self.experiment, self.day, "expanded", group, 10_000_000, ledger.VERSION, "X0")


def _plan(plan):
    p = _normalize(plan, Plan)
    _require(p.experiment.startswith("test-") and p.publisher == "test-kpl-source-v1", "仅接受测试实验")
    _require(len({p.am.event_id, p.pools.event_id, p.pm.event_id}) == 3, "事件标识复用")
    for window in _WINDOWS:
        event = getattr(p, window)
        _require(re.fullmatch("[a-f0-9]{64}", event.inputs), "输入摘要无效")
        _require(len(event.lists) == (3 if window == "pools" else 1), "名单数量错误")
        for symbols in event.lists:
            _require(all(ledger._symbol(s) for s in symbols) and len(symbols) == len(set(symbols)),
                     "证券无效或重复")
            _require(all(s.market in (Market.SH, Market.SZ) for s in symbols), "仅支持沪深证券")
        _require(event.gate is None or (window != "pools" and not event.lists[0]), "拦截与名单冲突")
    core, trend, _ = p.pools.lists
    _require(set(core).isdisjoint(trend), "涨停核心与主线趋势互斥")
    _require(p.am.parent is None and p.pools.parent is None and p.pm.parent == p.pools.digest,
             "尾盘未绑定独立三池")
    _require(set(p.pm.lists[0]) <= set().union(*p.pools.lists), "尾盘超出冻结三池")
    return p


@dataclass(frozen=True)
class Receipt:
    book: ledger.Book
    selection: ledger.Selection
    fingerprint: str
    gate: str | None
    frozen: datetime
    first_seen: datetime
    received: datetime
    checked: datetime
    available: datetime
    started_wall: datetime
    read_wall: datetime
    checked_wall: datetime


@dataclass(frozen=True)
class Review:
    state: str
    receipts: tuple[Receipt, ...]
    missing: tuple[str, ...]
    official: bool = field(default=False, init=False)


def _wall():
    return datetime.now(BJ_TZ)


def _local(at, day):
    t = _normalize(at, datetime)
    _require(t.date() == day, "情景时间跨日")
    return t


def _next_second(t):
    return t.replace(microsecond=0) + timedelta(seconds=1)


@dataclass(frozen=True)
class _Stamp:
    at: datetime
    started: datetime
    read: datetime
    checked: datetime
    read_ns: int
    total_ns: int

    def elapsed(self, ns):
        return self.at + timedelta(microseconds=(ns + 999) // 1000)

    @property
    def ready(self):
        return _next_second(self.elapsed(self.total_ns))


def _stamp(raw):
    return _Stamp(*(_normalize(datetime.fromisoformat(raw[k]), datetime)
                    for k in ("at", "started", "read", "checked")), raw["read_ns"], raw["total_ns"])


def _event(data):
    # 从已发布的内容恢复终筛，登记计划只用于核对，不作为消费来源。
    lists = tuple(tuple(Symbol.parse(s["code"] + "." + s["market"]) for s in members)
                  for members in data["lists"])
    return Event(data["event_id"], data["inputs"], lists, data["parent"], data["gate"])


class _History:
    def __init__(self, plan):
        self.plan = plan
        self.sources = {}
        self.receipts = {}
        self.last = None

    def check(self, window, group, at):
        _require(window in _WINDOWS, "未知事件窗口")
        start, end = _WINDOWS[window]
        _require(at.date() == self.plan.day and start <= at.time() < end, "超出事件窗口")
        if self.last:
            _require(at >= self.last.elapsed(self.last.total_ns), "情景时标乱序")
        if group is None:
            _require(window not in self.sources, "重复发布")
            if window == "pm":
                _require("pools" in self.sources and self.sources["pools"][0].ready <= at, "缺 14:30 独立冻结")
        else:
            _require(window in _GROUPS and group in tuple(_GROUPS[window]), "窗口与组别不符")
            _require(window in self.sources and self.sources[window][0].ready <= at, "终筛缺失或同秒不可用")
            _require((window, group) not in self.receipts, "重复接收")

    def record(self, window, group, stamp, event):
        self.check(window, group, stamp.at)
        _require(type(stamp.read_ns) is type(stamp.total_ns) is int and 0 < stamp.read_ns <= stamp.total_ns
                 and stamp.started <= stamp.read <= stamp.checked
                 and (not self.last or stamp.started >= self.last.checked), "实测时间回拨")
        _require(stamp.ready.date() == self.plan.day and stamp.ready.time() < _WINDOWS[window][1],
                 "下一可用秒越窗")
        if group is None:
            _require(event == getattr(self.plan, window), "发布与冻结计划不符")
            self.sources[window] = stamp, event
            payload = asdict(event)
        else:
            source, event = self.sources[window]
            self.receipts[window, group] = Receipt(
                self.plan.book(group), ledger.Selection(window, event.event_id, event.lists[0]),
                event.digest, event.gate, source.at, source.elapsed(source.read_ns),
                stamp.elapsed(stamp.read_ns), stamp.elapsed(stamp.total_ns), stamp.ready,
                stamp.started, stamp.read, stamp.checked,
            )
            payload = asdict(self.receipts[window, group])
        self.last = stamp
        return _encode(dict(window=window, group=group, stamp=asdict(stamp), payload=payload))


def _seed(plan, identity):
    return hashlib.sha256(_encode(["test-kpl-delivery-v1", identity, asdict(plan.book("A")), asdict(plan)])).digest()


def _load(db, plan, identity):
    history = _History(plan)
    digest = _seed(plan, identity)
    count = 0
    for n, body in db.execute("SELECT n, body FROM deliveries ORDER BY n LIMIT 12"):
        _require(n == count + 1 and n <= 11 and type(body) is bytes, "回执序号或内容异常")
        count = n
        digest = hashlib.sha256(digest + body).digest()
        try:
            data = json.loads(body)
            event = _event(data["payload"]) if data["group"] is None else None
            expected = history.record(data["window"], data["group"], _stamp(data["stamp"]), event)
        except (KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
            raise ValueError("回执格式损坏") from exc
        _require(body == expected, "回执与登记内容不符")
    _require(db.execute("SELECT n,digest FROM endpoint").fetchall() == [(count, digest)],
             "实验绑定、条数或摘要不符")
    return history, count, digest


class Inbox:
    """固定文件、每次调用独立连接。initialize 仅首建，重启后用原计划重开。"""

    def __init__(self, root: Path, plan: Plan):
        self.path = root / "test-delivery.sqlite3"
        self.plan = _plan(plan)

    def _guard(self, new=False):
        root = self.path.parent
        _require(root.is_absolute() and not any(root.is_relative_to(p) for p in (
            "/data/qsys", "/opt/qsys", "/home/ubuntu/qsys",
        )) and root.parent == Path(gettempdir()).resolve()
                 and root.name.startswith("qsys-kpl-") and root.resolve(strict=True) == root, "非隔离目录")
        st = root.stat()
        _require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid()
                 and stat.S_IMODE(st.st_mode) == 0o700, "目录非私有")
        _require(set(root.iterdir()) == (set() if new else {self.path}), "目录已有内容或缺库")
        if not new:
            db = self.path.lstat()
            _require(stat.S_ISREG(db.st_mode) and db.st_nlink == 1 and db.st_uid == os.getuid()
                     and stat.S_IMODE(db.st_mode) == 0o600, "测试库非独占私有文件")
            return str(root), st.st_dev, st.st_ino, db.st_dev, db.st_ino

    @contextmanager
    def _transaction(self, *, new=False, read=False):
        ident = self._guard()
        uri = self.path.as_uri() + ("?mode=ro" if read else "?mode=rw")
        with closing(sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=EXTRA")
            _require(db.execute("PRAGMA synchronous").fetchone() == (3,) and
                     db.execute("PRAGMA journal_mode").fetchone() == ("delete",), "测试库模式错误")
            db.execute("BEGIN" if read else "BEGIN IMMEDIATE")
            try:
                if new:
                    for sql in _SCHEMA:
                        db.execute(sql)
                _require(tuple(r[0] for r in db.execute("SELECT sql FROM sqlite_master ORDER BY name"))
                         == _SCHEMA, "测试库结构错误")
                yield db, ident
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        _require(self._guard() == ident, "测试库身份变化")

    def initialize(self):
        self._guard(new=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with self._transaction(new=True) as (db, identity):
            seed = _seed(self.plan, identity)
            db.execute("INSERT INTO endpoint VALUES (0,?)", (seed,))
            _load(db, self.plan, identity)

    def _append(self, window, at, *, book=None, event=None):
        at = _local(at, self.plan.day)
        started, begin = _wall(), monotonic_ns()
        with self._transaction() as (db, identity):
            history, n, digest = _load(db, self.plan, identity)
            if event is not None:
                event = _normalize(event, Event)
            read, elapsed = _wall(), monotonic_ns() - begin
            if book is None:
                _require(window in _WINDOWS and event == getattr(self.plan, window),
                         "发布与冻结计划不符")
                group = None
            else:
                group = _normalize(book, ledger.Book).group
                _require(book == self.plan.book(group), "组账本错配")
            history.check(window, group, at)
            checked, total = _wall(), monotonic_ns() - begin
            stamp = _Stamp(at, started, read, checked, elapsed, total)
            body = history.record(window, group, stamp, event)
            db.execute("INSERT INTO deliveries VALUES (?,?)", (n + 1, body))
            head = hashlib.sha256(digest + body).digest()
            db.execute("UPDATE endpoint SET n=?,digest=? WHERE n=? AND digest=?", (n + 1, head, n, digest))
            _require(_load(db, self.plan, identity)[1:] == (n + 1, head), "回执写后核对失败")

    def publish(self, window: str, event: Event, at: datetime):
        self._append(window, at, event=event)

    def consume(self, window: str, book: ledger.Book, at: datetime):
        self._append(window, at, book=book)

    def review(self, window: str, cutoff: datetime) -> Review:
        _require(window in _GROUPS, "仅能查询早尾终筛")
        cutoff = _local(cutoff, self.plan.day)
        with self._transaction(read=True) as (db, identity):
            history, _, _ = _load(db, self.plan, identity)
        found = {g: r for (w, g), r in history.receipts.items() if w == window and r.available <= cutoff}
        groups = _GROUPS[window]
        rows = tuple(found[g] for g in groups if g in found)
        missing = tuple(g for g in groups if g not in found)
        if not rows:
            state = "missing"
        elif missing:
            state = "partial"
        elif rows[0].gate:
            state = "blocked"
        elif not rows[0].selection.symbols:
            state = "empty"
        else:
            state = "received"
        return Review(state, rows, missing)
