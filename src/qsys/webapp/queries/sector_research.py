"""#881 逐日独立审定的盘后研究。缺原轮证明，永不作为正式输入。"""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path

import polars as pl

from qsys.data.board.close_readback import _states
from qsys.data.board.concept_breadth import BreadthInputs
from qsys.data.board.reconcile import reconcile
from qsys.data.board.reconcile_evidence import _local, _observations
from qsys.data.pipeline import limit_list_evidence as limits, sector_epoch as epoch
from qsys.data.pipeline.sync_attempts import _time
from qsys.data.query import WarehouseQuery
from qsys.data.suspensions import suspended_no_bar_keys
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.queries.sector_archive import (
    ArchiveDay, _DAILY, _board_rows, _budget, _digest, _identity, _names, _runs,
)
from qsys.webapp.queries.sector_candidate import Candidate, _copy, _prepare
from qsys.webapp.queries.sector_sessions import _validate_history, read_candidates

# 仅此日。公告 2026-109、双路复算和原件摘要见 #881、#942。
DAY = date(2026, 12, 22)
PREVIOUS = date(2026, 12, 21)
EXCLUDED = "603360.SH"
REVIEWED = datetime(2026, 12, 23, 0, 9, 32, tzinfo=LOCAL_TZ)
_PREVIOUS_VERSION = "4323c3c9699650e35947a88013122f4551668e427395fd2d5a80bb8fab0d84a3"
_MATERIAL = "abf8a35dafc7e04da5f39efef289462e78c336402a7acacbc0ad4441dd94e28b"
_ORIGINAL = "20261222T190503702967"
_RECHECK = "20261222T224130468792"
_SYNCS = {
    "tushare-sync/2026/12/22/tushare-sync-170211-523807.json":
        "7e9a4d41423ca365ab634357f61592fa379dac3f184cc7b74489c0f20ceb0c28",
    "tushare-sync/2026/12/22/tushare-sync-190038-564287.json":
        "4f76e0e8943fa3509bd0b56c262854ec9272995806bc23b6f689f4ec14ffd890",
}
_CATALOG = {
    "catalog-verify-194003-579812.json": "ae3a2b0a94db25012e1a9a5cb6f1cf3f59968bff1820df2260c18d19f2d1891f",
    "catalog-verify-224130-665580.json": "0de2fcf57706d8f8dcb07e76b68af842982768caeb664fb14a36543339e35018",
}


def _require(ok):
    if not ok:
        raise ValueError("unverified research material")


def _sources(root, cutoff, deadline):
    from qsys.webapp.queries import sector_close as close

    seen = {}
    records = _runs(root, (DAY,), cutoff.date(), deadline, observed=seen)[DAY]
    _validate_history(seen, DAY, cutoff)
    _require({k: hashlib.sha256(v).hexdigest() for k, v in records.items()} == _SYNCS)
    close._seen(DAY, records, deadline)

    # _runs 覆盖同步目录和旧式路径。另核对目录质检的两次原件及停牌表分区。
    legacy = root / DAY.strftime("%Y/%m/%d")
    if legacy.exists():
        _require(not any(p.name.startswith("catalog-verify-") for p in legacy.iterdir()))
    folder = root
    for part in ("catalog-verify", *DAY.strftime("%Y/%m/%d").split("/")):
        folder /= part
        seen[folder] = close.late._identity(folder, directory=True)
    _require({p.name for p in folder.iterdir()} == _CATALOG.keys())
    for name, digest in _CATALOG.items():
        path = folder / name
        seen[path] = close.late._identity(path)
        _require(hashlib.sha256(epoch._read(path)).hexdigest() == digest)
    table = epoch._WAREHOUSE / "suspend_daily"
    seen[table] = close.late._identity(table, directory=True)
    for part in table.iterdir():
        if part.name.startswith("year="):
            seen[part] = close.late._identity(part, directory=True)
            # 仓库旧分区与归档共享 inode，按 _versions 校验常规文件及前后身份。
            seen[part / "part.parquet"] = _identity(part / "part.parquet")
    _budget(deadline)
    return seen, json.loads(records[max(records)])


def _quality(query):
    results = {}
    for vid, count in ((_ORIGINAL, 589), (_RECHECK, 685)):
        frame = query.metric_checks(run_id=vid).sort("check_id", "metric_id")
        failed = frame.filter(~pl.col("passed"))
        blocking = failed.filter(pl.col("severity") == "blocking")
        a3 = frame.filter(pl.col("check_id") == "A3.limit_list_vs_selfcalc")
        _require(frame.height == count and a3.height == 3)
        if vid == _ORIGINAL:
            _require(failed.height == 3 and blocking.height == 2
                     and set(blocking["metric_id"]) == {"daily_flags.is_limit_up", "daily_flags.is_first_board"}
                     and a3["violations"].to_list() == [1] * 3)
        else:
            _require(not blocking.height and a3["passed"].to_list() == [True] * 3
                     and a3["violations"].to_list() == [0] * 3)
        results[vid] = [[v.isoformat() if isinstance(v, datetime) else v for v in row] for row in frame.rows()]
    return results


def _effective(groups, daily, flags, suspended, requests):
    _require(groups and set(groups) == set(requests) == {"U", "Z"})
    for kind, rows in groups.items():
        _require(rows and requests[kind] == {"rows": len(rows), "sha256": limits._digest(rows), "error": None}
                 and all(limits._valid_values(s, h, n, t) for _, s, _, h, n, t in rows))
    up = {r[1] for r in groups["U"]}
    broken = {r[1] for r in groups["Z"]}
    valid = set(daily["symbol"])
    mine = {s for s, _, hit, st in flags.rows() if hit and not st}
    excluded = suspended_no_bar_keys(suspended, daily)
    _require((EXCLUDED, DAY) in excluded.rows() and up - valid == {EXCLUDED}
             and broken <= valid and up - {EXCLUDED} == mine)
    return [r for r in groups["U"] if r[1] != EXCLUDED] + groups["Z"]


def _reconciled(con, board, groups, finished, cutoff):
    meta, = board["day_meta"]
    _require(meta[2] == PREVIOUS.isoformat() and all(meta[i] is None for i in (5, 7, 9, 11)))
    prepared, compacted, recorded = (_local(meta[i], DAY) for i in (1, 8, 10))
    _require(prepared < compacted < recorded <= cutoff and recorded.replace(microsecond=0) > finished)
    observed = _observations(con, DAY, compacted)
    _require(observed and {r[1] for r in groups["U"]} - observed.keys() == {EXCLUDED}
             and {r[1] for r in groups["Z"]} <= observed.keys())
    direct = pl.DataFrame(groups["U"], schema=limits._COLUMNS, orient="row", infer_schema_length=None)
    expected = sorted((str(DAY), m.symbol, m.field, json.dumps(m.observed, default=str),
                       json.dumps(m.direct, default=str)) for m in reconcile(list(observed.values()), direct))
    _require(expected == board["mismatches"] and len({r[1:3] for r in expected}) == len(expected))
    return recorded


def _review(query, board, run, cutoff):
    daily = query.bar_daily(None, DAY, DAY, columns=_DAILY).select(_DAILY).sort("symbol")
    raw = query.tushare_daily(None, DAY, DAY, columns=_DAILY).select(_DAILY).sort("symbol")
    symbols = dict.fromkeys(daily["symbol"].to_list())
    _require(len(symbols) == daily.height and daily.schema == raw.schema and daily.equals(raw))
    states = _states(query, DAY, symbols)
    _require(states and not states.get(EXCLUDED))
    st = query.stock_st(None, DAY, DAY).select("symbol", "dt", "is_st").sort("symbol")
    flags = query.daily_flags(DAY, DAY).select("symbol", "dt", "is_limit_up", "is_st").sort("symbol")
    suspended = query.suspensions(None, DAY, DAY).select("symbol", "dt", "suspend_type", "suspend_timing").sort("symbol")
    names, name_rows = _names(query.security_name_history(), DAY, symbols)
    groups = limits.read_limit_rows(DAY, query)
    evidence = run["steps"][8]["progress"]["limit_list_evidence"]["days"][str(DAY)]
    effective = _effective(groups, daily, flags, suspended, evidence["requests"])
    _require(all(not states[r[1]][0] for r in effective))
    with closing(sqlite3.connect(":memory:")) as con:
        _copy(con, board)
        previous, calendar, snapshot = _prepare(query, DAY, board, con)
        reconciled = _reconciled(con, board, groups, _time(run["finished_at"]), cutoff)
    digest = _digest(dict(board=board, daily=daily.rows(), states=states, st=st.rows(), flags=flags.rows(),
                          suspended=suspended.rows(), limits={k: sorted(g) for k, g in groups.items()},
                          names=name_rows, calendar=calendar.select("market", "dt", "is_open").rows(), **_quality(query)))
    _require(digest == _MATERIAL)
    sample = pl.DataFrame([(s, DAY, v[0]) for s, v in states.items()], schema=["symbol", "dt", "is_st"], orient="row")
    filtered = pl.DataFrame([(DAY, *row[1:]) for row in effective], schema=limits._COLUMNS,
                            orient="row", infer_schema_length=None)
    inputs = BreadthInputs(snapshot, daily, sample, filtered)
    archive = ArchiveDay(inputs, names, {code: name for _, code, name, _, _ in board["concepts"]},
                         reconciled, len(board["mismatches"]), REVIEWED)
    return Candidate(archive, previous, digest)


@contextmanager
def read_reviewed(warehouse, board: Path, root: Path, day: date, deadline: float, *, live_board=None):
    from qsys.webapp.queries import sector_close as close

    now = datetime.now(LOCAL_TZ)
    _require(day == DAY and now >= REVIEWED
             and (warehouse.root, board, root) == (epoch._WAREHOUSE, close._BOARD, epoch._RUNS))
    cutoff = now.replace(tzinfo=None)
    before, run = _sources(root, cutoff, deadline)
    with read_candidates(warehouse, board, root, PREVIOUS, deadline, live_board=live_board) as prior:
        previous, = prior
        _require(previous.version == _PREVIOUS_VERSION)
        rows = live_board.read((day,)) if live_board else _board_rows(board, (day,), deadline)
        query = WarehouseQuery(warehouse)
        with closing(query._con):
            current = _review(query, rows[day], run, cutoff)
        _budget(deadline)
        yield [previous, current]
    _require(before == _sources(root, cutoff, deadline)[0])
