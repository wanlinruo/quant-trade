"""KPL 研究样本。只读收盘后的看板整帧，回执最后发布，不补采、不替换。"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import zlib
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl

from qsys.data.board.store import RAW_FIELDS

ZONE = ZoneInfo("Asia/Shanghai")
FIRST = date(2027, 1, 4)  # 正式采集与缺档核验共用起点，临时样本独立保存。
REVIEW_FIRST = date(2027, 1, 4)  # 首次启用前需核实，不能追溯要求旧主包存在复核帧。
REVIEW_TIME = time(10, 15)
START, LATEST, END = time(15, 5, 20), time(15, 6), time(15, 9)
CHECK = time(15, 15)
RAW = Path("/data/qsys/var-prod/limit-up-board/raw")
CALENDAR = Path("/data/qsys/warehouse/trading_calendar")
DEST = Path("/data/qsys/research/kpl-evidence")
COLUMNS = ["published_at", *RAW_FIELDS]
TIMES = [time(9, 25, 15)] + [
    time(m // 60, m % 60)
    for m in (*range(569, 602), 630, 660, 690, 781, 810, 840, *range(869, 902))
]
MIN_ROWS, MAX_ROWS = 5000, 10000
MIN_FREE, MAX_PACKAGE = 12 * 1024**3, 128 * 1024**2
MAX_LINE = 8 * 1024**2


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def _now() -> datetime:
    return datetime.now(ZONE)


def _window(day: date, until: time = END) -> datetime:
    now = _now()
    _require(now.date() == day and START <= now.time() < until, "采集超窗")
    return now


def _safe(path: Path, *, file: bool = False, private: bool = False,
          calendar_year: int | None = None) -> os.stat_result:
    _require(path.is_absolute() and path.resolve(strict=True) == path, f"路径异常 {path}")
    info = path.lstat()
    if file:
        # 受管仓库快照会硬链接日历分区。原库和归档仍须独占 inode。
        calendar = (calendar_year is not None and not private
                    and path == CALENDAR / f"year={calendar_year}" / "part.parquet")
        _require(stat.S_ISREG(info.st_mode) and info.st_size > 0
                 and (info.st_nlink == 1 or (calendar and info.st_nlink > 1)), f"文件异常 {path}")
    else:
        _require(stat.S_ISDIR(info.st_mode), f"目录异常 {path}")
    _require(not info.st_mode & 0o002, f"可公开写入 {path}")
    if private:
        _require(info.st_uid == os.getuid() and
                 stat.S_IMODE(info.st_mode) == (0o600 if file else 0o700), f"归档权限异常 {path}")
    return info


def _version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sha(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _calendar(start: date, end: date) -> tuple[list[date], dict[int, str]]:
    """只取受管 SSE 日历。休市也须有显式且唯一的记录。"""
    states = {}
    hashes = {}
    for year in range(start.year, end.year + 1):
        partition = CALENDAR / f"year={year}"
        _safe(partition)
        path = partition / "part.parquet"
        before = _safe(path, file=True, calendar_year=year)
        # 防止检查后被替换为链接、阻塞式管道或另一份同内容文件。
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            opened = os.fstat(f.fileno())
            _require(stat.S_ISREG(opened.st_mode) and _version(opened) == _version(before),
                     "打开时日历变更")
            data = f.read(before.st_size + 1)
            _require(len(data) == before.st_size and _version(os.fstat(f.fileno())) == _version(before),
                     "读取期间日历变更")
        hashes[year] = hashlib.sha256(data).hexdigest()
        frame = pl.read_parquet(data, columns=["market", "dt", "is_open"])
        _require(frame.schema == {"market": pl.String, "dt": pl.Date, "is_open": pl.Boolean},
                 "日历类型错误")
        for market, day, opened in frame.iter_rows():
            if market == "SSE" and day is not None and start <= day <= end:
                _require(day.year == year and day not in states and type(opened) is bool,
                         f"日历冲突 {day}")
                states[day] = opened
        after = _safe(path, file=True, calendar_year=year)
        _require(_version(before) == _version(after), "读取期间日历变更")
    days = []
    for n in range((end - start).days + 1):
        day = start + timedelta(days=n)
        _require(day in states, f"日历缺失 {day}")
        if states[day]:
            days.append(day)
    return days, hashes


@contextmanager
def _reader(db: Path):
    # 每次只在一个截面的索引读取期间持有快照，不跨压缩、写文件或验包持锁。
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        _require(con.execute("PRAGMA journal_mode").fetchone() == ("delete",), "日志模式异常")
        con.execute("BEGIN")
        yield con


def _symbols(names: list[str]) -> str:
    _require(all(isinstance(s, str) and s for s in names) and names == sorted(set(names)),
             "证券代码为空、重复或乱序")
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()


def _source(db: Path, day: date) -> dict:
    info = _safe(db, file=True)
    _require(info.st_uid == _safe(RAW).st_uid and stat.S_IMODE(info.st_mode) in (0o600, 0o640),
             "原库权限异常")
    for suffix in ("-wal", "-journal", "-shm"):
        _require(not os.path.lexists(str(db) + suffix), "原库存在旁路文件")
    with _reader(db) as con:
        kind = con.execute("SELECT type FROM sqlite_master WHERE name='raw'").fetchone()
        schema = con.execute("PRAGMA table_info(raw)").fetchall()
        _require(kind == ("table",) and [c[1] for c in schema] == COLUMNS and
                 [c[5] for c in schema] == [1, 2] + [0] * 13, "原库结构异常")
        last = con.execute("SELECT max(published_at) FROM raw").fetchone()[0]
        _require(bool(last), "原库为空")
        published = datetime.fromisoformat(last)
        _require(published.date() == day and published.isoformat() == last
                 and published <= datetime.combine(day, START), "原库日期异常")
        names = [r[0] for r in con.execute(
            "SELECT symbol FROM raw WHERE published_at=? ORDER BY symbol LIMIT ?",
            (last, MAX_ROWS + 1))]
    _require(0 < len(names) <= MAX_ROWS, "末帧规模异常")
    return dict(dev=info.st_dev, inode=info.st_ino, mtime=info.st_mtime_ns,
                ctime=info.st_ctime_ns, size=info.st_size, last=last, last_rows=len(names),
                symbols_sha256=_symbols(names))


def _frame(db: Path, cutoff: datetime) -> list:
    with _reader(db) as con:
        stamp = con.execute(
            "SELECT max(published_at) FROM raw WHERE published_at BETWEEN ? AND ?",
            (datetime.combine(cutoff.date(), time()).isoformat(),
             cutoff.isoformat(timespec="microseconds")),
        ).fetchone()[0]
        if stamp is None:
            return []
        return con.execute("SELECT * FROM raw WHERE published_at=? ORDER BY symbol LIMIT ?",
                           (stamp, MAX_ROWS + 1)).fetchall()


def _inspect(cut: datetime, rows: list, source: dict, line: bytes) -> dict:
    _require(len(rows) <= MAX_ROWS and len(line) <= MAX_LINE, "截面过大")
    flags, invalid = [], []
    stamp = age = None
    if not rows:
        flags.append("missing")
    else:
        stamp = rows[0][0]
        published = datetime.fromisoformat(stamp)
        _require(published.isoformat() == stamp and published.date() == cut.date()
                 and published <= cut and stamp <= source["last"], "发布时间异常")
        age = (cut - published).total_seconds()
        if age > 30:
            flags.append("stale")
        if (_symbols([r[1] for r in rows]) != source["symbols_sha256"]
                or len(rows) != source["last_rows"] or len(rows) < MIN_ROWS):
            flags.append("coverage_review")
        for row in rows:
            _require(len(row) == len(COLUMNS) and row[0] == stamp and
                     all(type(x) in (int, float) and math.isfinite(x) for x in row[3:]),
                     "行情列、数值或整帧时间异常")
            try:
                at = datetime.fromisoformat(row[2])
                if at.isoformat() != row[2] or at.date() != cut.date() or at > published:
                    invalid.append(row[1])
            except (TypeError, ValueError):
                invalid.append(row[1])
        if invalid:
            flags.append("source_time")
    return dict(cutoff=cut.time().isoformat(), published=stamp, count=len(rows),
                flags=flags, age_seconds=age, invalid_source=invalid,
                sha256=hashlib.sha256(line).hexdigest())


def _layout(day: date, review: bool) -> tuple[Path, list[time]]:
    # 路径和截止序列由消费者指定，不接受回执自报角色或删减时点。
    if review:
        return DEST / f"review-{day:%Y%m%d}", [REVIEW_TIME]
    return DEST / f"{day:%Y%m%d}", TIMES


def _readback(day: date, path: Path, frames: list, source: dict, clocks: list[time]) -> None:
    with gzip.open(path, "rb") as package:
        for clock, expected in zip(clocks, frames, strict=True):
            line = package.readline(MAX_LINE + 1)
            _require(line.endswith(b"\n") and len(line) <= MAX_LINE, "截面行不完整")
            actual, rows = json.loads(line)
            item = _inspect(datetime.combine(day, clock), rows, source, line)
            _require(actual == clock.isoformat() and item == expected, f"截面回读失败 {clock}")
        _require(not package.read(1), "压缩包存在多余数据")


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _space() -> None:
    _require(shutil.disk_usage(DEST).free >= MIN_FREE + MAX_PACKAGE, "归档盘余量不足")


def _check_linked_receipt(staged: Path, final: Path, original: os.stat_result, content: bytes) -> None:
    # 只在提交内部允许两个名字。link 会更新 ctime，其余身份和内容必须保持不变。
    current = final.lstat()
    _require(current.st_nlink == 2 and _version(staged.lstat()) == _version(current)
             and _version(current)[:-1] == _version(original)[:-1]
             and current.st_mode == original.st_mode and current.st_uid == original.st_uid
             and current.st_gid == original.st_gid, "提交时回执身份变更")
    with os.fdopen(os.open(final, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        _require(_version(os.fstat(f.fileno())) == _version(current)
                 and f.read(len(content) + 1) == content
                 and _version(os.fstat(f.fileno())) == _version(current), "提交时回执变更")


def _capture(day: date, invocation: str) -> int:
    _window(day, LATEST)
    days, hashes = _calendar(day, day)
    if not days:
        print(day, "休市")
        return 0
    db = RAW / f"{day:%Y%m%d}.sqlite3"
    source = _source(db, day)
    script = _sha(Path(__file__))
    status, sealed = _capture_pack(day, invocation, source, hashes, script)
    if status == 0 and day >= REVIEW_FIRST:
        # 主包已经独立封存。补包失败保留主包，任务非零，不能重新开采。
        _require(sealed <= _window(day), "复核采集前时钟回拨")
        _require(source == _source(db, day), "复核采集前原库变更")
        status, _ = _capture_pack(day, invocation, source, hashes, script, primary_at=sealed)
    return status


def _capture_pack(day: date, invocation: str, source: dict, hashes: dict[int, str],
                  script: str, *, primary_at: datetime | None = None) -> tuple[int, datetime]:
    review = primary_at is not None
    session = day.strftime("%Y%m%d")
    db = RAW / f"{session}.sqlite3"
    out, clocks = _layout(day, review)
    _safe(DEST, private=True)
    _space()
    _window(day, END if review else LATEST)
    out.mkdir(mode=0o700)  # 目录本身是排他锁。中断留下现场，不能自动重放。
    _safe(out, private=True)
    partial = out / "frames.part"
    frames = []
    with partial.open("xb") as f:
        with gzip.GzipFile(filename="", fileobj=f, mode="wb", compresslevel=1, mtime=0) as package:
            for clock in clocks:
                _window(day)
                cut = datetime.combine(day, clock)
                rows = _frame(db, cut)
                line = json.dumps([clock.isoformat(), rows], allow_nan=False,
                                  separators=(",", ":")).encode() + b"\n"
                frames.append(_inspect(cut, rows, source, line))
                _require(f.tell() + len(line) + 65536 < MAX_PACKAGE, "超过单日容量预算")
                package.write(line)
        f.flush()
        os.fsync(f.fileno())
    _window(day)
    # 异常原件仅供排查，不能被按常规包名取样的研究任务误读。
    flagged = sum(bool(frame["flags"]) for frame in frames)
    path = out / ("incomplete.jsonl.gz" if flagged else "frames.jsonl.gz")
    if flagged:
        # 旧日不再全量解压。独立留存异常清单，防止改包名和回执使其混入正常样本。
        with (out / "quarantine.json").open("x") as f:
            json.dump({item["cutoff"]: item["flags"] for item in frames if item["flags"]}, f)
            f.flush()
            os.fsync(f.fileno())
        _sync_dir(out)
    _safe(partial, file=True, private=True)
    os.link(partial, path)
    partial.unlink()
    info = _safe(path, file=True, private=True)
    digest = _sha(path)
    _readback(day, path, frames, source, clocks)
    captured = _window(day)
    _require(primary_at is None or primary_at <= captured, "10:15 复核早于主包封存")
    receipt = dict(session=session, source=str(db), identity=source, invocation=invocation,
                   zone=ZONE.key, columns=COLUMNS, frames=frames, calendar_sha256=hashes[day.year],
                   script_sha256=script, payload=path.name,
                   payload_sha256=digest, size=info.st_size,
                   status="incomplete" if flagged else "pending_review", flagged=flagged,
                   official=False, received_at=None, available_at=None, captured_at=captured.isoformat())
    staged = out / "receipt.part"
    with staged.open("x") as f:
        json.dump(receipt, f, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    staged_info = _safe(staged, file=True, private=True)
    content = staged.read_bytes()
    _require(json.loads(content) == receipt, "回执回读失败")
    _sync_dir(out)
    _sync_dir(DEST)
    _require(source == _source(db, day), "采集期间原库变更")
    _require(([day], hashes) == _calendar(day, day), "采集期间日历变更")
    _require(script == _sha(Path(__file__)), "采集期间脚本变更")
    _require(_version(info) == _version(_safe(path, file=True, private=True))
             and _version(staged_info) == _version(_safe(staged, file=True, private=True)), "归档包变更")
    publishing = _window(day)
    _require(captured <= publishing, "发布前时钟回拨")
    final = out / "receipt.json"
    os.link(staged, final, follow_symlinks=False)
    _sync_dir(out)
    # 两个名字并存时读端一律拒绝，目录同步及末次时窗校验通过才提交可见性。
    _check_linked_receipt(staged, final, staged_info, content)
    _require(_version(info) == _version(_safe(path, file=True, private=True)), "提交时行情包变更")
    sealed = _window(day)
    _require(publishing <= sealed, "发布期间时钟回拨")
    staged.unlink()
    _safe(final, file=True, private=True)
    try:
        _sync_dir(out)
    except OSError as exc:
        raise OSError(f"{out.name} 回执可见但持久化未确认，禁止重采") from exc
    print(out.name, receipt["status"], flagged, info.st_size, digest, flush=True)
    return (2 if flagged else 0), sealed


def _directory_version(out: Path) -> tuple[int, ...]:
    info = _safe(out, private=True)
    _require({p.name for p in out.iterdir()} == {"frames.jsonl.gz", "receipt.json"}, "隔离、缺档或非完整归档")
    return _version(info)


def _verify(day: date, due: date, latest: date, *, review: bool = False) -> dict:
    """默认仅核验主包，18:30 尾盘研究不消费 10:15 补包。"""
    session = day.strftime("%Y%m%d")
    out, clocks = _layout(day, review)
    directory = _directory_version(out)
    path = out / "frames.jsonl.gz"
    meta = out / "receipt.json"
    info = _safe(path, file=True, private=True)
    m = _safe(meta, file=True, private=True)
    _require(m.st_size <= MAX_LINE and info.st_size <= MAX_PACKAGE, "归档过大")
    r = json.loads(meta.read_bytes())
    captured = datetime.fromisoformat(r["captured_at"])
    _require(r["session"] == session and r["source"] == str(RAW / f"{session}.sqlite3")
             and r["payload"] == path.name
             and r["columns"] == COLUMNS and r["zone"] == ZONE.key
             and captured.date() == day and captured.utcoffset() == captured.astimezone(ZONE).utcoffset()
             and START <= captured.time() < END and r["size"] == info.st_size
             and r["status"] == "pending_review" and r["flagged"] == 0 and r["official"] is False
             and r["received_at"] is None and r["available_at"] is None
             and re.fullmatch("[0-9a-f]{32}", r["invocation"])
             and all(re.fullmatch("[0-9a-f]{64}", r[key])
                     for key in ("calendar_sha256", "script_sha256", "payload_sha256")), "回执异常")
    source = r["identity"]
    last = datetime.fromisoformat(source["last"])
    _require(all(type(source[key]) is int and source[key] > 0
                 for key in ("inode", "mtime", "ctime", "size", "last_rows"))
             and type(source["dev"]) is int and source["dev"] >= 0
             and last.isoformat() == source["last"] and last.date() == day
             and last <= datetime.combine(day, START)
             and re.fullmatch("[0-9a-f]{64}", source["symbols_sha256"]), "原库身份异常")
    for clock, frame in zip(clocks, r["frames"], strict=True):
        published = datetime.fromisoformat(frame["published"])
        age = (datetime.combine(day, clock) - published).total_seconds()
        _require(frame["cutoff"] == clock.isoformat() and frame["flags"] == []
                 and published.isoformat() == frame["published"] and published <= last
                 and frame["invalid_source"] == [] and 0 <= age == frame["age_seconds"] <= 30
                 and MIN_ROWS <= frame["count"] == source["last_rows"] <= MAX_ROWS
                 and re.fullmatch("[0-9a-f]{64}", frame["sha256"]), "帧回执异常")
    if day == latest or (due - day).days < 7:
        _require(r["payload_sha256"] == _sha(path), "归档包摘要不符")
    if day == latest:
        _readback(day, path, r["frames"], source, clocks)
    _require(_version(info) == _version(_safe(path, file=True, private=True))
             and _version(m) == _version(_safe(meta, file=True, private=True))
             and directory == _directory_version(out), "核验期间归档变更")
    return r


def _verify_day(day: date, due: date, latest: date) -> None:
    if day < REVIEW_FIRST:
        _verify(day, due, latest)
        return
    # 主包与补包按同一轮读取核对，防止两次校验之间主包被替换。
    base, _ = _layout(day, review=False)
    directory = _directory_version(base)
    paths = (base / "receipt.json", base / "frames.jsonl.gz")
    before = [_version(_safe(p, file=True, private=True)) for p in paths]
    primary = _verify(day, due, latest)
    extra = _verify(day, due, latest, review=True)
    _require(directory == _directory_version(base)
             and before == [_version(_safe(p, file=True, private=True)) for p in paths], "复核期间主包变更")
    for key in ("invocation", "identity", "calendar_sha256", "script_sha256"):
        _require(primary[key] == extra[key], f"10:15 复核与主包不一致 {key}")
    _require(datetime.fromisoformat(primary["captured_at"]) <= datetime.fromisoformat(extra["captured_at"]),
             "10:15 复核早于主包封存")


def _check(now: datetime) -> int:
    # Persistent 补触发时，只验已经到期的交易日，不提前要求今天的文件。
    due = now.date() if now.time() >= CHECK else now.date() - timedelta(days=1)
    if due < FIRST:
        return 0
    _safe(DEST, private=True)
    days, hashes = _calendar(FIRST, due)
    failed = []
    for day in days:
        try:
            _verify_day(day, due, days[-1])
        except (OSError, EOFError, ValueError, TypeError, KeyError, IndexError, OverflowError,
                zlib.error) as exc:
            print(day, "留存核验失败", type(exc).__name__, str(exc)[:160], file=sys.stderr, flush=True)
            failed.append(day)
    _require((days, hashes) == _calendar(FIRST, due), "核验期间日历变更")
    print("核验至", due, "应采", len(days), "异常", len(failed), flush=True)
    return 2 if failed else 0


def main() -> int:
    import pwd

    os.umask(0o077)
    _require(sys.argv[1:] in (["capture"], ["check"]), "仅支持 capture 或 check")
    capture = sys.argv[1] == "capture"
    invocation = os.environ.get("INVOCATION_ID", "")
    _require(os.getuid() == pwd.getpwnam("qsys-kpl-evidence").pw_uid
             and bool(re.fullmatch("[0-9a-f]{32}", invocation)), "执行身份异常")
    for root in (DEST, CALENDAR, RAW) if capture else (DEST, CALENDAR):
        for parent in root.parents:
            _safe(parent)
        _safe(root, private=root == DEST)
        _require(os.access(root, os.W_OK) == (capture and root == DEST), f"挂载权限异常 {root}")
    if capture:
        _require(RAW.stat().st_uid == pwd.getpwnam("qsys-limit-up-board").pw_uid
                 and stat.S_IMODE(RAW.stat().st_mode) == 0o750, "原库目录权限异常")
    now = _now()
    if now.date() < FIRST:
        print(now.date(), "尚未接续")
        return 0
    return _capture(now.date(), invocation) if capture else _check(now)


if __name__ == "__main__":
    sys.exit(main())
