"""#881 用同一份盘前与收盘材料构造单日候选。最终批次及并发变化由调用方判定。"""

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import polars as pl

from qsys.data.board.concept_breadth import BreadthInputs
from qsys.data.board.concept_evidence import Unavailable, _verify
from qsys.data.board.reconcile_evidence import _check_snapshot
from qsys.data.pipeline.limit_list_evidence import _COLUMNS
from qsys.data.pipeline.sync_attempts import check_attempts
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.queries.sector_archive import ArchiveDay, _digest, _names, _TABLES


@dataclass(frozen=True)
class Candidate:
    archive: ArchiveDay
    previous: date
    version: str


def _copy(con: sqlite3.Connection, board: dict):
    # 仅复制本次只读事务取回的固定列。无类型亲和性，避免把损坏的文本转换成数字。
    for table, (columns, _) in _TABLES.items():
        con.execute(f"CREATE TABLE {table} ({columns})")
        params = ",".join("?" for _ in columns.split(","))
        con.executemany(f"INSERT INTO {table} VALUES ({params})", board[table])
    con.execute("PRAGMA query_only=ON")


def _prepare(query, day, board, con):
    meta, = board["day_meta"]
    previous = date.fromisoformat(meta[2])
    if not 0 < (day - previous).days <= 31:
        raise ValueError("invalid previous session")
    calendar = query.trading_calendar(previous, day)
    dates = [previous + timedelta(days=i) for i in range((day - previous).days + 1)]
    if (calendar.schema["is_open"] != pl.Boolean
            or calendar.select("market", "dt", "is_open").rows() != [
                ("SSE", d, d in (previous, day)) for d in dates]):
        raise ValueError("incomplete session calendar")
    snapshot = _verify(con, day)
    if isinstance(snapshot, Unavailable):
        raise ValueError(snapshot.reason)
    fetched = snapshot.fetched_at
    if fetched.tzinfo is not None:
        fetched = fetched.astimezone(LOCAL_TZ).replace(tzinfo=None)
    if not fetched <= datetime.fromisoformat(meta[1]) < datetime.combine(day, time(9, 15)):
        raise ValueError("invalid preparation")
    return previous, calendar, snapshot


def candidate(warehouse: Warehouse, query: WarehouseQuery, day: date, board: dict,
              records: dict[str, bytes], cutoff: datetime) -> Candidate:
    attempt = check_attempts(day, first_day=day, cutoff=cutoff, inventory=tuple(records),
                             records=records, distinguish_rules=True)
    if attempt.status != "candidate_consistent":
        raise ValueError(attempt.reason)
    with closing(sqlite3.connect(":memory:")) as con:
        _copy(con, board)
        previous, calendar, snapshot = _prepare(query, day, board, con)
        result = _check_snapshot(con, warehouse, day, cutoff, attempt, check_close=True, query=query)
    close = result.projection
    if (result.status != "consistent" or close is None or result.reconciled_at is None
            or result.differences is None):
        raise ValueError(result.reason)
    names, name_rows = _names(query.security_name_history(), day, close.daily)
    version = _digest(dict(board=board, calendar=calendar.select("dt", "is_open").rows(),
                           names=name_rows, verification=close.verification,
                           runs={k: hashlib.sha256(v).hexdigest() for k, v in records.items()}))
    daily = pl.DataFrame([(s, day, *row) for s, row in close.daily.items()],
                         schema=["symbol", "dt", "close", "pre_close", "amount"],
                         orient="row", infer_schema_length=None)
    flags = pl.DataFrame([(s, day, row[0]) for s, row in close.states.items()],
                         schema=["symbol", "dt", "is_st"], orient="row")
    limits = pl.DataFrame([(day, *row[1:]) for group in close.groups.values() for row in group],
                          schema=_COLUMNS, orient="row", infer_schema_length=None)
    archive = ArchiveDay(BreadthInputs(snapshot, daily, flags, limits), names,
                         {code: name for _, code, name, _, _ in board["concepts"]},
                         result.reconciled_at, result.differences)
    return Candidate(archive, previous, version)
