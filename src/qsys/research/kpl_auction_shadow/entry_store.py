"""#971 离线保存外部执行证据，独立账本通过五组核验后才能封日。

调用方负责可信私有本地文件、连接独占、路径权限和独立备份。每次连接要求
DELETE + synchronous=EXTRA。摘要检查意外损坏，不防整库回退或重写。
不提供盘中查询。受理时间是本库接收时刻，不代替来源的实收和可用时间。
"""

from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import date, datetime, time, timedelta
import hashlib
import json
import sqlite3

from qsys.core.calendar import TradingCalendar
from qsys.core.trading import Side
from qsys.core.types import Market, Symbol
from qsys.research.kpl_auction_shadow import entry_batch as batch
from qsys.research.kpl_auction_shadow import entry_ledger as ledger
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ

_GROUPS = "ABCDE"
_SCHEMA = (
    "CREATE TABLE entry_head (n INTEGER PRIMARY KEY, digest BLOB NOT NULL)",
    "CREATE TABLE entry_v1 (n INTEGER PRIMARY KEY, body BLOB NOT NULL, digest BLOB NOT NULL)",
)
_START = hashlib.sha256(b"kpl-entry-store-v1").digest()


@dataclass(frozen=True)
class _Registration:
    target: batch.Batch
    accounts: tuple[str, ...]  # A 至 E


@dataclass(frozen=True)
class Delivery:
    account: str
    event: batch.Evidence
    accepted_at: datetime


@dataclass(frozen=True)
class Seal:
    day: date
    journals: tuple[batch.Journal, ...]  # 当日独立增量，按 A 至 E
    spans: tuple[tuple[int, int, int], ...]  # 首序号、尾序号、数量


@dataclass(frozen=True)
class Snapshot:
    deliveries: tuple[Delivery, ...]  # 包含待核日
    seals: tuple[Seal, ...]
    digest: bytes


_TYPES = {cls.__name__: cls for cls in (
    _Registration, Delivery, Seal, batch.Batch, batch.Journal, batch.Evidence, ledger.Receipt, ledger.Book,
    ledger.Open, ledger.Selection, ledger.Plan, ledger.Submitted, ledger.Blocked, ledger.Execution,
    ledger.CancelRequested, ledger.Cancelled, ledger.Mark, ledger.Settlement, Symbol,
)}


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _pack(value):
    if type(value) is tuple:
        return [_pack(item) for item in value]
    if type(value) in (datetime, date):
        return {type(value).__name__: value.isoformat()}
    if type(value) in (Market, Side):
        return {type(value).__name__: value.value}
    if is_dataclass(value):
        return {type(value).__name__: {f.name: _pack(getattr(value, f.name)) for f in fields(value)}}
    return value


def _unpack(value):
    if type(value) is list:
        return tuple(_unpack(item) for item in value)
    if type(value) is not dict:
        return value
    _require(len(value) == 1, "存储类型标签无效")
    (name, data), = value.items()
    if name in ("date", "datetime", "Market", "Side"):
        _require(type(data) is str, "标量编码无效")
        return {"date": date.fromisoformat, "datetime": datetime.fromisoformat,
                "Market": Market, "Side": Side}[name](data)
    cls = _TYPES.get(name)
    _require(cls and type(data) is dict and data.keys() == {f.name for f in fields(cls)}, "未知类型或字段")
    return cls(**{k: _unpack(v) for k, v in data.items()})


def _encode(record):
    return json.dumps(_pack(record), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode()


def _decode(body):
    try:
        item = _unpack(json.loads(body))
        _require(type(item) in (_Registration, Delivery, Seal), "存储记录类型不符")
        item = batch._normalize(item, type(item))
        _require(_encode(item) == body, "非规范存储内容")
        return item
    except (TypeError, AttributeError, OverflowError, RecursionError) as exc:
        raise ValueError("存储内容损坏") from exc


@contextmanager
def _transaction(db, *, initialize=False):
    _require(not db.in_transaction, "连接已有事务")
    names = {name: path for _, name, path in db.execute("PRAGMA database_list")}
    _require(names.get("main") and names.keys() <= {"main", "temp"}, "只接受专用持久库")
    for key, expected in (("main.journal_mode", "delete"), ("main.synchronous", 3), ("query_only", 0),
                          ("writable_schema", 0), ("ignore_check_constraints", 0), ("read_uncommitted", 0),
                          ("main.application_id", 0), ("main.user_version", 0)):
        _require(db.execute(f"PRAGMA {key}").fetchone() == (expected,), f"不安全或非专用连接 {key}")
    db.execute("BEGIN IMMEDIATE")
    try:
        _require(db.in_transaction, "未进入写事务")
        _require(not db.execute("SELECT 1 FROM temp.sqlite_master").fetchone(), "连接存在临时对象")
        sql = "SELECT sql FROM main.sqlite_master ORDER BY name"
        if initialize:
            _require(not db.execute(sql).fetchall() and db.execute("PRAGMA main.schema_version").fetchone() == (0,),
                     "仅允许空白新库")
            for ddl in _SCHEMA:
                db.execute(ddl)
        _require(tuple(row[0] for row in db.execute(sql)) == _SCHEMA, "专属库结构不符")
        yield
        db.execute("COMMIT")
        _require(not db.in_transaction, "事务未提交")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
            _require(not db.in_transaction, "事务回滚失败，须弃用连接")
        raise


def _write(db, n, previous, record):
    body = _encode(record)
    digest = hashlib.sha256(previous + body).digest()
    db.execute("INSERT INTO main.entry_v1 VALUES(?,?,?)", (n, body, digest))
    if n == 1:
        db.execute("INSERT INTO main.entry_head VALUES(?,?)", (n, digest))
    else:
        db.execute("UPDATE main.entry_head SET n=?, digest=? WHERE n=? AND digest=?",
                   (n, digest, n - 1, previous))
    # SQLite 跳过语句时 rowcount 可能沿用上次的变更数。提交前回读两张表。
    row = db.execute("SELECT body,digest FROM main.entry_v1 WHERE n=?", (n,)).fetchone()
    head = db.execute("SELECT n,digest FROM main.entry_head").fetchall()
    _require(row == (body, digest) and head == [(n, digest)], "回执或末端记录写后核对失败")


def _records(db, registration):
    digest = _START
    records = []
    for n, body, expected in db.execute("SELECT n, body, digest FROM main.entry_v1 ORDER BY n"):
        _require(n == len(records) + 1 and type(body) is bytes, "记录缺失或编码不符")
        digest = hashlib.sha256(digest + body).digest()
        _require(digest == expected, "记录摘要不符")
        records.append(_decode(body))
    _require(db.execute("SELECT n,digest FROM main.entry_head").fetchall() == [(len(records), digest)],
             "末端记录不符")
    _require(records and records[0] == registration, "实验或账户绑定不符")
    return records[1:], digest


def _spans(journals):
    _require(all(j.receipts for j in journals), "缺当日账本")
    return tuple((j.receipts[0].seq, j.receipts[-1].seq, len(j.receipts)) for j in journals)


def _check_pending(target, calendar, history, pending):
    cutoff = datetime.combine(target.day, time(23, 59, 59), BJ_TZ)
    known = {e.receipt.payload.window: e.receipt.occurred
             for events in pending for e in events if isinstance(e.receipt.payload, ledger.Selection)}
    for group, previous, events in zip(_GROUPS, history, pending):
        if not events:
            continue
        rows = previous + tuple(e.receipt for e in events)
        state = ledger.replay(target.book(group), calendar, rows, cutoff)
        _require(state and len(state.receipts) == len(rows), "当日存在未读回执")
        if not state.settled_at:
            # 核账要求收盘估值、结算各自严格晚于前一回执可用秒。
            close = calendar.close_time(target.day).replace(tzinfo=BJ_TZ)
            marked = state.current and state.current.price_at == close
            remaining = timedelta(seconds=1 if marked else 2)
            _require(rows[-1].available < cutoff - remaining, "剩余时间不足以完成收盘估值和结算")
        windows = {e.receipt.payload.window for e in events if isinstance(e.receipt.payload, ledger.Selection)}
        required = {"am"} if group in "AB" else {"am", "pm"}
        _require(windows <= required, "该组不允许尾窗")
        for window in required - windows:
            _require(window not in known or rows[-1].occurred <= known[window], "已越过共同终筛时刻")
        last = rows[-1].occurred.time()
        _require(last < time(10) or "am" in windows, "早窗已过且缺终筛")
        _require(last < time(14, 46) or windows == required, "尾窗已过且缺终筛")


def _verify(registration, calendar, records):
    """一次按落库顺序还原。已封日重验两侧，待核日只检查已知前缀。"""
    target, accounts = registration.target, registration.accounts
    history = [() for _ in accounts]
    pending = [[] for _ in accounts]
    external, common, settlements = set(), {}, set()
    settlement_names = set()
    last_seal = None
    for item in records:
        if last_seal is not None:
            target = replace(target, day=calendar.next_session(last_seal))
            last_seal = None
        if type(item) is Delivery:
            e = item.event
            r = e.receipt
            _require(item.account in accounts, "账户未登记")
            i = accounts.index(item.account)
            _require(r.book == target.book(_GROUPS[i]) and r.occurred.date() == target.day, "账户或交易日错配")
            _require(r.available <= item.accepted_at, "不能接收尚不可用的回执")
            batch._check_events((r,), (e,), common, external, settlements)
            if isinstance(r.payload, ledger.Settlement):
                _require(r.payload.source not in settlement_names, "同日结算来源名复用")
                settlement_names.add(r.payload.source)
            pending[i].append(e)
        else:
            _require(type(item) is Seal and item.day == target.day, "封存日期不连续")
            _require(tuple(j.account for j in item.journals) == accounts and item.spans == _spans(item.journals),
                     "封存账户或范围不符")
            _require(all(r.occurred.date() == target.day for j in item.journals for r in j.receipts), "增量日期不符")
            history = [prev + j.receipts for prev, j in zip(history, item.journals)]
            journals = tuple(batch.Journal(a, rows) for a, rows in zip(accounts, history))
            manifests = tuple(batch.Manifest(a, tuple(events)) for a, events in zip(accounts, pending))
            batch.verify_batch(target, calendar, journals, manifests)
            last_seal = item.day
            pending = [[] for _ in accounts]
            common, settlements = {}, set()
            settlement_names.clear()
    _check_pending(target, calendar, history, pending)


class Store:
    """可信专用连接由调用方管理。提交结果未知时先 read，禁止覆盖未核记录。"""

    def __init__(self, db: sqlite3.Connection, calendar: TradingCalendar, target: batch.Batch,
                 accounts: tuple[str, ...]):
        self.db = db
        self.calendar = calendar
        self.registration = batch._normalize(_Registration(target, accounts), _Registration)
        _require(len(accounts) == len(set(accounts)) == 5, "需要按 A–E 排列的五个独立账户")
        _require(target.day == target.start and calendar.is_trading_day(target.start), "登记起始日不符")
        ledger.replay(target.book("A"), calendar, (), datetime.combine(target.day, time(), BJ_TZ))

    def initialize(self):
        with _transaction(self.db, initialize=True):
            _write(self.db, 1, _START, self.registration)
            self._load()

    def _load(self):
        records, digest = _records(self.db, self.registration)
        _verify(self.registration, self.calendar, records)
        return records, digest

    def read(self) -> Snapshot:
        with _transaction(self.db):
            records, digest = self._load()
            return Snapshot(tuple(r for r in records if type(r) is Delivery),
                            tuple(r for r in records if type(r) is Seal), digest)

    def _extend(self, records, digest, item):
        _verify(self.registration, self.calendar, [*records, item])
        _write(self.db, len(records) + 2, digest, item)

    def append(self, account: str, event: batch.Evidence) -> Delivery:
        with _transaction(self.db):
            records, digest = self._load()
            new = batch._normalize(Delivery(account, event, datetime.now(BJ_TZ)), Delivery)
            for old in records:
                if type(old) is Delivery and old.account == new.account and old.event == new.event:
                    return old
            self._extend(records, digest, new)
            return new

    def seal(self, day: date, journals: tuple[batch.Journal, ...]) -> Seal:
        """只接受独立传入的完整历史，重送旧日仍须核对截至该日的全部内容。"""
        with _transaction(self.db):
            records, digest = self._load()
            target = replace(self.registration.target, day=batch._normalize(day, date))
            indexed = batch._by_book(target, journals, batch.Journal)
            ordered = tuple(indexed[target.book(g)] for g in _GROUPS)
            seals = [r for r in records if type(r) is Seal]
            increments = []
            for i, j in enumerate(ordered):
                prefix = tuple(r for s in seals if s.day < day for r in s.journals[i].receipts)
                _require(j.receipts[:len(prefix)] == prefix, "独立账本历史已更改")
                increments.append(batch.Journal(j.account, j.receipts[len(prefix):]))
            new = Seal(day, tuple(increments), _spans(increments))
            for old in seals:
                if old.day == day:
                    _require(old == new, "同日封存内容冲突")
                    return old
            self._extend(records, digest, new)
            return new
