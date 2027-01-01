"""#881 只读复核两个已审定历史切片。不能从缺少新版凭据推断历史资格。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from time import monotonic

import polars as pl

from qsys.data.board.close_readback import _states
from qsys.data.board.concept_breadth import BreadthInputs
from qsys.data.board.concepts import ConceptSnapshot
from qsys.data.board.reconcile_evidence import _readable_database
from qsys.data.pipeline.limit_list_evidence import _COLUMNS
from qsys.data.pipeline.sync_attempts import _bound, _invalid_number, _time, _unique, valid_limit_dates
from qsys.data.pipeline.sync_evidence import _DAILY, _verification_summary
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.ops.services import FAILED, REPAIRED, SKIPPED, SUCCEEDED, WARNING
from qsys.webapp.contracts.base import LOCAL_TZ

# #881 原审时间和旧摘要见 12-19 记录。12-21 独立复原两份旧摘要后，
# 以六列有效名称行、完整冲突历史、公告裁决和最终显示名重新审定。请求不得补签。
REVIEWED_AT = datetime(2026, 12, 19, 19, 44, 15)
APPROVED = {
    date(2026, 12, 17): "8bcd00f95c5b86e58d5ae2da6b5d35a364285f99121ba6728130c964d25e0238",
    date(2026, 12, 18): "19693044688a2eeb497db3f6d67c7e7072501a6246e9d6dac397678ee5d3ac0a",
}


@dataclass(frozen=True)
class RenameEvidence:
    symbol: str
    source: str
    effective: date
    prior_name: str
    history: tuple[tuple[str, str, date, date | None, date, str], ...]


# 公告 2026-098 明确 12-21 启用。9-24 是公告日，源端另有同日开始的重复区间。
_RENAME = RenameEvidence(
    "002203.SZ", "https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllBulletinDetail.php?id=12771370&stockid=002203",
    date(2026, 12, 21), "海亮股份", (
        ("002203.SZ", "海亮股份", date(2008, 1, 16), date(2026, 12, 20), date(2008, 1, 16), "其他"),
        ("002203.SZ", "海亮材料", date(2026, 9, 24), None, date(2026, 9, 24), "其他"),
        ("002203.SZ", "海亮材料", date(2026, 12, 21), None, date(2026, 9, 24), "其他"),
    ),
)
_RENAMED_DAYS = {date(2026, 12, 17): _RENAME, date(2026, 12, 18): _RENAME}
_RECHECKED_AT = datetime(2026, 12, 21, 21, 38, 53)
_TABLES = {
    "day_meta": ("day,prepared_at,prev_day,concept_fetched_at,concept_sha,concept_error,"
                 "st_published,heights_error,compacted_at,compact_error,reconciled_at,reconcile_error", "day"),
    "concept_evidence": ("day,version,index_rows,binding_sha", "day"),
    "concepts": ("day,code,name,index_count,member_rows", "code"),
    "concept_members": ("day,code,symbol", "code,symbol"),
    "board": ("day,symbol,entered_at,reason,first_seal,open_times,state,concept,ever_sealed,touched", "symbol"),
    "prev_heights": ("day,symbol,height", "symbol"),
    "mismatches": ("day,symbol,field,observed,direct", "symbol,field"),
}
_DATASETS = (
    "bar_daily", "tushare_daily", "stock_st_daily", "daily_flags", "delisting_pool",
    "security_status_daily", "market_flags_daily", "limit_list_daily",
    "trading_calendar", "metric_checks", "security_name_history",
)


@dataclass(frozen=True)
class ArchiveDay:
    inputs: BreadthInputs
    names: dict[str, str]
    concepts: dict[str, str]
    reconciled_at: datetime
    differences: int
    reviewed_at: datetime = REVIEWED_AT


def _digest(values: dict) -> str:
    def iso(value):
        if type(value) is not date:
            raise TypeError("unexpected archive value")
        return value.isoformat()

    raw = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False, default=iso)
    return hashlib.sha256(raw.encode()).hexdigest()


def _identity(path: Path, *, directory: bool = False):
    info = path.lstat()
    if not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode):
        raise ValueError("invalid archive path")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _versions(warehouse: Warehouse, board: Path, live_board=None):
    # 覆盖 WarehouseQuery 的实际 glob，包括其他年份中新出现的文件。
    files = {board: live_board.identity() if live_board else _identity(board)}
    for name in _DATASETS:
        folder = warehouse.root / name
        files[folder] = _identity(folder, directory=True)
        if name == "security_name_history":
            paths = [folder / "part.parquet"]
        else:
            paths = []
            for year in folder.iterdir():
                if year.name.startswith("year="):
                    files[year] = _identity(year, directory=True)
                    paths.append(year / "part.parquet")
        for path in paths:
            files[path] = _identity(path)
    return files


def _budget(deadline: float):
    if monotonic() >= deadline:
        raise TimeoutError("archive read deadline")


def _completed_run(path: Path, started: date, raw: bytes) -> dict:
    # 晚到分钟补采共用同步目录，必须验证服务、文件和内部身份一致后才能区分。
    run = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_number)
    service, pid = run["service"], run["pid"]
    stamp = _time(run["started_at"])
    if (service not in {"tushare-sync", "daily-archive"} or type(pid) is not int or pid <= 0
            or stamp.date() != started or run["run_id"] != f"{service}-{stamp:%H%M%S}-{pid}"
            or path.stem != run["run_id"] or run["status"] not in {SUCCEEDED, SKIPPED, WARNING, FAILED, REPAIRED}
            or not run["finished_at"] or _time(run["finished_at"]) < stamp
            or not isinstance(run["steps"], list)):
        raise ValueError("unresolved service run")
    if run["session"] is not None:
        session = date.fromisoformat(run["session"])
        if session.isoformat() != run["session"] or session > started:
            raise ValueError("invalid session")
        if service == "tushare-sync":
            selection = run["steps"][0]
            if selection["name"] != "确定交易日" or selection["detail"] != run["session"]:
                raise ValueError("conflicting session")
            # 旧版可没有凭据，已声明的身份不得自相矛盾。
            for step in run["steps"]:
                progress = step["progress"]
                for key in ("limit_list_evidence", "sync_consistency"):
                    if key not in progress:
                        continue
                    evidence = progress[key]
                    if (key == "limit_list_evidence" and type(evidence["version"]) is int
                            and evidence in ({"version": 1, "error": "invalid_context"},
                                             {"version": 1, "error": "observation_failed"})):
                        continue
                    if not _bound(evidence, run):
                        raise ValueError("conflicting evidence")
                    if key == "limit_list_evidence" and not valid_limit_dates(evidence, run["session"]):
                        raise ValueError("conflicting evidence dates")
    return run


def _before_sync(run: dict) -> bool:
    # 仅识别 ServiceRun.open 后、run.session 赋值前的终态。出现同步步骤即拒绝。
    steps = run["steps"]
    if not isinstance(run["host"], str) or not run["host"] or not isinstance(run["error"], str):
        return False
    failed = run["status"] == FAILED and bool(run["error"])
    if not steps:
        return failed
    if len(steps) != 1:
        return False
    step = steps[0]
    if (step["name"] != "确定交易日" or step["interface"] != "Tushare trade_cal"
            or step["table"] is not None or step["rows"] is not None or step["progress"] != {}
            or step["affects_run"] is not True
            or not (_time(run["started_at"]) <= _time(step["started_at"])
                    <= _time(step["finished_at"]) <= _time(run["finished_at"]))):
        return False
    if failed:
        return step["status"] == FAILED and step["error"] == run["error"] and step["detail"] == ""
    return (run["status"] == SKIPPED and step["status"] == SUCCEEDED
            and not run["error"] and not step["error"] and step["detail"] == run["note"] == "最近 30 天没有交易日")


def _runs(root: Path, days: tuple[date, ...], cutoff: date, deadline: float, *,
          observed: dict | None = None):
    # ServiceRun 按启动日落盘，跨日补跑也必须使旧版本失效。
    # 同一次枚举覆盖所有目标交易日，不跳过损坏记录或自动去重。
    records: dict[date, dict[str, bytes]] = {d: {} for d in days}
    versions = {}
    for base in (root, root / "tushare-sync"):
        versions[base, True] = _identity(base, directory=True)
        for offset in range((cutoff - days[0]).days + 1):
            _budget(deadline)
            started = days[0] + timedelta(days=offset)
            folder = base / started.strftime("%Y/%m/%d")
            for parent in (folder.parent.parent, folder.parent, folder):
                try:
                    if (parent, True) not in versions:
                        versions[parent, True] = _identity(parent, directory=True)
                except FileNotFoundError:
                    break
            else:
                for path in folder.iterdir():
                    _budget(deadline)
                    if base == root and not path.name.startswith(("tushare-sync-", "daily-archive-")):
                        continue
                    versions[path, False] = _identity(path)
                    if path.suffix != ".json" or versions[path, False][2] > 8 * 1024 * 1024:
                        raise ValueError("unexpected run file")
                    raw = path.read_bytes()
                    run = _completed_run(path, started, raw)
                    if observed is not None:
                        observed[path] = raw
                    if run["service"] == "daily-archive":
                        continue
                    key = path.relative_to(root).as_posix()
                    if started in records:
                        records[started][key] = raw
                    if offset:
                        if run["session"] is None and _before_sync(run):
                            continue
                        session = date.fromisoformat(run["session"])
                        if session in records and session < started:
                            records[session][key] = raw
    # 同时捕获枚举过程中追加、原地覆盖和替换的记录（包括原先缺少的日期目录）。
    for (path, directory), identity in versions.items():
        _budget(deadline)
        if _identity(path, directory=directory) != identity:
            raise ValueError("sync inventory changed")
    if observed is not None:
        observed.update(versions)
    return records


def _board_rows(path: Path, days: tuple[date, ...], deadline: float):
    if not _readable_database(path):
        raise ValueError("invalid board database")
    # 写者最多等 10 秒。只在复制材料期间持读事务，SQL 执行中也检查 2 秒预算。
    stop = min(deadline, monotonic() + 2)
    _budget(stop)
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0)) as con:
        con.set_progress_handler(lambda: int(monotonic() >= stop), 1000)
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        if con.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise ValueError("unexpected journal mode")
        result: dict[date, dict] = {}
        for day in days:
            result[day] = {}
            for table, (columns, order) in _TABLES.items():
                _budget(stop)
                rows = con.execute(f"SELECT {columns} FROM {table} WHERE day=? ORDER BY {order}",
                                   (day.isoformat(),)).fetchall()
                result[day][table] = rows
        _budget(stop)
        return result


class HistoryReadError(RuntimeError):
    """盘中历史切片无法完整读取。"""


class HistoryRead:
    """盘中只允许当日采集改变库文件，所有实际消费的历史切片必须保持一致。"""

    def __init__(self, board: Path, today: date, deadline: float):
        self.board = board
        self.today = today
        self.deadline = deadline
        self.rows = {}
        self.original = self.identity()

    def identity(self):
        return _identity(self.board.parent, directory=True)[:2], _identity(self.board)[:2]

    def _copy(self, days):
        _budget(self.deadline)
        if self.identity() != self.original or any(day >= self.today for day in days):
            raise ValueError("unexpected board or day")
        rows = _board_rows(self.board, days, self.deadline)
        if self.identity() != self.original:
            raise ValueError("board replaced")
        return rows

    def _checked_copy(self, days):
        try:
            rows = self._copy(days)
        except Exception as exc:
            # 相邻日业务缺证可省略对照，读取失败必须拒绝整个请求。
            raise HistoryReadError("board read failed") from exc
        return rows

    def read(self, days):
        rows = self._checked_copy(days)
        self.rows.update(rows)
        return rows

    def verify(self):
        if self.rows and self._checked_copy(tuple(self.rows)) != self.rows:
            raise HistoryReadError("history changed during collection")
        self.rows.clear()


def _names(history: pl.DataFrame, day: date, symbols: dict):
    # 同日可有多条不同起始日的同名记录。全量绑定，禁止用覆盖顺序消除歧义。
    names = {}
    rows = []
    for symbol, name, start, end in history.select("symbol", "name", "start_date", "end_date").iter_rows():
        if symbol in symbols and start <= day and (end is None or day <= end):
            if not name or not name.strip() or names.setdefault(symbol, name) != name:
                raise ValueError("ambiguous historical name")
            rows.append((symbol, name, start, end))
    if names.keys() != symbols.keys() or len(set(rows)) != len(rows):
        raise ValueError("invalid name coverage")
    return names, sorted(rows, key=lambda r: (*r[:3], r[3] or date.max))


def _candidate_names(history: pl.DataFrame, day: date, symbols: dict):
    """动态研究日展示名称读取：不篡改或猜测重叠更名，冲突个股展示名留空，全量区间仍纳入摘要。"""
    names: dict[str, str] = {}
    seen: set[str] = set()
    conflicted: set[str] = set()
    rows = []
    for symbol, name, start, end in history.select("symbol", "name", "start_date", "end_date").iter_rows():
        if symbol in symbols and start <= day and (end is None or day <= end):
            if not name or not name.strip():
                raise ValueError("ambiguous historical name")
            seen.add(symbol)
            if symbol in conflicted:
                pass
            elif symbol not in names:
                names[symbol] = name
            elif names[symbol] != name:
                conflicted.add(symbol)
                del names[symbol]
            rows.append((symbol, name, start, end))
    if seen != symbols.keys() or len(set(rows)) != len(rows):
        raise ValueError("invalid name coverage")
    return names, sorted(rows, key=lambda r: (*r[:3], r[3] or date.max))


def _archive_names(history: pl.DataFrame, day: date, symbols: dict):
    """仅供完整归档校验使用。动态研究日调用 _candidate_names。"""
    decision = _RENAMED_DAYS.get(day)
    if decision is None:
        names, rows = _names(history, day, symbols)
        return names, {"names": rows}, REVIEWED_AT
    if day not in APPROVED or day >= decision.effective or decision.symbol not in symbols:
        raise ValueError("unexpected rename scope")
    columns = ("symbol", "name", "start_date", "end_date", "ann_date", "change_reason")
    records = history.select(*columns).sort("start_date")
    target = pl.col("symbol") == decision.symbol
    if tuple(records.filter(target).rows()) != decision.history:
        raise ValueError("rename history changed")
    other = {s: None for s in symbols if s != decision.symbol}
    names, _ = _names(records, day, other)
    names[decision.symbol] = decision.prior_name
    active = [r for r in records.iter_rows()
              if r[0] in symbols and r[2] <= day and (r[3] is None or day <= r[3])]
    active.sort(key=lambda r: (*r[:3], r[3] or date.max))
    return names, dict(names=active, decision=asdict(decision), display=names), _RECHECKED_AT


def _read_day(query: WarehouseQuery, day: date, board: dict, runs: dict[str, bytes],
              deadline: float) -> ArchiveDay:
    meta, = board["day_meta"]
    _, _, _, stamp, sha, error, _, heights_error, _, compact_error, recorded, reconcile_error = meta
    if board["concept_evidence"] or any((error, heights_error, compact_error, reconcile_error)):
        raise ValueError("unexpected board evidence")
    latest = max((json.loads(raw) for raw in runs.values()), key=lambda r: r["started_at"])
    if (latest["session"] != day.isoformat() or latest["status"] != "succeeded"
            or not latest["finished_at"] < recorded):
        raise ValueError("stale board")
    vid = latest["steps"][-1]["progress"]["verification_run_id"]
    _budget(deadline)
    daily = query.bar_daily(None, day, day, columns=_DAILY).select(_DAILY).sort("symbol")
    _budget(deadline)
    raw = query.tushare_daily(None, day, day, columns=_DAILY).select(_DAILY).sort("symbol")
    if not daily.equals(raw) or daily.schema != raw.schema:
        raise ValueError("daily mismatch")
    symbols = dict.fromkeys(daily["symbol"].to_list())
    _budget(deadline)
    states = _states(query, day, symbols)
    _budget(deadline)
    qc = _verification_summary(query.metric_checks(run_id=vid), day, vid, daily.height)
    if not states or not qc or len(states) != daily.height:
        raise ValueError("missing daily evidence")
    _budget(deadline)
    limits = query.limit_list(None, day, day).select(_COLUMNS).sort("symbol")
    calendar = query.trading_calendar(day, day).select("market", "dt", "is_open").rows()
    _budget(deadline)
    names, evidence, reviewed_at = _archive_names(query.security_name_history(), day, symbols)
    if datetime.now(LOCAL_TZ).replace(tzinfo=None) < reviewed_at:
        raise ValueError("archive not yet reviewed")
    material = dict(board, runs={k: hashlib.sha256(v).hexdigest() for k, v in runs.items()},
                    qc=qc, states=states, daily=daily.rows(), limits=limits.rows(),
                    calendar=calendar, **evidence)
    if _digest(material) != APPROVED[day]:
        raise ValueError("archive changed")

    # 只从摘要所覆盖的材料构造输入。保留排除名单中零成分的概念。
    concepts = {code: name for _, code, name, _, _ in board["concepts"]}
    groups = {code: set() for code in concepts}
    for _, code, symbol in board["concept_members"]:
        groups[code].add(symbol)
    snapshot = ConceptSnapshot(
        day, datetime.fromisoformat(stamp), {k: frozenset(v) for k, v in groups.items()},
        {code: count for _, code, _, count, _ in board["concepts"]}, sha,
    )
    flags = pl.DataFrame({"symbol": list(states), "dt": [day] * len(states),
                          "is_st": [v[0] for v in states.values()]})
    return ArchiveDay(BreadthInputs(snapshot, daily, flags, limits), names, concepts,
                      datetime.fromisoformat(recorded), len(board["mismatches"]), reviewed_at)


@contextmanager
def read_archive(warehouse: Warehouse, board: Path, root: Path, day: date,
                 deadline: float, *, live_board: HistoryRead | None = None) -> Iterator[list[ArchiveDay]]:
    if day not in APPROVED:
        raise ValueError("unsupported session")
    days = tuple(d for d in sorted(APPROVED) if d <= day)
    before = _versions(warehouse, board, live_board)
    cutoff = datetime.now(LOCAL_TZ).date()
    records = _runs(root, days, cutoff, deadline)
    _budget(deadline)
    boards = live_board.read(days) if live_board else _board_rows(board, days, deadline)
    _budget(deadline)
    query = WarehouseQuery(warehouse)
    with closing(query._con):
        result = []
        for d in days:
            _budget(deadline)
            result.append(_read_day(query, d, boards[d], records[d], deadline))
    _budget(deadline)
    yield result
    if live_board:
        live_board.verify()
    _budget(deadline)
    if (records != _runs(root, days, cutoff, deadline) or before != _versions(warehouse, board, live_board)
            or datetime.now(LOCAL_TZ).date() != cutoff):
        raise ValueError("inputs changed during read")
