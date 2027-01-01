"""每次请求重新核验可见同步轮次和当前内容。没有写前失效证明时仅供研究。"""

import json
from contextlib import closing, contextmanager
from datetime import date, datetime, time
from pathlib import Path

from qsys.data.pipeline.sync_attempts import _time, _valid_day
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.queries.sector_archive import (
    HistoryRead, _before_sync, _board_rows, _budget, _identity, _runs, _versions,
)
from qsys.webapp.queries.sector_candidate import Candidate, candidate

FIRST_SESSION = date(2026, 12, 21)


def _validate_history(observed: dict, day: date, cutoff: datetime):
    starts = []
    # _runs 已校验外层身份与日期集合。后续交易日也可能补采目标日名单。
    for path, raw in observed.items():
        if not isinstance(path, Path):
            continue
        run = json.loads(raw)
        if run["service"] != "tushare-sync":
            continue
        start = _time(run["started_at"])
        if _time(run["finished_at"]) > cutoff:
            raise ValueError("future attempt")
        if run["session"] == day.isoformat():
            if start.date() < day:
                raise ValueError("cross-day retry")
            if start.date() == day:
                starts.append(start)
        elif run["session"] is None and _before_sync(run):
            continue
        else:
            receipts = [step for step in run["steps"] if "limit_list_evidence" in step["progress"]]
            step, = receipts
            days = step["progress"]["limit_list_evidence"].get("days")
            if (step["table"] != "limit_list_daily" or not days or day.isoformat() in days
                    or not all(_valid_day(item) for item in days.values())
                    or type(step["rows"]) is not int
                    or step["rows"] != sum(req["rows"] for item in days.values()
                                           for req in item["requests"].values())):
                raise ValueError("unresolved later write")
    if not starts or max(starts).time() < time(19):
        raise ValueError("missing evening sync")


def _versions_at(warehouse, board, live_board=None):
    return (_identity(warehouse.root, directory=True), _identity(board.parent, directory=True)[:2],
            _versions(warehouse, board, live_board))


@contextmanager
def read_candidates(warehouse: Warehouse, board: Path, root: Path, day: date, deadline: float,
                    *, live_board: HistoryRead | None = None):
    now = datetime.now(LOCAL_TZ).replace(tzinfo=None)
    if not FIRST_SESSION <= day <= now.date():
        raise ValueError("unsupported session")
    before = _versions_at(warehouse, board, live_board)
    inventories = {}

    def read(session: date) -> Candidate:
        observed = inventories[session] = {}
        records = _runs(root, (session,), now.date(), deadline, observed=observed)[session]
        _validate_history(observed, session, now)
        rows = (live_board.read((session,)) if live_board else _board_rows(board, (session,), deadline))[session]
        _budget(deadline)
        result = candidate(warehouse, query, session, rows, records, now)
        _budget(deadline)
        return result

    query = WarehouseQuery(warehouse)
    with closing(query._con):
        current = read(day)
        result = [current]
        if current.previous >= FIRST_SESSION:
            try:
                result.insert(0, read(current.previous))
            except ValueError:
                # 不以更早一日替代缺证的相邻日。任何并发变化仍由外层整次拒绝。
                pass
    yield result
    if live_board:
        live_board.verify()
    for session, observed in inventories.items():
        again = {}
        _runs(root, (session,), now.date(), deadline, observed=again)
        if observed != again:
            raise ValueError("sync history changed")
    if _versions_at(warehouse, board, live_board) != before or datetime.now(LOCAL_TZ).date() != now.date():
        raise ValueError("inputs changed during read")
    _budget(deadline)
