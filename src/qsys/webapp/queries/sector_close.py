"""#881 单日收盘只读维护诊断。须先确认写任务终态，避开定时作业。

仅覆盖受管锁、当前可见和看板已见的批次。不能证明无锁写入或整机回退未发生。
禁止在 Web 请求中执行，不产生正式榜资格。
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from qsys.data.board import late_reconcile as late
from qsys.data.board.reconcile_evidence import _readable_database
from qsys.data.pipeline import sector_epoch as epoch, sector_files as files
from qsys.data.pipeline.sync_attempts import (
    _OPTIONAL, _TABLES, _candidate_error, _count, _time, _unique, _valid_day, check_attempts,
)
from qsys.data.query import WarehouseQuery
from qsys.data.query_budget import query_budget
from qsys.data.storage import Warehouse
from qsys.ops.services import SUCCEEDED, WARNING
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.queries.sector_archive import _board_rows, _completed_run
from qsys.webapp.queries.sector_candidate import candidate

_BOARD = Path("/data/qsys/var-prod/limit-up-board/board.sqlite3")


def _now():
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def _window(start, deadline):
    now = _now()
    if not (monotonic() < deadline and time(19, 45) <= start.time() and now.time() < time(19, 55)
            and start <= now < start + timedelta(seconds=30) and now.date() == start.date()):
        raise ValueError("outside window")


def _heartbeat(day):
    # 心跳原子替换，不能比较状态文件或父目录的 mtime。
    status = json.loads(epoch._read(_BOARD.with_name("status.json"), 65536), object_pairs_hook=_unique)
    stamp = _time(status["loop_at"])
    if not (status["day"] == day.isoformat() and stamp.date() == day
            and timedelta(0) <= _now() - stamp <= timedelta(seconds=30)
            and status["phase"] == "idle" and status["error"] is None
            and status["recheck"] in ("covered", "updated")):
        raise ValueError("board unavailable")
    return stamp


def _catalog(day, digest, identities):
    root = epoch._RUNS
    legacy = root / day.strftime("%Y/%m/%d")
    if legacy in identities:
        for i, path in enumerate(legacy.iterdir()):
            if i >= 512 or path.name.startswith("catalog-verify-"):
                raise ValueError("ambiguous catalog")
    folder = root
    for part in ("catalog-verify", *day.strftime("%Y/%m/%d").split("/")):
        folder /= part
        identities[folder] = late._identity(folder, directory=True)
    path, = folder.iterdir()
    identities[path] = late._identity(path)
    raw = epoch._read(path)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("catalog changed")
    run = json.loads(raw, object_pairs_hook=_unique)
    if (path.name != run["run_id"] + ".json"
            or not time(19, 40) <= _time(run["started_at"]).time() < time(20)):
        raise ValueError("unexpected catalog")
    return run["run_id"]


def _snapshot(start, deadline):
    day = start.date()
    _window(start, deadline)
    with files.read_snapshot(day, start) as pair:
        records, identities = late._inventory(files._LOCK, day)
        catalog = _catalog(day, pair.catalog_record_sha256, identities)
        identities[_BOARD] = late._identity(_BOARD)
        for path, identity in identities.items():
            if late._identity(path, directory=path.is_dir()) != identity:
                raise ValueError("inventory changed")
    return pair, records, identities, catalog


def _check_early(run, cutoff, verified_fields):
    steps = run["steps"]
    tables = [step["table"] for step in steps]
    if tables != [name for name in _TABLES if name not in _OPTIONAL or name in tables]:
        raise ValueError("incomplete early batch")
    progress = steps[-1]["progress"]
    if "sync_consistency" in progress:
        if _candidate_error(run, cutoff):
            raise ValueError("invalid early proof")
        return
    # 唯一无摘要例外是目标日 U/Z 均明确返回空，不能把缺步骤或请求失败当作空。
    limits = steps[tables.index("limit_list_daily")]
    days = limits["progress"]["limit_list_evidence"]["days"]
    target = days[run["session"]]
    # 晚轮字段数已经 check_attempts 按当前增量规则全集核定。
    daily = steps[tables.index("tushare_daily")]["rows"]
    if not (_count(daily, 1) and daily == steps[tables.index("stock_st_daily")]["rows"]
            and set(days) == {run["session"]} and _valid_day(target)
            and all(req["error"] == "empty" for req in target["requests"].values())
            and limits["rows"] == 0 and progress["verification_run_id"]
            and _count(progress["field_results"], 1) and progress["field_results"] == verified_fields
            and progress["blocking_rules"] == []
            and all(_count(progress[k]) and progress[k] == 0
                    for k in ("blocking_field_results", "blocking_rule_count"))):
        raise ValueError("ambiguous early response")


def _attempt(start, pair, records):
    day = start.date()
    attempt = check_attempts(day, first_day=day, cutoff=start, inventory=tuple(records), records=records)
    if attempt.status != "candidate_consistent" or len(records) != 2:
        raise ValueError("unexpected attempts")
    # 只接受两个独立的时段批次。早轮请求允许为空，但不能缺失或身份冲突。
    batches = []
    for hour, key in zip((17, 19), sorted(records), strict=True):
        run = _completed_run(Path(key), day, records[key])
        if (not key.startswith("tushare-sync/") or _time(run["started_at"]).hour != hour
                or run["status"] not in (SUCCEEDED, WARNING) or run["error"]
                or any(step["status"] not in (SUCCEEDED, WARNING) or step["error"] for step in run["steps"])):
            raise ValueError("unexpected batch")
        if hour == 17:
            _check_early(run, start, attempt.close.verification_rows)
        batches.append((run["run_id"], run["status"]))
    latest, = attempt.sources
    if hashlib.sha256(records[latest]).hexdigest() != pair.sync_record_sha256:
        raise ValueError("unbound sync")
    return attempt, batches


def _seen(day, records, deadline):
    expected = sorted((path, *late._receipt(day, path, raw)) for path, raw in records.items())
    if not _readable_database(_BOARD) or any(not key or not digest for _, key, digest in expected):
        raise ValueError("invalid board")
    stop = min(deadline, monotonic() + 2)
    with closing(sqlite3.connect(_BOARD.as_uri() + "?mode=ro", uri=True, timeout=0)) as con:
        con.set_progress_handler(lambda: int(monotonic() >= stop), 1000)
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        if con.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise ValueError("invalid journal")
        rows = con.execute("SELECT path,identity,digest FROM reconcile_seen WHERE day=? ORDER BY path LIMIT 3",
                           (day.isoformat(),)).fetchall()
        if rows != expected:
            raise ValueError("board inventory mismatch")
        if monotonic() >= stop:
            raise TimeoutError("board read deadline")


def diagnose():
    stage = "window"
    try:
        deadline = monotonic() + 30
        start = _now()
        day = start.date()
        _window(start, deadline)
        stage = "heartbeat"
        first = _heartbeat(day)
        stage = "snapshot"
        before = _snapshot(start, deadline)
        pair, records, _, catalog = before
        stage = "attempts"
        attempt, batches = _attempt(start, pair, records)
        stage = "board"
        _seen(day, records, deadline)
        rows = _board_rows(_BOARD, (day,), deadline)[day]
        # SQLite 事务和仓库共享锁都已退出，较重的逐值核验不得占用写入窗口。
        stage = "candidate"
        _window(start, deadline)
        with TemporaryDirectory() as tmp, query_budget(memory_limit_mb=512, temp_root=Path(tmp),
                                                        max_temp_directory_mb=512, threads=1):
            warehouse = Warehouse(epoch._WAREHOUSE)
            result = candidate(warehouse, WarehouseQuery(warehouse), day, rows, records, start)
        stage = "recheck"
        _window(start, deadline)
        _seen(day, records, deadline)
        if first > _heartbeat(day) or before != _snapshot(start, deadline):
            raise ValueError("changed snapshot")
        _window(start, deadline)
        return _report(start, result, attempt, batches, catalog, pair)
    except Exception:
        # 不在日志写入原文、SQL、路径或部分核验结果。
        return dict(status="blocked", official=False, stage=stage)


def _report(start, result, attempt, batches, catalog, pair):
    return dict(status="verified", official=False, day=str(start.date()), previous=str(result.previous),
                cutoff=start.isoformat(), sync=attempt.run_id, batches=batches,
                catalog=catalog, **asdict(pair),
                version=result.version, reconciled_at=result.archive.reconciled_at.isoformat(),
                differences=result.archive.differences, up=attempt.up.rows, broken=attempt.broken.rows)


def main():
    report = diagnose()
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
