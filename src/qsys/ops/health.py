"""服务健康时段、心跳策略与本地历史存储。

这是运营可观测性模型，不参与 LIVE 风控落闸。所有落库时间统一 UTC；没有观测
记录的时间不能推断为健康。
"""

from __future__ import annotations

import json
import sqlite3
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")

HEALTHY = "healthy"
DEGRADED = "degraded"
DOWN = "down"
UNKNOWN = "unknown"
PLANNED = "planned"

PREPARE = "prepare"
MORNING = "morning"
LUNCH = "lunch"
AFTERNOON = "afternoon"
OFF_HOURS = "off_hours"
CALENDAR_UNKNOWN = "calendar_unknown"


def _local(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=SHANGHAI)
    return moment.astimezone(SHANGHAI)


def _utc(moment: datetime) -> datetime:
    return _local(moment).astimezone(timezone.utc)


def trading_phase(moment: datetime, trading_days: set[date] | None) -> str:
    """按上海时间与权威交易日集合返回健康策略时段。"""
    local = _local(moment)
    if trading_days is None:
        return CALENDAR_UNKNOWN
    if local.date() not in trading_days:
        return OFF_HOURS
    clock = local.time().replace(tzinfo=None)
    if time(8, 45) <= clock < time(9, 0):
        return PREPARE
    if time(9, 0) <= clock < time(11, 30):
        return MORNING
    if time(11, 30) <= clock < time(13, 0):
        return LUNCH
    if time(13, 0) <= clock < time(15, 40):
        return AFTERNOON
    return OFF_HOURS


@dataclass(frozen=True, slots=True)
class HeartbeatPolicy:
    expected_interval_s: float
    warn_after_s: float
    down_after_s: float


@dataclass(slots=True)
class HeartbeatCadence:
    """只控制心跳写入时机，不控制业务循环或请求消费。"""

    next_due: float = 0.0
    interval_s: float | None = None

    def due(self, monotonic: float, interval_s: float) -> bool:
        interval_s = max(0.1, interval_s)
        # A phase/activity transition to a faster cadence must take effect in
        # this loop, rather than waiting for the old (possibly 30 s) deadline.
        if self.interval_s is None or interval_s < self.interval_s:
            self.next_due = min(self.next_due, monotonic)
        self.interval_s = interval_s
        if monotonic < self.next_due:
            return False
        self.next_due = monotonic + interval_s
        return True


def heartbeat_policy(source: str, phase: str, *, active: bool = False) -> HeartbeatPolicy:
    """返回发送/展示策略；日历未知时始终采用保守高频。"""
    critical = phase in (PREPARE, MORNING, AFTERNOON, CALENDAR_UNKNOWN)
    if source in ("core", "agent"):
        return HeartbeatPolicy(1, 3, 10)
    if source == "market":
        if active or critical:
            return HeartbeatPolicy(1, 3, 10)
        if phase == LUNCH:
            return HeartbeatPolicy(2, 5, 10)
        return HeartbeatPolicy(30, 60, 90)
    if source == "paper":
        high_frequency = active or phase == CALENDAR_UNKNOWN
        return HeartbeatPolicy(2, 5, 10) if high_frequency else HeartbeatPolicy(30, 60, 90)
    return HeartbeatPolicy(30, 60, 90)


@dataclass(frozen=True, slots=True)
class HeartbeatAssessment:
    state: str
    reason_code: str
    age_s: float | None
    phase: str
    policy: HeartbeatPolicy


def assess_heartbeat(
    source: str,
    last_beat: datetime | None,
    now: datetime,
    trading_days: set[date] | None,
    *,
    active: bool = False,
    advertised_interval_s: float | None = None,
    advertised_phase: str | None = None,
) -> HeartbeatAssessment:
    phase = trading_phase(now, trading_days)
    policy = heartbeat_policy(source, phase, active=active)
    cadence_mismatch = False
    # QMT's calendar can lag the authoritative Linux calendar briefly after a
    # long holiday.  While the gateway still advertises its legal off-hours
    # cadence, judge liveness against that cadence instead of declaring it
    # stopped every ten seconds.  The mismatch remains visible as DEGRADED and
    # a genuinely stopped gateway still becomes DOWN within 90 seconds.
    if (
        source == "market"
        and advertised_phase == OFF_HOURS
        and advertised_interval_s == 30
        and policy.expected_interval_s < advertised_interval_s
    ):
        cadence_mismatch = True
        policy = HeartbeatPolicy(
            advertised_interval_s,
            max(policy.warn_after_s, advertised_interval_s * 2),
            max(policy.down_after_s, advertised_interval_s * 3),
        )
    if last_beat is None:
        return HeartbeatAssessment(DOWN, "heartbeat_missing", None, phase, policy)
    age = (_utc(now) - _utc(last_beat)).total_seconds()
    if age < -2:
        return HeartbeatAssessment(UNKNOWN, "clock_skew", age, phase, policy)
    age = max(0.0, age)
    if phase == CALENDAR_UNKNOWN:
        return HeartbeatAssessment(UNKNOWN, "calendar_unavailable", age, phase, policy)
    if age > policy.down_after_s:
        return HeartbeatAssessment(DOWN, "heartbeat_stale", age, phase, policy)
    if age > policy.warn_after_s:
        return HeartbeatAssessment(DEGRADED, "heartbeat_delayed", age, phase, policy)
    if cadence_mismatch:
        return HeartbeatAssessment(
            DEGRADED, "heartbeat_cadence_mismatch", age, phase, policy
        )
    return HeartbeatAssessment(HEALTHY, "heartbeat_fresh", age, phase, policy)


@dataclass(frozen=True, slots=True)
class HealthObservation:
    service_id: str
    observed_at_utc: datetime
    phase: str
    expected_interval_s: float
    warn_after_s: float
    down_after_s: float
    state: str
    process_state: str
    business_state: str
    reason_code: str
    source: str
    last_beat_at_utc: datetime | None = None
    details: dict | None = None

    def normalized(self) -> HealthObservation:
        return HealthObservation(
            **{
                **asdict(self),
                "observed_at_utc": _utc(self.observed_at_utc),
                "last_beat_at_utc": _utc(self.last_beat_at_utc)
                if self.last_beat_at_utc else None,
            }
        )


LINK_RETENTION = timedelta(hours=48)
KILL_RETENTION = timedelta(days=400)
ACCOUNT_RETENTION = timedelta(days=60)
INDEX_RETENTION = timedelta(days=10)
KILL_SOURCES = ("redis", "linux_local", "windows_gateway")


@dataclass(frozen=True, slots=True)
class KillSourceState:
    """一道停机闸的一次观测（#709 B1）。state：engaged / clear / unknown。

    reason / stamp 只取写入方原样写下的内容（停机键或本地闸文件 ``<ISO时间> <原因>``）；
    Windows 网关只上报布尔，没有原因与时间。
    """

    source: str
    state: str
    reason: str | None = None
    stamp: datetime | None = None


@dataclass(frozen=True, slots=True)
class AccountSample:
    """券商账户快照的一次留存（#709 B2）：只存三个金额与快照自带时刻，不存持仓。"""

    snapshot_at: datetime
    cash: float | None
    market_value: float | None
    total_asset: float | None


@dataclass(frozen=True, slots=True)
class IndexSample:
    """市场概览快照里一只指数的一次留存（#675）：价格、涨跌幅、成交额与快照自带时刻。"""

    snapshot_at: datetime
    symbol: str
    name: str
    price: float
    change_pct: float
    amount: float | None


@dataclass(frozen=True, slots=True)
class LinkSample:
    """一轮采样中一个链路来源的心跳状况（#662 计划 03b）。读不到时年龄与新鲜度为 None。"""

    source: str               # agent / market / executor
    beat_at: datetime | None  # 最近心跳时刻（本地时间）
    age_s: float | None
    threshold_s: float | None
    fresh: bool | None
    details: dict
    sampled_at: datetime | None = None


def _utc_iso(at: datetime) -> str:
    """与本模块其他时间同口径：无时区时间按上海时间解释，不依赖运行机器的系统时区。"""
    return _utc(at).isoformat()


class HealthStore:
    """只记状态变化与周期检查点的 SQLite WAL 存储。"""

    def __init__(
        self, path: Path, *, checkpoint_interval: timedelta = timedelta(minutes=5),
        initialize: bool = True, read_only: bool = False,
    ):
        self.path = Path(path)
        self.checkpoint_interval = checkpoint_interval
        self.read_only = read_only
        self._reader_anchor = None
        if initialize:
            if read_only:
                raise ValueError("a read-only health store cannot be initialized")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()

    def pin_reader_sidecars(self) -> None:
        """生产者保留 WAL/SHM 生命周期，读者不需要目录写权限。"""
        if getattr(self, "read_only", True):
            raise RuntimeError("only a health producer can pin reader sidecars")
        if self._reader_anchor is None:
            self._reader_anchor = self._connect()
            self._reader_anchor.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()

    def close(self) -> None:
        if getattr(self, "_reader_anchor", None) is not None:
            self._reader_anchor.close()
            self._reader_anchor = None

    def _connect(self) -> sqlite3.Connection:
        target = f"file:{self.path}?mode=ro" if self.read_only else self.path
        con = sqlite3.connect(target, timeout=5, uri=self.read_only)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=5000")
        return con

    def _initialize(self) -> None:
        with self._connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS health_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service_id TEXT NOT NULL,
                    observed_at_utc TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    expected_interval_s REAL NOT NULL,
                    warn_after_s REAL NOT NULL,
                    down_after_s REAL NOT NULL,
                    state TEXT NOT NULL,
                    process_state TEXT NOT NULL,
                    business_state TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    source TEXT NOT NULL,
                    last_beat_at_utc TEXT,
                    details TEXT NOT NULL,
                    checkpoint INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS ix_health_service_time
                ON health_observations(service_id, observed_at_utc);
                CREATE TABLE IF NOT EXISTS health_recovery_candidates (
                    service_id TEXT PRIMARY KEY,
                    healthy_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS link_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sampled_at_utc TEXT NOT NULL,
                    source TEXT NOT NULL,
                    beat_at_utc TEXT,
                    age_s REAL,
                    threshold_s REAL,
                    fresh INTEGER,
                    details TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ix_link_source_time ON link_samples(source, sampled_at_utc);
                CREATE INDEX IF NOT EXISTS ix_link_time ON link_samples(sampled_at_utc);
                CREATE TABLE IF NOT EXISTS kill_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    observed_at_utc TEXT NOT NULL,
                    source TEXT NOT NULL,
                    state TEXT NOT NULL,
                    reason TEXT,
                    stamp_utc TEXT,
                    baseline INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS ix_kill_time ON kill_events(observed_at_utc);
                CREATE TABLE IF NOT EXISTS account_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sampled_at_utc TEXT NOT NULL,
                    snapshot_at_utc TEXT NOT NULL UNIQUE,
                    cash REAL,
                    market_value REAL,
                    total_asset REAL
                );
                CREATE INDEX IF NOT EXISTS ix_account_time ON account_samples(snapshot_at_utc);
                CREATE TABLE IF NOT EXISTS market_index_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sampled_at_utc TEXT NOT NULL,
                    snapshot_at_utc TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    name TEXT NOT NULL,
                    price REAL NOT NULL,
                    change_pct REAL NOT NULL,
                    amount REAL,
                    UNIQUE(snapshot_at_utc, symbol)
                );
                CREATE INDEX IF NOT EXISTS ix_index_time ON market_index_samples(snapshot_at_utc);
            """)

    @staticmethod
    def _signature(row: sqlite3.Row | None) -> tuple | None:
        if row is None:
            return None
        return tuple(row[name] for name in (
            "phase", "expected_interval_s", "warn_after_s", "down_after_s", "state",
            "process_state", "business_state", "reason_code", "source",
            "details",
        ))

    def record_link_samples(self, rows: list[LinkSample], *, now: datetime | Callable[[], datetime]) -> None:
        """写入一轮链路采样并清理 48 小时前的采样（同一事务）；失败只记日志，不影响采样循环。"""
        if self.read_only:
            raise RuntimeError("cannot record into a read-only health store")
        now = now() if callable(now) else now
        try:
            with self._connect() as con:
                con.executemany(
                    "INSERT INTO link_samples (sampled_at_utc, source, beat_at_utc, age_s, threshold_s, fresh, details)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(_utc_iso(r.sampled_at or now), r.source, _utc_iso(r.beat_at) if r.beat_at else None, r.age_s, r.threshold_s,
                      None if r.fresh is None else int(r.fresh), json.dumps(r.details, ensure_ascii=False, sort_keys=True))
                     for r in rows])
                con.execute("DELETE FROM link_samples WHERE sampled_at_utc < ?", (_utc_iso(now - LINK_RETENTION),))
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).warning("link samples not recorded: %s", type(exc).__name__)

    def link_samples(self, since: datetime) -> list[dict]:
        """since 之后的链路采样（按时间升序）；旧库没有该表时返回空列表。"""
        with self._connect() as con:
            exists = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='link_samples'").fetchone()
            if exists is None:
                return []
            rows = con.execute(
                "SELECT sampled_at_utc, source, beat_at_utc, age_s, threshold_s, fresh, details FROM link_samples "
                "WHERE sampled_at_utc >= ? ORDER BY sampled_at_utc, id", (_utc_iso(since),)).fetchall()
        return [{**dict(r), "fresh": None if r["fresh"] is None else bool(r["fresh"]),
                 "details": json.loads(r["details"])} for r in rows]

    # ---- 急停事件（#709 B1）----
    def last_kill_states(self) -> dict[str, str]:
        """每道闸最近一次记录的状态；没有记录的闸不出现。"""
        with self._connect() as con:
            if not self._has(con, "kill_events"):
                return {}
            rows = con.execute(
                "SELECT source, state FROM kill_events WHERE id IN "
                "(SELECT MAX(id) FROM kill_events GROUP BY source)").fetchall()
        return {r["source"]: r["state"] for r in rows}

    def record_kill_states(self, states: list[KillSourceState], *, now: datetime,
                           baseline: bool = False) -> list[KillSourceState]:
        """只写状态（或原因）与上次记录不同的闸；返回实际写入的行。失败只记日志。"""
        if self.read_only:
            raise RuntimeError("cannot record into a read-only health store")
        written: list[KillSourceState] = []
        try:
            with self._connect() as con:
                last = {r["source"]: (r["state"], r["reason"]) for r in con.execute(
                    "SELECT source, state, reason FROM kill_events WHERE id IN "
                    "(SELECT MAX(id) FROM kill_events GROUP BY source)")}
                for st in states:
                    if last.get(st.source) == (st.state, st.reason):
                        continue
                    con.execute(
                        "INSERT INTO kill_events (observed_at_utc, source, state, reason, stamp_utc, baseline)"
                        " VALUES (?, ?, ?, ?, ?, ?)",
                        (_utc_iso(now), st.source, st.state, st.reason,
                         _utc_iso(st.stamp) if st.stamp else None,
                         int(baseline or st.source not in last)))
                    written.append(st)
                con.execute("DELETE FROM kill_events WHERE observed_at_utc < ?", (_utc_iso(now - KILL_RETENTION),))
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).warning("kill events not recorded: %s", type(exc).__name__)
            return []
        return written

    def kill_events(self, since: datetime) -> list[dict]:
        with self._connect() as con:
            if not self._has(con, "kill_events"):
                return []
            rows = con.execute(
                "SELECT observed_at_utc, source, state, reason, stamp_utc, baseline FROM kill_events "
                "WHERE observed_at_utc >= ? ORDER BY observed_at_utc, id", (_utc_iso(since),)).fetchall()
        return [{**dict(r), "baseline": bool(r["baseline"])} for r in rows]

    # ---- 账户分时（#709 B2）----
    def record_account_sample(self, sample: AccountSample, *, now: datetime) -> bool:
        """同一快照时刻只记一次（UNIQUE）；返回是否新写入。失败只记日志。"""
        if self.read_only:
            raise RuntimeError("cannot record into a read-only health store")
        try:
            with self._connect() as con:
                cur = con.execute(
                    "INSERT OR IGNORE INTO account_samples (sampled_at_utc, snapshot_at_utc, cash, market_value,"
                    " total_asset) VALUES (?, ?, ?, ?, ?)",
                    (_utc_iso(now), _utc_iso(sample.snapshot_at), sample.cash, sample.market_value,
                     sample.total_asset))
                con.execute("DELETE FROM account_samples WHERE snapshot_at_utc < ?",
                            (_utc_iso(now - ACCOUNT_RETENTION),))
                return cur.rowcount == 1
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).warning("account sample not recorded: %s", type(exc).__name__)
            return False

    def record_index_samples(self, samples: list[IndexSample], *, now: datetime) -> int:
        """同一快照时刻、同一指数只记一次；返回新写入条数。失败只记日志，不影响观察器。"""
        if self.read_only:
            raise RuntimeError("cannot record into a read-only health store")
        try:
            with self._connect() as con:
                written = 0
                for s in samples:
                    written += con.execute(
                        "INSERT OR IGNORE INTO market_index_samples (sampled_at_utc, snapshot_at_utc, symbol, name,"
                        " price, change_pct, amount) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (_utc_iso(now), _utc_iso(s.snapshot_at), s.symbol, s.name, s.price, s.change_pct,
                         s.amount)).rowcount
                con.execute("DELETE FROM market_index_samples WHERE snapshot_at_utc < ?",
                            (_utc_iso(now - INDEX_RETENTION),))
                return written
        except (sqlite3.Error, OSError) as exc:
            logging.getLogger(__name__).warning("index samples not recorded: %s", type(exc).__name__)
            return 0

    def index_samples(self, start: datetime, end: datetime, symbol: str | None = None) -> list[dict]:
        with self._connect() as con:
            if not self._has(con, "market_index_samples"):
                return []
            sql = ("SELECT snapshot_at_utc, symbol, name, price, change_pct, amount FROM market_index_samples "
                   "WHERE snapshot_at_utc >= ? AND snapshot_at_utc < ?")
            args: list = [_utc_iso(start), _utc_iso(end)]
            if symbol is not None:
                sql += " AND symbol = ?"
                args.append(symbol)
            rows = con.execute(sql + " ORDER BY snapshot_at_utc, symbol", args).fetchall()
        return [dict(r) for r in rows]

    def account_samples(self, start: datetime, end: datetime) -> list[dict]:
        with self._connect() as con:
            if not self._has(con, "account_samples"):
                return []
            rows = con.execute(
                "SELECT sampled_at_utc, snapshot_at_utc, cash, market_value, total_asset FROM account_samples "
                "WHERE snapshot_at_utc >= ? AND snapshot_at_utc < ? ORDER BY snapshot_at_utc",
                (_utc_iso(start), _utc_iso(end))).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _has(con: sqlite3.Connection, table: str) -> bool:
        return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                           (table,)).fetchone() is not None

    def record(self, observation: HealthObservation) -> bool:
        if self.read_only:
            raise RuntimeError("cannot record into a read-only health store")
        item = observation.normalized()
        payload = json.dumps(item.details or {}, ensure_ascii=False, sort_keys=True)
        values = (
            item.phase, item.expected_interval_s, item.warn_after_s, item.down_after_s,
            item.state, item.process_state, item.business_state, item.reason_code,
            item.source, item.last_beat_at_utc.isoformat() if item.last_beat_at_utc else None,
            payload,
        )
        with self._connect() as con:
            previous = con.execute(
                "SELECT * FROM health_observations WHERE service_id=? "
                "ORDER BY observed_at_utc DESC, id DESC LIMIT 1", (item.service_id,),
            ).fetchone()
            elapsed = None if previous is None else (
                item.observed_at_utc - datetime.fromisoformat(previous["observed_at_utc"])
            )
            if previous is not None and previous["state"] in (DEGRADED, DOWN, UNKNOWN) \
                    and item.state == HEALTHY:
                candidate = con.execute(
                    "SELECT healthy_count FROM health_recovery_candidates WHERE service_id=?",
                    (item.service_id,),
                ).fetchone()
                if candidate is None:
                    con.execute(
                        "INSERT INTO health_recovery_candidates VALUES (?, 1)",
                        (item.service_id,),
                    )
                    return False
                con.execute(
                    "DELETE FROM health_recovery_candidates WHERE service_id=?",
                    (item.service_id,),
                )
            elif item.state != HEALTHY:
                con.execute(
                    "DELETE FROM health_recovery_candidates WHERE service_id=?",
                    (item.service_id,),
                )
            changed = self._signature(previous) != values[:9] + (payload,)
            checkpoint = not changed and elapsed is not None and elapsed >= self.checkpoint_interval
            if not changed and not checkpoint:
                return False
            con.execute(
                "INSERT INTO health_observations (service_id, observed_at_utc, phase, "
                "expected_interval_s, warn_after_s, down_after_s, state, process_state, "
                "business_state, reason_code, source, last_beat_at_utc, details, checkpoint) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (item.service_id, item.observed_at_utc.isoformat(), *values, int(checkpoint)),
            )
        return True

    def latest(self, service_id: str | None = None) -> list[dict]:
        with self._connect() as con:
            if service_id is not None:
                rows = con.execute(
                    "SELECT * FROM health_observations WHERE service_id=? "
                    "ORDER BY observed_at_utc DESC, id DESC LIMIT 1", (service_id,),
                ).fetchall()
            else:
                # 复用既有 (service_id, observed_at_utc) 索引，每个服务只取最新行。
                # 避免窗口函数把全部历史 details 排序/物化后再丢弃。
                rows = con.execute(
                    "SELECT * FROM health_observations WHERE id IN ("
                    "SELECT (SELECT id FROM health_observations h "
                    "WHERE h.service_id=s.service_id "
                    "ORDER BY observed_at_utc DESC, id DESC LIMIT 1) "
                    "FROM (SELECT DISTINCT service_id FROM health_observations) s) "
                    "ORDER BY service_id"
                ).fetchall()
        return [self._row(row) for row in rows]

    def history(self, start: datetime, end: datetime, service_id: str | None = None) -> list[dict]:
        bounds = (_utc(start).isoformat(), _utc(end).isoformat())
        with self._connect() as con:
            service_ids = [service_id] if service_id is not None else [
                row[0] for row in con.execute(
                    "SELECT DISTINCT service_id FROM health_observations ORDER BY service_id"
                )
            ]
            # The production index is (service_id, observed_at_utc). A global
            # time-range query scans the complete index; one bounded lookup per
            # service uses both columns and keeps the result order unchanged.
            rows = [
                row
                for name in service_ids
                for row in con.execute(
                    "SELECT * FROM health_observations WHERE service_id=? "
                    "AND observed_at_utc BETWEEN ? AND ? "
                    "ORDER BY observed_at_utc, id",
                    (name, *bounds),
                ).fetchall()
            ]
        return [self._row(row) for row in rows]

    def daily_latest(self, start: datetime, end: datetime) -> list[dict]:
        """Return each service's last observation per Shanghai calendar day.

        The services dashboard only consumes the last observation for old-day
        cells. Keeping the reduction in SQLite avoids decoding roughly 160k
        production checkpoint payloads merely to discard them in Python.
        """
        bounds = (_utc(start).isoformat(), _utc(end).isoformat())
        with self._connect() as con:
            service_ids = [
                row[0] for row in con.execute(
                    "SELECT DISTINCT service_id FROM health_observations ORDER BY service_id"
                )
            ]
            rows = [
                row
                for name in service_ids
                for row in con.execute(
                    "SELECT * FROM ("
                    "SELECT h.*, ROW_NUMBER() OVER ("
                    "PARTITION BY date(observed_at_utc, '+8 hours') "
                    "ORDER BY observed_at_utc DESC, id DESC) AS rank "
                    "FROM health_observations h WHERE service_id=? "
                    "AND observed_at_utc BETWEEN ? AND ?) "
                    "WHERE rank=1 ORDER BY observed_at_utc, id",
                    (name, *bounds),
                ).fetchall()
            ]
        return [self._row(row) for row in rows]

    def timeline(
        self, start: datetime, end: datetime, *, max_gap: timedelta = timedelta(minutes=10),
    ) -> dict[str, list[dict]]:
        """把稀疏事件变成区间；超过检查点容忍时间的部分明确标为 unknown。"""
        begin, finish = _utc(start), _utc(end)
        if finish <= begin:
            return {}
        rows = self.history(begin - max_gap, finish)
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["service_id"], []).append(row)
        result: dict[str, list[dict]] = {}
        for service_id, events in grouped.items():
            segments: list[dict] = []
            cursor = begin
            for index, event in enumerate(events):
                observed = event["observed_at_utc"]
                if observed > finish:
                    break
                if observed > cursor:
                    self._append_segment(
                        segments, cursor, min(observed, finish), UNKNOWN, "observation_gap"
                    )
                next_at = (
                    events[index + 1]["observed_at_utc"]
                    if index + 1 < len(events) else finish
                )
                valid_start = max(begin, observed)
                valid_end = min(finish, next_at, observed + max_gap)
                if valid_end > valid_start:
                    self._append_segment(
                        segments, valid_start, valid_end, event["state"], event["reason_code"]
                    )
                cursor = max(cursor, valid_end)
            if cursor < finish:
                self._append_segment(segments, cursor, finish, UNKNOWN, "observation_gap")
            result[service_id] = segments
        return result

    @staticmethod
    def _append_segment(
        segments: list[dict], start: datetime, end: datetime, state: str, reason: str,
    ) -> None:
        if end <= start:
            return
        if segments and segments[-1]["state"] == state \
                and segments[-1]["reason_code"] == reason \
                and segments[-1]["end"] == start:
            segments[-1]["end"] = end
            segments[-1]["duration_s"] = (end - segments[-1]["start"]).total_seconds()
            return
        segments.append({
            "start": start, "end": end, "duration_s": (end - start).total_seconds(),
            "state": state, "reason_code": reason,
        })

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        value = dict(row)
        value.pop("rank", None)
        value["observed_at_utc"] = datetime.fromisoformat(value["observed_at_utc"])
        if value["last_beat_at_utc"]:
            value["last_beat_at_utc"] = datetime.fromisoformat(value["last_beat_at_utc"])
        value["details"] = json.loads(value["details"])
        value["checkpoint"] = bool(value["checkpoint"])
        return value


class HealthStoreReader(HealthStore):
    """Read and de-duplicate new and legacy observer databases during migration.

    Paths are checked on every call so the Web process can begin reading the
    component-owned database as soon as the observer creates it, without a Web
    restart.  The reader never initializes or writes either database.
    """

    def __init__(
        self, paths: tuple[Path, ...], *,
        checkpoint_interval: timedelta = timedelta(minutes=5),
    ) -> None:
        self.paths = tuple(Path(path) for path in paths)
        self.checkpoint_interval = checkpoint_interval

    def _stores(self) -> list[HealthStore]:
        return [
            HealthStore(
                path, checkpoint_interval=self.checkpoint_interval,
                initialize=False, read_only=True,
            )
            for path in self.paths if path.is_file()
        ]

    def record(self, observation: HealthObservation) -> bool:
        raise RuntimeError("cannot record through a migrating health-store reader")

    def _read_rows(self, method: str, *args) -> list[dict]:
        rows = []
        for store in self._stores():
            try:
                rows.extend(getattr(store, method)(*args))
            except sqlite3.Error as exc:
                # 新库准备/切换期间可暂不可读；保留其他已观测历史，缺测仍是未知。
                logging.getLogger(__name__).warning("health database unavailable: %s: %s", store.path, exc)
        return rows

    def link_samples(self, since: datetime) -> list[dict]:
        rows = self._read_rows("link_samples", since)
        rows.sort(key=lambda row: row["sampled_at_utc"])
        return rows

    def kill_events(self, since: datetime) -> list[dict]:
        unique = {(r["observed_at_utc"], r["source"], r["state"]): r for r in self._read_rows("kill_events", since)}
        return sorted(unique.values(), key=lambda r: r["observed_at_utc"])

    def index_samples(self, start: datetime, end: datetime, symbol: str | None = None) -> list[dict]:
        unique = {(r["snapshot_at_utc"], r["symbol"]): r for r in self._read_rows("index_samples", start, end, symbol)}
        return [unique[k] for k in sorted(unique)]

    def account_samples(self, start: datetime, end: datetime) -> list[dict]:
        unique = {r["snapshot_at_utc"]: r for r in self._read_rows("account_samples", start, end)}
        return [unique[k] for k in sorted(unique)]

    def latest(self, service_id: str | None = None) -> list[dict]:
        rows = self._read_rows("latest", service_id)
        rows.sort(key=lambda row: row["observed_at_utc"], reverse=True)
        latest: dict[str, dict] = {}
        for row in rows:
            latest.setdefault(row["service_id"], row)
        return [latest[name] for name in sorted(latest)]

    def history(
        self, start: datetime, end: datetime, service_id: str | None = None,
    ) -> list[dict]:
        return self._merge_history(self._read_rows("history", start, end, service_id))

    @staticmethod
    def _merge_history(rows: list[dict]) -> list[dict]:
        unique: dict[tuple[object, ...], dict] = {}
        for row in rows:
            identity = (
                row["service_id"], row["observed_at_utc"], row["phase"],
                row["expected_interval_s"], row["warn_after_s"],
                row["down_after_s"], row["state"], row["process_state"],
                row["business_state"], row["reason_code"], row["source"],
                row["last_beat_at_utc"],
                json.dumps(row["details"], ensure_ascii=False, sort_keys=True),
                row["checkpoint"],
            )
            unique.setdefault(identity, row)
        return sorted(
            unique.values(),
            key=lambda row: (row["service_id"], row["observed_at_utc"], row["id"]),
        )

    def daily_latest(self, start: datetime, end: datetime) -> list[dict]:
        rows = self._merge_history(self._read_rows("daily_latest", start, end))
        latest: dict[tuple[str, date], dict] = {}
        for row in rows:
            key = (row["service_id"], row["observed_at_utc"].astimezone(SHANGHAI).date())
            latest[key] = row
        return list(latest.values())
