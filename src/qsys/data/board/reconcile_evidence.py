"""#881 只读复核所给同步证据、当前 U/Z 和留存对账，不证明最终批次或允许排名。"""

from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Mapping
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal

import polars as pl

from qsys.data.board.close_readback import CloseProjection, read_projection
from qsys.data.board.collector_cli import shared_lock
from qsys.data.board.ladder import today_height
from qsys.data.board.reconcile import Observed, reconcile
from qsys.data.pipeline import limit_list_evidence as limits
from qsys.data.pipeline.sync_attempts import AttemptCheck, check_attempts
from qsys.data.query import WarehouseQuery
from qsys.data.query_budget import QueryTempRequired
from qsys.data.storage import Warehouse


@dataclass(frozen=True)
class ReconcileCheck:
    status: Literal["consistent", "rejected"]
    reason: str = ""
    missing_up: int | None = None
    missing_broken: int | None = None
    differences: int | None = None
    attempt: AttemptCheck | None = None
    reconciled_at: datetime | None = None
    close_checked: bool = False
    projection: CloseProjection | None = None


def _local(raw: str, day: date) -> datetime:
    stamp = datetime.fromisoformat(raw)
    if stamp.tzinfo is not None or stamp.date() != day or stamp.isoformat() != raw:
        raise ValueError("invalid board timestamp")
    return stamp


def _observations(con: sqlite3.Connection, day: date, compacted: datetime):
    key = (day.isoformat(),)
    heights = {}
    for symbol, height in con.execute("SELECT symbol, height FROM prev_heights WHERE day=?", key):
        if symbol in heights or not limits._valid_values(symbol, height, None, None):
            return None
        heights[symbol] = height
    if not heights:
        return None

    observed = {}
    for symbol, entered, first, opens, sealed in con.execute(
            "SELECT symbol, entered_at, first_seal, open_times, ever_sealed FROM board WHERE day=?", key):
        if (symbol in observed or type(sealed) is not int or sealed not in (0, 1)
                or type(opens) is not int or not limits._valid_values(symbol, None, opens, None)
                or bool(sealed) != (first is not None) or (not sealed and opens)):
            return None
        entered_at = _local(entered, day)
        first_seal = _local(first, day) if first is not None else None
        if entered_at > compacted or (first_seal and not entered_at <= first_seal <= compacted):
            return None
        observed[symbol] = Observed(symbol, today_height(heights.get(symbol), bool(sealed)),
                                    first_seal, opens)
    return observed


def _check_snapshot(con: sqlite3.Connection, warehouse: Warehouse, day: date,
                    cutoff: datetime, attempt: AttemptCheck, *,
                    check_close: bool, query: WarehouseQuery | None = None) -> ReconcileCheck:
    key = (day.isoformat(),)
    rows = con.execute(
        "SELECT prepared_at, compacted_at, reconciled_at, compact_error, reconcile_error, "
        "heights_error, prev_day FROM day_meta WHERE day=?", key).fetchall()
    if len(rows) != 1 or any(error is not None for error in rows[0][3:6]):
        return ReconcileCheck("rejected", "incomplete_board")
    previous = date.fromisoformat(rows[0][6])
    prepared, compacted, recorded = (_local(raw, day) for raw in rows[0][:3])
    if (previous >= day or previous.isoformat() != rows[0][6]
            or not prepared < compacted < recorded <= cutoff):
        return ReconcileCheck("rejected", "invalid_board_order")
    # 主循环取 now 后才开始对账，不能当作提交时间。同步结束只精确到秒。
    if attempt.finished_at is None or recorded.replace(microsecond=0) <= attempt.finished_at:
        return ReconcileCheck("rejected", "stale_reconciliation")

    observed = _observations(con, day, compacted)
    if not observed:
        return ReconcileCheck("rejected", "invalid_observations")
    external = query is not None
    projection = None
    try:
        if query is None:
            query = WarehouseQuery(warehouse, allow_temp=False)
    except QueryTempRequired:
        return ReconcileCheck("rejected", "query_temp_required")
    with nullcontext() if external else closing(query._con):
        groups = limits.read_limit_rows(day, query)
        if groups is None:
            return ReconcileCheck("rejected", "invalid_limit_keys")
        for kind, binding in (("U", attempt.up), ("Z", attempt.broken)):
            group = groups[kind]
            if (not group or binding is None or len(group) != binding.rows
                    or not all(limits._valid_values(s, h, n, t) for _, s, _, h, n, t in group)
                    or limits._digest(group) != binding.sha256):
                return ReconcileCheck("rejected", "limit_mismatch_" + kind)
        if check_close:
            projection = read_projection(query, day, attempt, groups)
            if isinstance(projection, str):
                return ReconcileCheck("rejected", projection)
    missing_up, missing_broken = (
        sum(symbol not in observed for _, symbol, *_ in groups[k]) for k in ("U", "Z")
    )
    if missing_up or missing_broken:
        return ReconcileCheck("rejected", "missing_observations", missing_up, missing_broken)

    # 原算法只对比 U。直接复用上面校验过的投影，不再次查仓。
    direct = pl.DataFrame(groups["U"], schema=limits._COLUMNS, orient="row", infer_schema_length=None)
    mismatches = reconcile(list(observed.values()), direct)
    expected = {(m.symbol, m.field): (json.dumps(m.observed, default=str),
                                      json.dumps(m.direct, default=str)) for m in mismatches}
    stored = con.execute(
        "SELECT symbol, field, observed, direct FROM mismatches WHERE day=?", key).fetchall()
    actual = {(s, field): (a, b) for s, field, a, b in stored}
    if len(actual) != len(stored) or actual != expected:
        return ReconcileCheck("rejected", "stored_differences_changed")
    return ReconcileCheck("consistent", missing_up=0, missing_broken=0, differences=len(expected),
                          attempt=attempt, reconciled_at=recorded, close_checked=check_close,
                          projection=projection if external else None)


def _readable_database(path: Path) -> bool:
    # BoardStore 固定使用 DELETE。即使 WAL 辅助文件现在存在，最后一个写连接
    # 关闭后 mode=ro 也可能重建它们。本进程自行 open/close 主库还可能释放
    # 同进程其他 SQLite 连接的 POSIX 锁，故隔离读取文件头。
    header = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c",
         "import sys; sys.stdout.buffer.write(open(sys.argv[1], 'rb').read(20))", str(path)],
        capture_output=True, check=True, timeout=5,
    ).stdout
    # SQLite 文件头偏移 18/19 为写/读版本，只接受回滚日志格式。
    return header.startswith(b"SQLite format 3\x00") and header[18:20] == b"\x01\x01"


def check_reconciliation(
    session: date, *, first_day: date, cutoff: datetime, inventory: tuple[str, ...],
    records: Mapping[str, bytes | OSError], warehouse: Warehouse, board_path: Path, lock: Path,
) -> ReconcileCheck:
    """仅用于显式提供的离线输入。调用者保证清单完整、路径和日志模式稳定，仓库与锁对应。"""
    return _check(session, first_day, cutoff, inventory, records, warehouse, board_path, lock,
                  check_close=False)


def check_close_inputs(
    session: date, *, first_day: date, cutoff: datetime, inventory: tuple[str, ...],
    records: Mapping[str, bytes | OSError], warehouse: Warehouse, board_path: Path, lock: Path,
) -> ReconcileCheck:
    """在原对账范围内另核日线、有效 ST 和原轮质检。与 check_reconciliation 同样要求
    调用方提供完整清单、稳定路径与日志模式、对应仓库锁。仅报告这次读取时的投影一致性。
    """
    return _check(session, first_day, cutoff, inventory, records, warehouse, board_path, lock,
                  check_close=True)


def _check(session, first_day, cutoff, inventory, records, warehouse, board_path, lock, *,
           check_close: bool) -> ReconcileCheck:
    try:
        attempt = check_attempts(session, first_day=first_day, cutoff=cutoff,
                                 inventory=inventory, records=records, distinguish_rules=check_close)
        if attempt.status != "candidate_consistent":
            return ReconcileCheck("rejected", attempt.reason)
        if lock is None or not stat.S_ISREG(lock.lstat().st_mode) or lock.samefile(board_path):
            return ReconcileCheck("rejected", "invalid_lock")
        with shared_lock(lock, timeout_s=0):
            if not stat.S_ISREG(board_path.lstat().st_mode) or not _readable_database(board_path):
                return ReconcileCheck("rejected", "invalid_database")
            uri = board_path.absolute().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as con:
                con.execute("PRAGMA query_only=ON")
                con.execute("BEGIN")
                return _check_snapshot(con, warehouse, session, cutoff, attempt,
                                       check_close=check_close)
    except TimeoutError:
        return ReconcileCheck("rejected", "warehouse_busy")
    except Exception:
        # 拒绝损坏的输入、锁或只读查询失败，不向调用者泄露原文、路径和 SQL。
        return ReconcileCheck("rejected", "evidence_unavailable")
