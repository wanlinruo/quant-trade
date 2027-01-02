"""#971 扩大池十万元 X0 的九点输入演练。仅测采样器，不运行策略或五本。

使用当次新建的测试库和合成整帧。raw 与情景时间均为上海本地无时区值。
墙钟只记录真实执行过程。每点独立快进到情景时刻，随后按实测耗时推进。
每点只认证本次整帧和读取期间的库身份。后续写入不重验旧行，也不回读旧行
生成结果。保留的是采样当时的摘要，不能据此证明整日历史未被改写。
"""
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic_ns

from qsys.data.board import kpl_evidence as evidence
from qsys.data.board.store import RAW_SCHEMA, BoardStore
from qsys.live.messages import MarketQuote
from qsys.research.kpl_auction_shadow.entry_ledger import CLOSING, MORNING
from qsys.strategy.kpl_auction_resonance import AUCTION_DECIDE_TIME, AUCTION_SAMPLE_TIMES

DAY = date(2027, 1, 4)
POINTS = tuple(datetime.combine(DAY, t) for t in (*AUCTION_SAMPLE_TIMES, AUCTION_DECIDE_TIME, *MORNING, *CLOSING))
# 仅作合成分母，不代表扩大池名单。禁止从当天最后一帧反推。
SYMBOLS = tuple(f"{600000 + i:06d}.SH" for i in range(5667))
SECOND = timedelta(seconds=1)


@dataclass(frozen=True)
class Observation:
    point: datetime
    reason: str | None
    published: datetime | None = None
    rows: int = 0
    fingerprint: str | None = None
    started_wall: datetime | None = None
    read_wall: datetime | None = None
    checked_wall: datetime | None = None
    read_ns: int | None = None
    total_ns: int | None = None
    official: bool = field(default=False, init=False)
    group_receipts: tuple = field(default=(), init=False)

    @property
    def read_at(self):
        return _logical(self.point, self.read_ns)

    @property
    def checked_at(self):
        return _logical(self.point, self.total_ns)

    def visible(self, cutoff: datetime) -> bool:
        return (self.reason is None and self.checked_at is not None and cutoff.date() == DAY
                and self.checked_at < cutoff.replace(microsecond=0))


def _logical(point, elapsed):
    # 将测试发起时刻置于检查点的下一秒，含写入耗时，向上取整到微秒。
    if elapsed is not None:
        return point + SECOND + timedelta(microseconds=(elapsed + 999) // 1000)


def _wall():
    return datetime.now(evidence.ZONE)


def _line(point, rows):
    return json.dumps([point.time().isoformat(), rows], allow_nan=False, separators=(",", ":")).encode() + b"\n"


def _fixture(point):
    published = point - SECOND
    at = published - SECOND
    quotes = {name: MarketQuote(symbol=name, at=at, price=10., open=10., high=10., low=10.,
                                prev_close=10., volume=200, amount=2000.) for name in SYMBOLS}
    # 在提交前独立确定包含名称、时间和全部值的摘要，不从待读库生成。
    rows = [(published.isoformat(), name, at.isoformat(), 10., 10., 10., 10., 10.,
             200, 2000., 0., 0., 0, 0, 0) for name in SYMBOLS]
    return published, quotes, hashlib.sha256(_line(point, rows)).hexdigest()


def read_frame(db):
    # 只看当前最新一帧。未来帧直接阻断，不回退到旧帧。校验前关闭事务。
    with evidence._reader(db) as con:
        return con.execute(
            "SELECT * FROM raw WHERE published_at=(SELECT max(published_at) FROM raw) "
            "ORDER BY symbol LIMIT ?", (evidence.MAX_ROWS + 1,),
        ).fetchall()


def _version(db):
    for suffix in ("-journal", "-shm", "-wal"):
        sidecar = db.with_name(db.name + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("测试原库存在旁路文件")
    try:
        return evidence._version(evidence._safe(db, file=True))
    except FileNotFoundError as exc:
        raise ValueError("测试原库缺失") from exc


def _validate(point, rows, expected):
    if not rows:
        raise ValueError("缺帧")
    source = {"last": point.isoformat(), "last_rows": len(SYMBOLS),
              "symbols_sha256": evidence._symbols(list(SYMBOLS))}
    info = evidence._inspect(point, rows, source, _line(point, rows))
    if info["flags"]:
        raise ValueError(",".join(info["flags"]))
    oldest = min(datetime.fromisoformat(row[2]) for row in rows)
    if point - oldest > 30 * SECOND:
        raise ValueError("逐股报价过期")
    if info["sha256"] != expected:
        raise ValueError("整帧与冻结输入不符")
    return info["sha256"], oldest


def _observe(store, point, prior, previous):
    db = store.raw_path(DAY)
    published, quotes, expected = _fixture(point)
    if _version(db) != prior:
        raise ValueError("提交前原库变更")
    started = _wall()
    start = monotonic_ns()
    if started < previous[0] or start < previous[1]:
        raise ValueError("跨点时钟回拨")
    if not store.append_raw(DAY, published, quotes):
        raise ValueError("写入重复或乱序")
    version = _version(db)
    if version[:2] != prior[:2]:
        raise ValueError("测试库被替换")
    rows = read_frame(db)
    read = _wall()
    elapsed = monotonic_ns() - start
    reason = fingerprint = None
    try:
        digest, oldest = _validate(point, rows, expected)
        if _version(db) != version:
            raise ValueError("读取期间原库变更")
        fingerprint = digest
    except (OSError, ValueError, TypeError) as exc:
        reason = str(exc) or type(exc).__name__
    checked = _wall()
    end = monotonic_ns()
    total = end - start
    if not (started <= read <= checked and 0 < elapsed <= total):
        reason = "点内时钟回拨"
    elif _logical(point, total) >= point.replace(second=59):
        reason = "本分钟无后续可见秒"
    elif reason is None and _logical(point, total).replace(microsecond=0) + SECOND - oldest > 30 * SECOND:
        # 演练在最早可见秒也要求逐股不超过 30 秒，不推定生产的可交易性。
        reason = "可见时报价过期"
    item = Observation(point, reason, published if fingerprint else None, len(rows), fingerprint,
                       started, read, checked, elapsed, total)
    return item, version, (checked, end)


def exercise() -> tuple[Observation, ...]:
    """一次运行独占一个空库。首次缺证停止，不重试或从后续帧回填。"""
    report = []
    with TemporaryDirectory(prefix="kpl-sampling-") as root:
        store = BoardStore(Path(root).resolve(strict=True))
        store.raw_dir.mkdir(mode=0o700)
        db = store.raw_path(DAY)
        with closing(sqlite3.connect(db)) as con:
            con.executescript(RAW_SCHEMA)
        version = _version(db)
        previous = _wall(), monotonic_ns()
        for point in POINTS:
            if report and report[-1].reason:
                report.append(Observation(point, "前序阻断"))
                continue
            try:
                item, version, previous = _observe(store, point, version, previous)
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                item = Observation(point, str(exc) or type(exc).__name__)
            report.append(item)
    return tuple(report)
