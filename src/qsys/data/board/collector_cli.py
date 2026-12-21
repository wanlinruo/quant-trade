"""打板看板盘中采集器（#648 P2，常驻服务 ``qsys-limit-up-board``）。

- 盘前（08:30 起）：拉取同花顺概念快照与当日 ST 名单（Tushare 直取）；待盘前任务把当日
  stk_limit 写入 warehouse 后，连同昨日连板高度一次性落入看板库。之后当日输入不再变化。
- 盘中（09:15–15:05）：按网关发布间隔（15 秒）只读 Redis ``state:quote_realtime_latest``，
  失败或过慢时退避（#666），按 ``published_at`` 去重，
  先写当日临时全量，再推进状态机并保存事件与情绪聚合。重启后用临时全量重放恢复状态。
- 收盘后（15:10 起）：压缩为入选票全日序列，校验通过才删除临时全量。
- 盘后（17:30–23:30）：当日 ``limit_list_d`` 入库后对账，只记差异，不改写盘中观测。

只读 Redis 与 warehouse，只写本组件状态目录。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import stat
import sys
import time as time_mod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import structlog

from qsys.data.board.concepts import ConceptSnapshot, build_snapshot
from qsys.data.board.ladder import previous_heights, today_height
from qsys.data.board.live import BoardDay
from qsys.data.board.reconcile import Observed, reconcile
from qsys.data.board.store import BoardStore
from qsys.live.messages import QuoteSnapshot
from qsys.ops.storage import FREE_FAIL_BYTES, GIB, disk_status

log = structlog.get_logger("limit-up-board")
TZ = ZoneInfo("Asia/Shanghai")

CONCEPTS_FROM = time(8, 30)
COLLECT_FROM, COLLECT_UNTIL = time(9, 15), time(15, 5)
COMPACT_FROM = time(15, 10)
RECONCILE_FROM, RECONCILE_UNTIL = time(17, 30), time(23, 30)
RECONCILE_RETRY = timedelta(minutes=10)
SESSIONS_RETRY_S = 60.0
PREPARE_RETRY_S = 30.0
MEMBER_PAUSE_S = 0.35
# 行情快照约 1.8 MB，与实盘/模拟共用 Linux↔Windows 的单条隧道（#666）：取数不快于网关
# 发布间隔；失败或单次传输过慢说明隧道已拥塞，采集器退避让出带宽，不重试抢占。
QUOTE_INTERVAL = timedelta(seconds=15)
SLOW_FETCH_S = 3.0
FETCH_BACKOFF_S, FETCH_BACKOFF_MAX_S = 30.0, 120.0


class _WarehouseBusy(TimeoutError):
    """共享锁未取得，区别于已经持锁后的查询超时。"""


@contextmanager
def shared_lock(path: Path | None, timeout_s: float = 120.0) -> Iterator[None]:
    """读 warehouse 时短暂持有共享锁，避免读到写入中的分区；不长期占锁阻塞写入方。"""
    if not math.isfinite(timeout_s) or timeout_s < 0:
        raise ValueError(f"timeout_s 必须为有限非负数: {timeout_s!r}")
    if path is None:
        yield
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        deadline = time_mod.monotonic() + timeout_s
        step_s = min(0.05, timeout_s) if timeout_s < 1.0 else 1.0
        first = True
        while True:
            if not first and time_mod.monotonic() >= deadline:
                raise _WarehouseBusy("warehouse 写锁长时间被占用")
            first = False
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time_mod.monotonic()
                if remaining <= 0:
                    raise _WarehouseBusy("warehouse 写锁长时间被占用") from None
                time_mod.sleep(min(step_s, remaining))
        yield
    finally:
        os.close(fd)


def fetch_concepts(provider, day: date, now: Callable[[], datetime],
                   pause: Callable[[float], None] = time_mod.sleep,
                   ) -> tuple[ConceptSnapshot, dict[str, str]]:
    index = provider.ths_index()
    if index.is_empty():
        raise RuntimeError("ths_index 返回空")
    concepts = index.filter(pl.col("type") == "N")
    members = {}
    for code in concepts["ts_code"].to_list():
        pause(MEMBER_PAUSE_S)
        frame = provider.ths_member(code)
        if frame.is_empty():
            # 空成分是真实事实（新建概念等）还是接口失败无法区分；按空集合保存并留 count 对照。
            frame = pl.DataFrame({"con_code": []}, schema={"con_code": pl.String})
        members[code] = frame
    names = dict(zip(concepts["ts_code"].to_list(), concepts["name"].to_list(), strict=True))
    return build_snapshot(day, index, members, now()), names


def _parse_sessions(cal: pl.DataFrame) -> list[date]:
    raw_days = cal["dt"].to_list()
    if any(d is None for d in raw_days) or len(raw_days) != len(set(raw_days)):
        raise ValueError(f"trading_calendar 包含重复或空交易日: {raw_days}")
    return sorted(raw_days)


def _trading_calendar_version(query: object, day: date) -> tuple[tuple[str, int, int, int, int], ...] | None:
    """显式枚举受管 trading_calendar 分区的文件指纹；任一路径异常/链接/空文件返回 None（fail-closed）。"""
    del day
    wh = getattr(query, "_wh", None)
    root = getattr(wh, "root", None)
    if root is None:
        return None
    try:
        resolved_root = Path(root).resolve(strict=True)
        base = resolved_root / "trading_calendar"
        base_st = os.lstat(base)
        if stat.S_ISLNK(base_st.st_mode) or not stat.S_ISDIR(base_st.st_mode):
            return None
        entries: list[tuple[str, int, int, int, int]] = []
        with os.scandir(base) as it:
            year_entries = sorted(
                (entry for entry in it if entry.name.startswith("year=")),
                key=lambda entry: entry.name,
            )
        for entry in year_entries:
            dir_st = os.lstat(entry.path)
            if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
                return None
            part_path = Path(entry.path) / "part.parquet"
            part_st = os.lstat(part_path)
            if (stat.S_ISLNK(part_st.st_mode)
                    or not stat.S_ISREG(part_st.st_mode)
                    or part_st.st_size <= 0):
                return None
            entries.append((
                entry.name, part_st.st_dev, part_st.st_ino,
                part_st.st_mtime_ns, part_st.st_size,
            ))
        return tuple(entries) if entries else None
    except (OSError, RuntimeError):
        return None


@dataclass
class Collector:
    store: BoardStore
    query: object  # WarehouseQuery
    provider: object  # TushareProvider
    transport: object  # 只读 Transport（get_key）
    quote_key: str
    lock: Path | None = None
    lock_timeout_s: float = 120.0
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(TZ).replace(tzinfo=None))
    pause: Callable[[float], None] = time_mod.sleep
    monotonic: Callable[[], float] = time_mod.monotonic
    calendar_version: Callable[[date], object] | None = None
    quote_interval: timedelta = QUOTE_INTERVAL
    sessions_retry_s: float = SESSIONS_RETRY_S
    prepare_retry_s: float = PREPARE_RETRY_S
    next_fetch: datetime | None = None
    fetch_backoff_s: float | None = None
    board: BoardDay | None = None
    concepts: dict[date, tuple[ConceptSnapshot | None, dict[str, str], str | None]] = field(
        default_factory=dict)
    st: dict[date, set[str] | None] = field(default_factory=dict)
    next_reconcile: datetime | None = None
    next_refresh: datetime | None = None
    _cached_sessions_day: date | None = None
    _cached_sessions: list[date] | None = None
    _cached_sessions_version: object | None = None
    _sessions_retry_after: tuple[date, float, object | None] | None = None
    _prepare_retry_after: tuple[date, float] | None = None
    status: dict = field(default_factory=dict)

    def _read_calendar_version(self, day: date) -> object | None:
        if self.calendar_version is not None:
            return self.calendar_version(day)
        return _trading_calendar_version(self.query, day)

    def _clear_sessions_positive_cache(self) -> None:
        self._cached_sessions_day = None
        self._cached_sessions = None
        self._cached_sessions_version = None

    def _reset_sessions_cache(self, day: date) -> None:
        if self._cached_sessions_day != day:
            self._clear_sessions_positive_cache()
        if self._sessions_retry_after is not None and self._sessions_retry_after[0] != day:
            self._sessions_retry_after = None

    def _reset_prepare_retry(self, day: date) -> None:
        if self._prepare_retry_after is not None and self._prepare_retry_after[0] != day:
            self._prepare_retry_after = None

    def _load_verified_sessions_locked(self, day: date) -> tuple[list[date], object | None]:
        """在已持共享锁的前提下读取并校验交易日历；读取前后指纹不一致时有界重查。"""
        for _ in range(2):
            ver_before = self._read_calendar_version(day)
            cal = self.query.trading_calendar(day - timedelta(days=60), day, open_only=True)
            ver_after = self._read_calendar_version(day)
            if ver_before != ver_after:
                continue
            days = _parse_sessions(cal)
            return days, ver_after
        raise RuntimeError("trading_calendar 在读取期间持续变更")

    def _update_sessions_state(self, day: date, days: list[date], verified_ver: object | None) -> None:
        if days and days[-1] == day:
            if verified_ver is not None:
                self._cached_sessions_day = day
                self._cached_sessions = list(days)
                self._cached_sessions_version = verified_ver
            else:
                self._clear_sessions_positive_cache()
            self._sessions_retry_after = None
        else:
            self._clear_sessions_positive_cache()
            self._sessions_retry_after = (day, self.monotonic() + self.sessions_retry_s, verified_ver)

    def _calendar_still_open(self, day: date) -> bool:
        """仅当当前非空指纹与正缓存一致时走免锁快速路径，其余情况一律在共享锁内重查。"""
        ver = self._read_calendar_version(day)
        if (ver is not None
                and self._cached_sessions_day == day
                and self._cached_sessions_version is not None
                and ver == self._cached_sessions_version):
            return True
        refreshed = self.sessions(day)
        return bool(refreshed and refreshed[-1] == day)

    # ---- 日历 ----
    def sessions(self, day: date) -> list[date]:
        self._reset_sessions_cache(day)
        ver = self._read_calendar_version(day)
        if (ver is not None
                and self._cached_sessions_day == day
                and self._cached_sessions is not None
                and ver == self._cached_sessions_version):
            return list(self._cached_sessions)
        if self._sessions_retry_after is not None:
            _, retry_until, retry_ver = self._sessions_retry_after
            if (ver is not None and retry_ver is not None
                    and ver == retry_ver and self.monotonic() < retry_until):
                return []
        with shared_lock(self.lock, timeout_s=self.lock_timeout_s):
            days, verified_ver = self._load_verified_sessions_locked(day)
        self._update_sessions_state(day, days, verified_ver)
        return days

    # ---- 盘前 ----
    def prepare(self, day: date, sessions: list[date]) -> bool:
        if day not in self.concepts:
            try:
                snap, names = fetch_concepts(self.provider, day, self.clock, self.pause)
                self.concepts[day] = (snap, names, None)
            except Exception as exc:
                self.concepts[day] = (None, {}, f"{type(exc).__name__}: {exc}")
        if day not in self.st:
            try:
                frame = self.provider.stock_st(day)
                self.st[day] = set(frame["ts_code"].to_list()) if not frame.is_empty() else None
            except Exception:
                self.st[day] = None
        # 不在准备阶段排队等盘前写锁，下一轮重试期间仍要采集原始帧。
        with shared_lock(self.lock, timeout_s=0):
            limits_frame = self.query.price_limits(None, day, day)
            locked_ver = self._read_calendar_version(day)
            if (locked_ver is not None
                    and self._cached_sessions_day == day
                    and self._cached_sessions is not None
                    and locked_ver == self._cached_sessions_version):
                active_sessions = list(self._cached_sessions)
            else:
                active_sessions, verified_ver = self._load_verified_sessions_locked(day)
                self._update_sessions_state(day, active_sessions, verified_ver)
                if not active_sessions or active_sessions[-1] != day:
                    return False
            if limits_frame.is_empty():
                return False  # 等盘前任务写入当日直取涨跌停价
            limits = {r["symbol"]: (r["limit_up"], r["limit_down"])
                      for r in limits_frame.iter_rows(named=True)}
            prev_day = active_sessions[-2] if len(active_sessions) >= 2 else None
            heights, heights_error = None, None
            if prev_day is None:
                heights_error = "交易日历缺前一交易日"
            else:
                start = active_sessions[0]
                flags = self.query.daily_flags(start, prev_day)
                limit_list = self.query.limit_list(None, start, prev_day)
                if flags.filter(pl.col("dt") == prev_day).is_empty():
                    heights_error = f"{prev_day} daily_flags 未入库"
                elif limit_list.filter(pl.col("dt") == prev_day).is_empty():
                    heights_error = f"{prev_day} limit_list_d 未入库"
                else:
                    heights = previous_heights(prev_day, limit_list, flags, active_sessions)
        snap, names, concept_error = self.concepts[day]
        self.store.save_preparation(
            day, prev_day=prev_day, limits=limits, prev_heights=heights,
            heights_error=heights_error, st_symbols=self.st[day], concepts=snap,
            concept_names=names, concept_error=concept_error, prepared_at=self.clock())
        log.info("board.prepared", day=str(day), limits=len(limits),
                 concepts=None if snap is None else len(snap.members),
                 concept_error=concept_error, heights_error=heights_error)
        return True

    # ---- 恢复 ----
    def restore(self, day: date) -> BoardDay:
        board = self.store.load_board_day(day)
        last = self.store.last_published(day)
        if self.store.raw_path(day).exists():
            for published_at, quotes in self.store.raw_snapshots(day):
                got = board.ingest(published_at, quotes)
                if got is not None and (last is None or published_at > last):
                    # 全量已落盘而派生结果未保存（上次在两步之间退出）：补存同一派生结果。
                    self.store.save_step(day, published_at, got[0], got[1], board.tracked)
        return board

    # ---- 盘中 ----
    def fetch(self, now: datetime) -> str | None:
        """取一次快照并安排下次取数时刻；失败或过慢时退避（加倍，有上限）。"""
        started = self.monotonic()
        try:
            raw = self.transport.get_key(self.quote_key)
        except Exception:
            self._schedule_fetch(now, None)
            raise
        self._schedule_fetch(now, self.monotonic() - started)
        return raw

    def _schedule_fetch(self, now: datetime, elapsed: float | None) -> None:
        if elapsed is not None and elapsed <= SLOW_FETCH_S:
            self.fetch_backoff_s = None
            self.next_fetch = now + self.quote_interval
        else:
            self.fetch_backoff_s = FETCH_BACKOFF_S if self.fetch_backoff_s is None \
                else min(self.fetch_backoff_s * 2, FETCH_BACKOFF_MAX_S)
            self.next_fetch = now + timedelta(seconds=self.fetch_backoff_s)
            log.warning("board.fetch_backoff", elapsed_s=elapsed, backoff_s=self.fetch_backoff_s)
        self.status.update(
            fetch_seconds=None if elapsed is None else round(elapsed, 3),
            fetch_backoff_s=self.fetch_backoff_s)

    def collect(self, day: date, now: datetime, *, raw_only: bool = False) -> bool:
        if self.next_fetch is not None and now < self.next_fetch:
            return False
        if raw_only:
            # 限价全天未到会留下无法压缩的跨日原始库，额外采集须保护数据盘。
            self.store.raw_dir.mkdir(parents=True, exist_ok=True)
            if disk_status(self.store.raw_dir).free < FREE_FAIL_BYTES + GIB:
                raise OSError("原始行情盘不足 11 GiB，暂停限价就绪前的额外采集")
        raw = self.fetch(now)
        if not raw:
            return False
        snapshot = QuoteSnapshot.model_validate_json(raw)
        published = snapshot.published_at.replace(tzinfo=None)
        if published.date() != day or not snapshot.quotes:
            return False
        board = None if raw_only else self.board
        if not raw_only:
            assert board is not None and board.day == day
            if board.last_published is not None and published <= board.last_published:
                return False
        if not self._calendar_still_open(day):
            self.status["phase"] = "closed"
            return False
        if not self.store.append_raw(day, published, snapshot.quotes):
            return False
        if board is None:
            return True
        got = board.ingest(published, snapshot.quotes)
        if got is None:
            return False
        self.store.save_step(day, published, got[0], got[1], board.tracked)
        self.status.update(last_published=published.isoformat(), quotes=len(snapshot.quotes),
                           sealed=got[1].sealed)
        return True

    # ---- 盘后对账 ----
    def reconcile_day(self, day: date, now: datetime) -> bool:
        with shared_lock(self.lock, timeout_s=self.lock_timeout_s):
            direct = self.query.limit_list(None, day, day)
        if direct.is_empty():
            return False
        board = self.board if self.board is not None and self.board.day == day \
            else self.store.load_board_day(day)
        observed = []
        for symbol, first_seal, open_times, ever_sealed in self.store.board_rows(day):
            prev = None if board.prev_heights is None else board.prev_heights.get(symbol)
            observed.append(Observed(
                symbol, today_height(prev, bool(ever_sealed)),
                datetime.fromisoformat(first_seal) if first_seal else None, open_times))
        self.store.save_reconcile(day, reconcile(observed, direct), now)
        return True

    def _refresh_reconciliation(self, now: datetime) -> None:
        # 首次对账沿用原入口。仅已成功且有生产仓库锁的看板检查晚轮。
        if self.lock is None or (self.next_refresh is not None and now < self.next_refresh):
            return
        self.next_refresh = now + timedelta(minutes=1)
        from qsys.data.board.late_reconcile import refresh

        try:
            result = refresh(self.store.path, self.lock, self.query, now, self.clock)
        except (_WarehouseBusy, BlockingIOError):
            result = "busy"
        except Exception as exc:
            # 错误类型可供定位，回执内容、路径和 SQL 不写入公开状态。
            log.warning("board.recheck_failed", day=str(now.date()), error_type=type(exc).__name__)
            result = "rejected"
        self.status["recheck"] = result
        if result == "updated":
            log.info("board.reconciled_again", day=str(now.date()), recorded_at=now.isoformat())

    # ---- 主循环一步 ----
    def step(self) -> None:
        now = self.clock()
        day, clock = now.date(), now.time()
        self._reset_sessions_cache(day)
        self._reset_prepare_retry(day)
        if self.status.get("day") != day.isoformat():
            self.status.pop("recheck", None)
        self.status = {**self.status, "loop_at": now.isoformat(timespec="seconds"),
                       "day": day.isoformat(), "error": None}
        if clock < CONCEPTS_FROM:
            return
        sessions = self.sessions(day)
        if not sessions or sessions[-1] != day:
            self._prepare_retry_after = None
            self.status["phase"] = "closed"
            return
        collecting = COLLECT_FROM <= clock <= COLLECT_UNTIL
        if not self.store.prepared(day):
            self.status["phase"] = "preparing"
            if self._prepare_retry_after is None or self.monotonic() >= self._prepare_retry_after[1]:
                try:
                    ready = self.prepare(day, sessions)
                except _WarehouseBusy:
                    ready = False
                if self._sessions_retry_after is not None and self._sessions_retry_after[0] == day:
                    self._prepare_retry_after = None
                    self.status["phase"] = "closed"
                    return
                self._prepare_retry_after = None if ready else (
                    day, self.monotonic() + self.prepare_retry_s)
            if self._prepare_retry_after is not None:
                if collecting:
                    if not self._calendar_still_open(day):
                        self.status["phase"] = "closed"
                        return
                    self.collect(day, now, raw_only=True)
                return
        if self.board is None or self.board.day != day:
            self.board = self.restore(day)
            self.next_reconcile = self.next_refresh = None
        if collecting:
            if not self._calendar_still_open(day):
                self.status["phase"] = "closed"
                return
            self.status["phase"] = "collecting"
            self.collect(day, now)
        elif clock >= COMPACT_FROM and not self.store.compacted(day):
            self.status["phase"] = "compacting"
            error = self.store.compact(day, now)
            if error:
                log.error("board.compact_failed", day=str(day), error=error)
            try:
                pruned = self.store.prune_series(day, now)
                if pruned:
                    log.info("board.series_pruned", day=str(day), days=pruned)
            except Exception as exc:  # 保留清理失败不影响采集与对账
                log.error("board.series_prune_failed", day=str(day), error=str(exc))
        elif RECONCILE_FROM <= clock <= RECONCILE_UNTIL and not self.store.reconciled(day):
            self.status["phase"] = "reconciling"
            if self.next_reconcile is None or now >= self.next_reconcile:
                self.next_reconcile = now + RECONCILE_RETRY
                self.reconcile_day(day, now)
        else:
            self.status["phase"] = "idle"
            if time(19, 10) <= clock <= RECONCILE_UNTIL:
                self._refresh_reconciliation(now)

    def write_status(self) -> None:
        path = self.store.root / "status.json"
        tmp = path.with_name("status.json.tmp")
        tmp.write_text(json.dumps(self.status, ensure_ascii=False, default=str))
        tmp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--warehouse-lock", type=Path, default=None)
    parser.add_argument("--poll", type=float, default=5.0)
    args = parser.parse_args()

    from qsys.data.providers.tushare import TushareProvider
    from qsys.data.providers.tushare_client import TushareClient
    from qsys.data.query import WarehouseQuery
    from qsys.data.storage import Warehouse
    from qsys.live.config import load_deploy_config, load_tushare_config
    from qsys.live.readonly_transport import readonly_from_config

    cfg = load_deploy_config(args.config)
    args.state_root.mkdir(parents=True, exist_ok=True)
    collector = Collector(
        store=BoardStore(args.state_root),
        query=WarehouseQuery(Warehouse(args.warehouse)),
        provider=TushareProvider(TushareClient(load_tushare_config(args.config).token)),
        transport=readonly_from_config(cfg),
        quote_key=cfg.streams.quote_latest,
        lock=args.warehouse_lock,
    )
    log.info("board.started")
    while True:
        try:
            collector.step()
        except Exception as exc:  # 常驻：单步失败记录后继续，不伪造数据
            collector.status["error"] = f"{type(exc).__name__}: {exc}"
            log.error("board.step_failed", error=collector.status["error"])
        try:
            collector.write_status()
        except OSError as exc:
            log.error("board.status_failed", error=str(exc))
        time_mod.sleep(max(1.0, args.poll))


if __name__ == "__main__":
    sys.exit(main())
