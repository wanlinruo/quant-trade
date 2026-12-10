"""Windows-side read-only QMT market gateway for paper and live trading.

This process imports ``xtdata`` only.  It deliberately has no account id,
trader adapter, or order API, so the quote process cannot reach real funds.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time as wall_time, timedelta
from typing import Callable, Sequence

import structlog

from qsys.live.config import load_deploy_config
from qsys.live.messages import MarketQuote
from qsys.live.redis_transport import RedisTransport
from qsys.ops.health import HeartbeatCadence, heartbeat_policy, trading_phase
from qsys.paper.quotes import MarketGateway, build_market_schedule

log = structlog.get_logger("market-gateway")


@dataclass
class TradingSessionCache:
    """Refresh QMT's current-day calendar until its delayed data is available.

    MiniQMT can return an empty trading-date result shortly after midnight and
    populate it later in the morning.  An empty first result must therefore
    not be treated as authoritative for the rest of the day.
    """

    refresh_interval: float = 300.0
    missing_today_retry_interval: float = 30.0
    sessions: list[date] = field(default_factory=list)
    day: date | None = None
    next_refresh: float = 0.0

    def refresh_if_due(
        self,
        wall: datetime,
        monotonic: float,
        provider: Callable[[date, date], list[date]],
    ) -> list[date]:
        today = wall.date()
        if self.day != today:
            self.day = today
            self.sessions = []
            self.next_refresh = 0.0
        if monotonic < self.next_refresh:
            return self.sessions

        # Set the retry deadline before calling QMT so a transient exception
        # cannot turn the 100 ms gateway loop into a calendar-query storm.
        self.next_refresh = monotonic + max(1.0, self.refresh_interval)
        # MiniQMT may not expose future sessions.  Starting the query at
        # ``today`` therefore yields an empty result on weekends/holidays and
        # incorrectly keeps health monitoring in conservative
        # ``calendar_unknown`` mode.  Recent past sessions prove that the
        # calendar source is available while today's absence still means the
        # market is closed.
        refreshed = provider(today - timedelta(days=40), today + timedelta(days=40))
        if refreshed:
            self.sessions = refreshed
            # A non-empty calendar is not necessarily current: after a long
            # holiday MiniQMT can expose historical sessions before adding
            # today.  Retry quickly around startup instead of preserving a
            # false off-hours cadence for the full five-minute cache period.
            clock = wall.time()
            opening_window = wall_time(8, 40) <= clock < wall_time(9, 30)
            if today.weekday() < 5 and today not in refreshed and opening_window:
                self.next_refresh = monotonic + max(
                    1.0, min(self.refresh_interval, self.missing_today_retry_interval)
                )
        return self.sessions


def qmt_provider(symbols):
    from xtquant import xtdata

    raw = xtdata.get_full_tick(list(symbols)) or {}
    out = {}
    for symbol in symbols:
        item = raw.get(symbol) or {}
        def direct(*names):
            for name in names:
                if name in item and item[name] is not None:
                    return item[name]
            raise KeyError("missing native quote field")
        try:
            stamp = float(direct("time", "timetag"))
            if stamp <= 0:
                continue
            at = datetime.fromtimestamp(stamp / 1000)
            price = float(direct("lastPrice", "last_price"))
            opening, high, low = (float(direct(name)) for name in ("open", "high", "low"))
            previous = float(direct("lastClose", "preClose"))
            volume, amount = direct("volume"), float(direct("amount"))
            if not all(math.isfinite(v) for v in (price, opening, high, low, previous, amount)) \
                    or isinstance(volume, bool) or not math.isfinite(float(volume)) \
                    or float(volume) != int(volume) or volume < 0 or amount < 0:
                continue
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            # 缺原生字段就留缺口；不以当前时间、其他价格或0伪造返回。
            continue
        out[symbol] = MarketQuote(
            symbol=symbol, at=at, price=price,
            open=opening, high=high, low=low, prev_close=previous,
            # QMT tick volume is lots (手); the cross-machine contract uses shares.
            volume=int(volume) * 100,
            amount=amount,
            upper_limit=_optional_float(item, "upStopPrice", "upperLimit"),
            lower_limit=_optional_float(item, "downStopPrice", "lowerLimit"),
            suspended=price <= 0,
            bid1=_level(item, "bidPrice", "bid", index=0),
            ask1=_level(item, "askPrice", "ask", index=0),
            bid1_volume=int(_level(item, "bidVol", "bidVolume", index=0)),
            ask1_volume=int(_level(item, "askVol", "askVolume", index=0)),
            tick_size=float(item.get("priceTick") or 0.01),
        )
    return out


def qmt_limit_detail(symbols):
    """QMT 合约详情里的当日涨跌停价，仅用于与 Tushare stk_limit 核对。"""
    from xtquant import xtdata

    out = {}
    for symbol in symbols:
        item = xtdata.get_instrument_detail(symbol) or {}
        up, down = item.get("UpStopPrice"), item.get("DownStopPrice")
        if up is not None and down is not None:
            out[symbol] = (float(up), float(down))
    return out


def qmt_market_overview_symbols(extra_symbols: Sequence[str] = ()):
    """原样取得本次请求集合，不用返回报价反推应有覆盖。"""
    from xtquant import xtdata

    # QMT 的全 A 股权威集合名是「沪深京A股」；「沪深A股」不含北交所，
    # 「北交所」不是有效集合名（2026-09-19 节点实测分别为 5218 / 0 只）。
    # 板块成分缓存可能滞后于新股上市（920298.BJ 上市三天后仍未入集合），
    # 还会混入 81/82/89/91 开头的指数或发行代码。因此当盘前 Tushare
    # stk_limit 已发布时，以它的全市场股票代码为准；价格仍全部读取 QMT。
    symbols = list(extra_symbols)
    if not symbols:
        symbols = list(xtdata.get_stock_list_in_sector("沪深京A股") or [])
    return sorted(set(symbols))


def qmt_market_overview(extra_symbols: Sequence[str] = ()):
    """Fetch the live A-share breadth universe plus the four headline indices."""
    symbols = qmt_market_overview_symbols(extra_symbols)
    return qmt_provider(sorted(set(symbols) | {"000001.SH", "399001.SZ", "399006.SZ", "000300.SH"}))


def published_limit_symbols(transport, streams, day: date) -> list[str]:
    """Return the current session's authoritative A-share symbol universe."""
    raw = transport.get_key(f"{streams.price_limits}:{day:%Y%m%d}")
    return sorted(json.loads(raw)) if raw else []


def qmt_trading_sessions(start: date, end: date) -> list[date]:
    from xtquant import xtdata

    stamps = xtdata.get_trading_dates(
        "SH", start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    ) or []
    return [datetime.fromtimestamp(float(stamp) / 1000).date() for stamp in stamps]


def _optional_float(item, *names):
    for name in names:
        value = item.get(name)
        if value not in (None, "", 0):
            return float(value)
    return None


def _level(item, *names, index=0):
    for name in names:
        value = item.get(name)
        if isinstance(value, (list, tuple)) and len(value) > index:
            return float(value[index] or 0)
        if value not in (None, "") and index == 0:
            return float(value or 0)
    return 0.0


class MarketHeartbeatKeepalive:
    """Bounded background heartbeat keepalive for slow blocking RPCs (#823).

    Only publishes while an explicit activity window is active on the main loop
    (e.g. ``limit_check``) and stops WITHOUT refreshing ``at`` once
    ``max_keepalive_s`` is reached, so a truly deadlocked main loop cannot
    masquerade as healthy or extend downstream stale-detection latency.
    """

    def __init__(
        self,
        beat_fn: Callable[..., None],
        *,
        max_keepalive_s: float = 180.0,
        poll_interval_s: float = 0.5,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        if (
            isinstance(max_keepalive_s, bool)
            or not isinstance(max_keepalive_s, (int, float))
            or not math.isfinite(max_keepalive_s)
            or max_keepalive_s <= 0
        ):
            raise ValueError("max_keepalive_s must be finite and positive")
        if (
            isinstance(poll_interval_s, bool)
            or not isinstance(poll_interval_s, (int, float))
            or not math.isfinite(poll_interval_s)
            or poll_interval_s <= 0
        ):
            raise ValueError("poll_interval_s must be finite and positive")
        self._beat = beat_fn
        self.max_keepalive_s = float(max_keepalive_s)
        self.poll_interval_s = float(poll_interval_s)
        self._monotonic = monotonic
        self._now = now
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._active_key: str | None = None
        self._active_phase: str | None = None
        self._active_interval_s: float = 5.0
        self._started_at: datetime | None = None
        self._started_monotonic: float | None = None
        self._next_beat_monotonic: float = 0.0
        self._timed_out: bool = False
        self._event_published: bool = False
        self._pending_idle: tuple[float, str | None, datetime] | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            stop_ev = threading.Event()
            self._stop_event = stop_ev
            thread = threading.Thread(
                target=self._run, args=(stop_ev,), name="market-heartbeat-keepalive", daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self) -> None:
        with self._lock:
            stop_ev = self._stop_event
            thread = self._thread
            if stop_ev is not None:
                stop_ev.set()
            self._cond.notify_all()
        if thread is not None:
            thread.join(timeout=max(1.0, self.poll_interval_s * 4))
            if not thread.is_alive():
                with self._lock:
                    if self._thread is thread:
                        self._thread = None
                        self._stop_event = None

    def publish_idle(self, *, expected_interval_s: float, phase: str | None) -> None:
        """Non-blocking handoff of an idle heartbeat to the single writer thread (Audit R3 High-1)."""
        idle_at = self._now()
        with self._lock:
            self._pending_idle = (float(expected_interval_s), phase, idle_at)
            self._cond.notify_all()

    @contextmanager
    def activity(
        self,
        key: str,
        *,
        expected_interval_s: float,
        phase: str | None,
    ):
        now_m = self._monotonic()
        started_at = self._now()
        interval = max(1.0, float(expected_interval_s))
        with self._lock:
            if self._active_key is not None:
                raise RuntimeError(f"nested keepalive activity is not supported (active={self._active_key})")
            self._active_key = key
            self._active_phase = phase
            self._active_interval_s = interval
            self._started_at = started_at
            self._started_monotonic = now_m
            self._next_beat_monotonic = now_m + interval
            self._timed_out = False
        try:
            yield
        finally:
            # Non-blocking exit: only enqueue a closing idle beat if an event heartbeat was
            # actually published for this activity; stamp idle_at at exit so delayed retries
            # never fabricate a fresh heartbeat timestamp for a hung main loop (Audit R6 High-1).
            exit_at = self._now()
            with self._lock:
                self._active_key = None
                self._active_phase = None
                self._started_at = None
                self._started_monotonic = None
                self._timed_out = False
                if self._event_published:
                    self._pending_idle = (interval, phase, exit_at)
                    self._cond.notify_all()

    def pulse_if_due(self) -> bool:
        """Single-writer heartbeat publisher: flushes queued idle beats or due activity keepalives.

        Once ``max_keepalive_s`` is reached, logs an error and stops keepalive
        WITHOUT refreshing ``at``, so downstream health/kill checks detect staleness
        promptly instead of extending the failure window (Audit High-2).
        """
        payload: dict | None = None
        idle_meta: tuple[float, str | None, datetime] | None = None
        timed_out_key: str | None = None
        now_m = self._monotonic()
        with self._lock:
            # Always flush a queued idle beat first even if a new activity has already started,
            # so a finished slow event never remains stuck in Redis (Audit R4 High-1).
            if self._pending_idle is not None:
                idle_interval, idle_phase, idle_at = self._pending_idle
                self._pending_idle = None
                idle_meta = (idle_interval, idle_phase, idle_at)
                payload = {
                    "expected_interval_s": idle_interval,
                    "phase": idle_phase,
                    "at": idle_at,
                    "activity": "idle",
                }
            elif self._active_key is not None and not self._timed_out and self._started_monotonic is not None:
                elapsed = now_m - self._started_monotonic
                if elapsed >= self.max_keepalive_s:
                    self._timed_out = True
                    timed_out_key = self._active_key
                elif now_m >= self._next_beat_monotonic:
                    self._next_beat_monotonic = now_m + self._active_interval_s
                    self._event_published = True
                    payload = {
                        "expected_interval_s": self._active_interval_s,
                        "phase": self._active_phase,
                        "activity": "event",
                        "event_key": self._active_key,
                        "event_phase": self._active_phase,
                        "event_started_at": self._started_at,
                        "event_timeout_s": self.max_keepalive_s,
                        "event_timed_out": False,
                    }
            else:
                return False
        if timed_out_key is not None:
            log.error(
                "market_gateway.activity_timeout",
                event_key=timed_out_key,
                timeout_s=self.max_keepalive_s,
            )
            return False
        if payload is None:
            return False
        try:
            self._beat(**payload)
        except Exception:
            # Audit R5 High-1: if a closing idle (clearing a previously published event) fails
            # transiently, preserve it for retry so the stale event cannot remain stuck in Redis.
            if idle_meta is not None:
                with self._lock:
                    if self._event_published and self._pending_idle is None:
                        self._pending_idle = idle_meta
            raise
        if idle_meta is not None:
            with self._lock:
                self._event_published = False
        return True

    def _run(self, stop_ev: threading.Event) -> None:
        while not stop_ev.is_set():
            try:
                if self.pulse_if_due():
                    continue
            except Exception as exc:
                log.error("market_gateway.keepalive_heartbeat_error", error=str(exc))
                # Back off on write failure so persistent Redis errors cannot spin a tight loop (Audit R6 M1).
                stop_ev.wait(self.poll_interval_s)
                continue
            with self._lock:
                if stop_ev.is_set():
                    break
                if self._pending_idle is not None:
                    continue
                self._cond.wait(timeout=self.poll_interval_s)


def main() -> int:
    parser = argparse.ArgumentParser(description="QMT 只读实时行情网关")
    parser.add_argument("--config", default=None)
    parser.add_argument("--poll", type=float, default=0.1)
    parser.add_argument("--overview-interval", type=float, default=15.0)
    parser.add_argument("--calendar-refresh-interval", type=float, default=300.0)
    parser.add_argument("--limit-check-budget", type=float, default=0.5)
    parser.add_argument("--limit-check-sub-batch", type=int, default=5)
    parser.add_argument("--keepalive-timeout", type=float, default=180.0)
    args = parser.parse_args()
    if not math.isfinite(args.limit_check_budget) or args.limit_check_budget <= 0:
        parser.error("--limit-check-budget must be finite and positive")
    if args.limit_check_sub_batch < 1:
        parser.error("--limit-check-sub-batch must be >= 1")
    if not math.isfinite(args.keepalive_timeout) or args.keepalive_timeout <= 0:
        parser.error("--keepalive-timeout must be finite and positive")
    cfg = load_deploy_config(args.config)
    transport = RedisTransport.from_config(cfg)
    gateway = MarketGateway(transport, cfg.streams, qmt_provider)
    keepalive = MarketHeartbeatKeepalive(
        gateway.beat, max_keepalive_s=args.keepalive_timeout,
    )
    keepalive.start()
    try:
        log.info("market_gateway.started")
        next_overview = 0.0
        next_schedule = 0.0
        active_until = 0.0
        next_limit_check_retry = 0.0
        heartbeat = HeartbeatCadence()
        limit_check_done = False
        calendar = TradingSessionCache(args.calendar_refresh_interval)
        while True:
            wall = datetime.now()
            monotonic = time.monotonic()
            sessions = calendar.sessions
            try:
                if calendar.day != wall.date():
                    limit_check_done = False
                    next_limit_check_retry = 0.0
                sessions = calendar.refresh_if_due(wall, monotonic, qmt_trading_sessions)
            except Exception as exc:
                log.error("market_gateway.calendar_error", error=str(exc))

            phase = trading_phase(wall, set(sessions) if sessions else None)
            policy = heartbeat_policy("market", phase, active=monotonic < active_until)
            try:
                if heartbeat.due(monotonic, policy.expected_interval_s):
                    keepalive.publish_idle(
                        expected_interval_s=policy.expected_interval_s,
                        phase=phase,
                    )
            except Exception as exc:
                log.error("market_gateway.heartbeat_error", error=str(exc))

            try:
                handled = gateway.run_once()
                if handled:
                    active_until = monotonic + 30.0
                    # 盘外收到请求后立即宣告活跃，不等低频心跳的下一个截止点，并同步刷新 policy。
                    policy = heartbeat_policy("market", phase, active=True)
                    heartbeat.next_due = 0.0
                    keepalive.publish_idle(
                        expected_interval_s=policy.expected_interval_s,
                        phase=phase,
                    )
                if not limit_check_done and monotonic >= next_limit_check_retry:
                    try:
                        with keepalive.activity(
                            "limit_check",
                            expected_interval_s=policy.expected_interval_s,
                            phase=phase,
                        ):
                            limit_check_done = gateway.check_limits_step(
                                qmt_limit_detail,
                                wall.date(),
                                time_budget_s=args.limit_check_budget,
                                sub_batch=args.limit_check_sub_batch,
                            )
                        if limit_check_done:
                            log.info("market_gateway.limit_check_done")
                    except Exception as exc:
                        # Isolate limit-check failures with retry backoff so schedule/overview/quotes keep flowing (Audit High-1).
                        next_limit_check_retry = time.monotonic() + 5.0
                        log.error("market_gateway.limit_check_error", error=str(exc))
                    # 核对占用了一轮时间片，先把期间到达的报价请求服务掉再做概览：
                    # 决策事件等的就是这些请求（2026-09-21 影子核心因此超时）。
                    gateway.run_once()
                schedule = build_market_schedule(wall, sessions)
                if monotonic >= next_schedule:
                    next_schedule = monotonic + 30.0
                    gateway.publish_schedule(schedule)
                if schedule.is_open and monotonic >= next_overview:
                    next_overview = monotonic + max(5.0, args.overview_interval)
                    published = published_limit_symbols(transport, cfg.streams, wall.date())
                    expected = qmt_market_overview_symbols(published)
                    quotes = qmt_provider(sorted(set(expected) | {
                        "000001.SH", "399001.SZ", "399006.SZ", "000300.SH",
                    }))
                    gateway.publish_latest_quotes(quotes, now=wall)
                    gateway.publish_overview(
                        quotes, now=wall, expected_symbols=expected,
                        universe_source="tushare.stk_limit" if published else "qmt.沪深京A股",
                        universe_session=wall.date() if published else None,
                    )
                    gateway.run_once()
            except Exception as exc:
                log.error("market_gateway.loop_error", error=str(exc))
            time.sleep(max(0.02, args.poll))
    finally:
        keepalive.stop()


if __name__ == "__main__":
    sys.exit(main())
