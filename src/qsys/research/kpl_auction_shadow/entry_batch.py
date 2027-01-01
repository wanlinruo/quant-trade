"""#971 单日、单池、单本金的五组 X0 回执核验，仅供离线使用。

调用方独立提供批次、受管日历、完整历史和当日来源清单。清单须从外部原始
事件取得，不能从待核账本派生。这里只验证批内一致性，不认证来源、跨批隔离
或正式计绩资格。历史日仅由 entry_ledger 核对单本账务连续性。
"""

from dataclasses import dataclass, is_dataclass
from datetime import date, datetime, time
from functools import cache
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from qsys.core.calendar import TradingCalendar
from qsys.research.kpl_auction_shadow import entry_ledger as ledger
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ


@dataclass(frozen=True)
class Batch:
    day: date
    experiment: str
    start: date
    pool: str
    capital: int
    version: str
    exit_rule: str

    def book(self, group: str) -> ledger.Book:
        return ledger.Book(self.experiment, self.start, self.pool, group, self.capital, self.version, self.exit_rule)


@dataclass(frozen=True)
class Journal:
    account: str
    receipts: tuple[ledger.Receipt, ...]  # 从实验起始日至当日


@dataclass(frozen=True)
class Evidence:
    receipt: ledger.Receipt
    namespace: str
    event_id: str  # 与 namespace 组成外部事件唯一键，不以组号补前缀
    first_seen: datetime  # 原始事件首见，非标的首次出现
    received: datetime
    fingerprint: str | None  # 仅终筛事件绑定当窗共同输入指纹


@dataclass(frozen=True)
class Manifest:
    account: str
    events: tuple[Evidence, ...]  # 当日逐条有序，不含历史


@dataclass(frozen=True)
class Checked:
    book: ledger.Book
    account: str
    am_count: int
    pm_count: int | None  # A、B 不参与尾窗
    fills: int  # 当日逐笔成交回执数
    settled_at: datetime


def _require(condition, message):
    if not condition:
        raise ValueError(message)


@cache
def _field_types(kind):
    # Symbol 使用延迟注解。只解析本模块和账本声明的固定类型。
    return get_type_hints(kind)


def _normalize(value, expected):
    """按回执声明逐字段检查，防止 True == 1、浮点金额及字符串枚举混过相等判断。"""
    if get_origin(expected) is UnionType:
        _require(type(value) in get_args(expected), "回执联合类型不符")
        expected = type(value)
    if get_origin(expected) is tuple:
        _require(type(value) is tuple, "回执序列类型不符")
        kinds = get_args(expected)
        if kinds[-1] is Ellipsis:
            return tuple(_normalize(item, kinds[0]) for item in value)
        _require(len(value) == len(kinds), "回执元组长度不符")
        return tuple(_normalize(item, kind) for item, kind in zip(value, kinds))
    _require(type(value) is expected, "回执字段类型不符")
    if is_dataclass(expected):
        return expected(**{k: _normalize(getattr(value, k), v) for k, v in _field_types(expected).items()})
    if expected is datetime:
        _require(value.tzinfo is not None and value.utcoffset() is not None, "时标缺少时区")
        return value.astimezone(BJ_TZ)
    if expected is str:
        _require(value and value.strip() == value, "回执标识或依据为空")
    return value


def _by_book(batch, records, kind):
    index = {}
    accounts = set()
    _require(type(records) is tuple and len(records) == 5, "需要五组完整输入")
    for record in records:
        record = _normalize(record, kind)
        if kind is Journal:
            _require(record.receipts, "缺账本回执")
            book = record.receipts[0].book
        else:
            _require(record.events, "缺来源清单")
            book = record.events[0].receipt.book
        _require(book.group in tuple("ABCDE") and book == batch.book(book.group), "批次账本错配")
        _require(book not in index and record.account not in accounts, "重复账本或账户")
        accounts.add(record.account)
        index[book] = record
    return index


def _check_events(rows, events, common, external, settlements):
    _require(len(rows) == len(events), "当日来源条数不符")
    counts = {}
    for row, event in zip(rows, events):
        _require(row == event.receipt, "当日回执与来源不符")
        _require(row.occurred <= event.first_seen <= event.received <= row.available, "首见、实收或可用时标不符")
        key = event.namespace, event.event_id
        payload = row.payload
        if isinstance(payload, ledger.Selection):
            _require(event.fingerprint is not None, "缺终筛输入指纹")
            # 共同终筛可共享，实收与可用时刻由每本分别证明。
            identity = key, event.fingerprint, row.occurred, event.first_seen, payload
            if payload.window in common:
                _require(common[payload.window] == identity, "同窗输入、终筛来源或有序名单不一致")
            else:
                _require(key not in external, "终筛来源复用")
                common[payload.window] = identity
            counts[payload.window] = len(payload.symbols)
        else:
            _require(event.fingerprint is None, "非终筛事件混入共同输入")
            _require(key not in external, "独立来源事件复用")
            if isinstance(payload, ledger.Settlement):
                source = event.namespace, payload.source
                _require(source not in settlements, "独立结算来源复用")
                settlements.add(source)
        external.add(key)
    return counts


def verify_batch(batch: Batch, calendar: TradingCalendar, journals: tuple[Journal, ...],
                 manifests: tuple[Manifest, ...]) -> tuple[Checked, ...]:
    """全部核对成功才按 A–E 返回当日摘要。缺证、错配或账务冲突抛出 ValueError。"""
    batch = _normalize(batch, Batch)
    books = _by_book(batch, journals, Journal)
    sources = _by_book(batch, manifests, Manifest)
    cutoff = datetime.combine(batch.day, time(23, 59, 59), BJ_TZ)
    common = {}
    external = set()
    settlements = set()
    results = []
    for group in "ABCDE":
        book = batch.book(group)
        journal, source = books[book], sources[book]
        _require(journal.account == source.account, "来源账户错配")
        # replay 是截止查询，遇不可见记录即停。日终验收不允许尾部被静默截掉。
        rows = journal.receipts
        _require(all(r.available < cutoff for r in rows), "存在日终截止仍不可见的回执")
        statement = ledger.replay(book, calendar, rows, cutoff)
        _require(statement and statement.settled_at and len(statement.receipts) == len(rows), "缺当日完整结算")
        today = tuple(r for r in rows if r.occurred.date() == batch.day)
        counts = _check_events(today, source.events, common, external, settlements)
        windows = {"am"} if group in "AB" else {"am", "pm"}
        _require(counts.keys() == windows, "终筛窗口缺失或多余")
        fills = sum(isinstance(r.payload, ledger.Execution) for r in today)
        results.append(Checked(book, journal.account, counts["am"], counts.get("pm"), fills, statement.settled_at))
    return tuple(results)
