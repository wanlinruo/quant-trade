"""#881 当日晚轮同步后补做看板对账，仅覆盖可见回执，不授予正式榜资格。"""

import hashlib
import json
import sqlite3
import stat
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path
from time import monotonic

from qsys.data.board.collector_cli import shared_lock
from qsys.data.board.reconcile import reconcile
from qsys.data.board.reconcile_evidence import _check_snapshot, _local, _observations
from qsys.data.pipeline.sync_attempts import _time, _unique, check_attempts
from qsys.data.query import WarehouseQuery


def in_window(now: datetime) -> bool:
    # 避开 19:00 同步（随机延迟 180s）和 19:40 质检的非阻塞独占锁。
    t = now.time()
    return time(19, 10) <= t <= time(23, 30) and not time(19, 35) <= t < time(19, 45)


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _identity(path: Path, *, directory=False):
    info = path.lstat()
    _require(not stat.S_ISLNK(info.st_mode), "alias")
    _require(path.is_absolute() and path.resolve(strict=True) == path, "alias")
    _require(stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "invalid_path")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _inventory(lock: Path, day: date):
    root = lock.parent / "service-runs"
    identities = {lock: _identity(lock)}
    records = {}
    size = 0
    for base in (root, root / "tushare-sync"):
        identities[base] = _identity(base, directory=True)
        folder = base
        for part in day.strftime("%Y/%m/%d").split("/"):
            folder /= part
            try:
                identities[folder] = _identity(folder, directory=True)
            except FileNotFoundError:
                if base != root:
                    raise
                break
        else:
            for i, path in enumerate(folder.iterdir()):
                _require(i < 512, "too_many_files")
                if base == root and not path.name.startswith("tushare-sync-"):
                    continue
                identity = identities[path] = _identity(path)
                size += identity[2]
                _require(path.suffix == ".json" and 0 < identity[2] <= 8 * 1024**2
                         and size <= 16 * 1024**2 and len(records) < 64, "invalid_receipt")
                with path.open("rb") as fd:
                    raw = fd.read(identity[2] + 1)
                _require(len(raw) == identity[2] and _identity(path) == identity, "changed_receipt")
                records[path.relative_to(root).as_posix()] = raw
    return records, identities


def _receipt(day, path, raw):
    # ServiceRun 每步会原子替换同一路径。只有身份完整的运行态可继续变化。
    digest = hashlib.sha256(raw).hexdigest()
    try:
        run = json.loads(raw.decode(), object_pairs_hook=_unique)
        started = _time(run["started_at"])
        pid = run["pid"]
        name = f"tushare-sync-{started:%H%M%S}-{pid}"
        if (run["service"] == "tushare-sync" and type(pid) is int and 0 < pid < 10**12
                and started.date() == day and run["run_id"] == name and Path(path).name == name + ".json"
                and isinstance(run["host"], str) and run["host"]):
            identity = json.dumps([name, run["started_at"], run["host"]])
            if run["status"] == "running" and run["finished_at"] is None:
                return identity, None
            return identity, digest
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return "", digest


def _remember(board, day, records):
    """单独提交，锁忙、核验拒绝或主事务回滚后也不能遗忘曾见的失败批次。"""
    observed = {p: _receipt(day, p, raw) for p, raw in records.items()}
    key = day.isoformat()
    with closing(sqlite3.connect(board.as_uri() + "?mode=rw", uri=True, timeout=0)) as con, con:
        _require(con.execute("PRAGMA journal_mode").fetchone() == ("delete",), "invalid_journal")
        con.execute("BEGIN IMMEDIATE")
        con.execute("""CREATE TABLE IF NOT EXISTS reconcile_seen(
            day TEXT NOT NULL, path TEXT NOT NULL, identity TEXT NOT NULL, digest TEXT,
            PRIMARY KEY(day,path))""")
        known = {p: (identity, digest) for p, identity, digest in con.execute(
            "SELECT path,identity,digest FROM reconcile_seen WHERE day=?", (key,))}
        valid = known.keys() <= observed.keys()
        for path, (identity, digest) in observed.items():
            if path not in known:
                con.execute("INSERT INTO reconcile_seen VALUES(?,?,?,?)", (key, path, identity, digest))
            elif known[path] == (identity, None) and identity and digest is not None:
                con.execute("UPDATE reconcile_seen SET digest=? WHERE day=? AND path=?", (digest, key, path))
            elif known[path] != (identity, digest):
                valid = False
            valid = valid and bool(identity)
    _require(valid, "changed_history")


def _old(con, day):
    rows = con.execute("""SELECT prepared_at,compacted_at,reconciled_at,reconcile_error
                          FROM day_meta WHERE day=?""", (day.isoformat(),)).fetchall()
    _require(len(rows) == 1 and rows[0][3] is None, "invalid_meta")
    prepared, compacted, recorded = (_local(raw, day) for raw in rows[0][:3])
    _require(prepared < compacted < recorded, "invalid_order")
    return compacted, recorded


def _archive(con, day, observed):
    rows = con.execute("""SELECT symbol,field,observed,direct FROM mismatches
                          WHERE day=? ORDER BY symbol,field""", (day.isoformat(),)).fetchall()
    seen = set()
    for symbol, field, old, new in rows:
        _require(symbol in observed and field in ("open_times", "height", "first_seal")
                 and (symbol, field) not in seen, "invalid_history")
        seen.add((symbol, field))
        item = observed[symbol]
        _require(old == json.dumps(getattr(item, field), default=str), "invalid_observation")
        value = json.loads(new)
        if field == "first_seal":
            _require(isinstance(value, str), "invalid_time")
            stamp = datetime.fromisoformat(value)
            _require(stamp.date() == day and str(stamp) == value and item.first_seal is not None
                     and abs((stamp - item.first_seal).total_seconds()) > 15, "invalid_time")
        else:
            _require(type(value) is int and value >= 0, "invalid_count")
        _require(json.dumps(value) == new and old != new, "invalid_direct")
    return json.dumps(rows, separators=(",", ":"))


def _replace(con, query, day, now, attempt, records, previous):
    compacted, recorded = _old(con, day)
    _require(recorded == previous, "changed_board")
    observed = _observations(con, day, compacted)
    _require(observed, "missing_observations")
    history = _archive(con, day, observed)
    key = day.isoformat()
    hashes = {p: hashlib.sha256(raw).hexdigest() for p, raw in records.items()}
    con.execute("""CREATE TABLE IF NOT EXISTS reconcile_history(
        day TEXT NOT NULL, previous_at TEXT NOT NULL, previous_rows TEXT NOT NULL,
        run_id TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
        receipts TEXT NOT NULL, replaced_at TEXT NOT NULL,
        PRIMARY KEY(day, previous_at), UNIQUE(day, run_id), UNIQUE(day, replaced_at))""")
    last = None
    for prior, raw, replaced in con.execute(
            "SELECT previous_at,receipts,replaced_at FROM reconcile_history WHERE day=? ORDER BY previous_at",
            (key,)):
        bound = json.loads(raw)
        _require(isinstance(bound, dict) and bound and bound.items() <= hashes.items()
                 and (last is None or prior == last) and prior < replaced, "changed_history")
        last = replaced
    _require(last is None or last == previous.isoformat(), "changed_previous")
    con.execute("INSERT INTO reconcile_history VALUES(?,?,?,?,?,?,?,?)",
                (key, recorded.isoformat(), history, attempt.run_id, attempt.started_at,
                 attempt.finished_at.isoformat(), json.dumps(hashes, sort_keys=True), now.isoformat()))
    direct = query.limit_list(None, day, day)
    differences = reconcile(list(observed.values()), direct)
    con.execute("DELETE FROM mismatches WHERE day=?", (key,))
    con.executemany("INSERT INTO mismatches VALUES(?,?,?,?,?)", [
        (key, m.symbol, m.field, json.dumps(m.observed, default=str), json.dumps(m.direct, default=str))
        for m in differences])
    con.execute("UPDATE day_meta SET reconciled_at=? WHERE day=?", (now.isoformat(), key))
    result = _check_snapshot(con, query._wh, day, now, attempt, check_close=False, query=query)
    _require(result.status == "consistent" and result.reconciled_at == now, "recheck_failed")


def refresh(board: Path, lock: Path, query: WarehouseQuery, now: datetime,
            clock: Callable[[], datetime]) -> str:
    """先在锁外排除无须更新的轮次。仓库锁内只用零等待的 SQLite 事务。"""
    day = now.date()
    if not in_window(now):
        return "outside_window"
    _identity(board)
    snapshot = _inventory(lock, day)
    records, _ = snapshot
    _remember(board, day, records)
    db = _identity(board)
    attempt = check_attempts(day, first_day=day, cutoff=now, inventory=tuple(records), records=records)
    if attempt.status != "candidate_consistent":
        return "ineligible"
    if datetime.fromisoformat(attempt.started_at).time() < time(19):
        return "early"
    with closing(sqlite3.connect(board.as_uri() + "?mode=ro", uri=True, timeout=0)) as con:
        _, previous = _old(con, day)
    if previous.replace(microsecond=0) > attempt.finished_at:
        return "covered"
    if now.replace(microsecond=0) <= attempt.finished_at:
        return "too_soon"

    deadline = monotonic() + 5

    changed = None

    def stable():
        nonlocal changed
        actual = _inventory(lock, day)
        if actual != snapshot:
            changed = actual[0]
            raise ValueError("changed_inventory")
        current = clock()
        _require(now <= current and current.date() == day and in_window(current)
                 and monotonic() < deadline, "window_changed")

    try:
        stable()
        with shared_lock(lock, timeout_s=0):
            stable()
            _require(_identity(board) == db, "changed_board")
            with closing(sqlite3.connect(board.as_uri() + "?mode=rw", uri=True, timeout=0)) as con, con:
                _require(con.execute("PRAGMA journal_mode").fetchone() == ("delete",), "invalid_journal")
                con.execute("BEGIN IMMEDIATE")
                _replace(con, query, day, now, attempt, records, previous)
                _require(_identity(board)[:2] == db[:2], "changed_database")
                stable()
        return "updated"
    finally:
        if changed is not None:
            _remember(board, day, changed)
