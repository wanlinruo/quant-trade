"""实盘盘前、盘后只读现金预警。只向运维发送通知，不参与交易判定。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time
from math import isfinite
from pathlib import Path
import sqlite3
from threading import Lock, Thread, Timer

import structlog

from qsys.live.messages import AccountSnapshot, Heartbeat
from qsys.live.reconcile import LIVE_CASH_TOLERANCE, comparable_cash
from qsys.live.state_binding import state_path
from qsys.ops.alert_events import AlertEvent, now_shanghai
from qsys.ops.alerts import AlertBus
from qsys.ops.health import _local

log = structlog.get_logger(__name__)

DIFFERENCE = "observer.cash.difference"
UNAVAILABLE = "observer.cash.unavailable"


def _window(now: datetime) -> str | None:
    local = _local(now)
    if time(8, 30) <= local.time() < time(9, 15):
        return f"{local.date()}-am"
    if time(16) <= local.time() < time(20, 31):
        return f"{local.date()}-pm"
    return None


def _ledger_cash(path: Path) -> float | None:
    # 仅在生产者维护读辅助文件时读取，冷库不创建 sidecar，不忽略 WAL。
    target = state_path(path).resolve()
    if not all(Path(str(target) + suffix).is_file() for suffix in ("", "-wal", "-shm")):
        return None
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        db.execute("PRAGMA query_only=ON")
        # 单条 SELECT 的账本和未终结委托来自同一快照。
        row = db.execute("""
            SELECT cash FROM live_state WHERE id=1 AND NOT EXISTS (
                SELECT 1 FROM live_orders WHERE remaining_qty>0
                AND status NOT IN ('filled','cancelled','rejected','terminal')
            )
        """).fetchone()
    return row[0] if row and type(row[0]) in (int, float) and isfinite(row[0]) else None


@dataclass(frozen=True)
class Sample:
    at: datetime
    delta: float


def _sample(transport, path, account_key, heartbeat_prefix, clock) -> Sample | None:
    if transport is None:
        return None
    beat = Heartbeat.model_validate_json(
        transport.get_key(f"{heartbeat_prefix}:agent"), strict=True)
    if beat.source != "agent" or beat.trading_mode != "live" or beat.account_protected is not True:
        return None
    account = AccountSnapshot.model_validate_json(transport.get_key(account_key), strict=True)
    if ("frozen_cash" not in account.model_fields_set or account.active_order_count != 0
            or account.frozen_cash < 0 or not isfinite(account.market_value)
            or (account.total_asset is not None and not isfinite(account.total_asset))
            or any(p.market_value is not None and not isfinite(p.market_value)
                   for p in account.positions.values())):
        return None
    cash, _ = comparable_cash(account)
    if cash is None:
        return None
    local = _ledger_cash(path)
    now = _local(clock())
    at = _local(account.at)
    if (local is None or not isfinite(cash - local)
            or not -1 <= (now - at).total_seconds() <= 5
            or not -1 <= (now - _local(beat.at)).total_seconds() <= 10):
        return None
    return Sample(at, cash - local)


def _sent_to_ops(event: AlertEvent) -> bool:
    # health_observer_cli.ops_sinks 固定是日志 + 可选 webhook。
    # 两个 sink 均完成才用于跨重启去重，不能证明群成员已经看到消息。
    return event.delivered == 2 and not event.failed


class CashWatch:
    def __init__(self, alerts: AlertBus, path: Path, account_key: str, heartbeat_prefix: str,
                 *, clock=now_shanghai):
        self.alerts = alerts
        self.path = path
        self.account_key = account_key
        self.heartbeat_prefix = heartbeat_prefix
        self.clock = clock
        self._worker: Thread | None = None
        self._timeout_notice: Thread | None = None
        self._last_valid: tuple[str, int] | None = None
        self._misses = 0
        self._notice_lock = Lock()
        self._last_slot: tuple[str, int] | None = None
        self._previous: tuple[str, int, Sample] | None = None
        self._sent: set[tuple[str, str]] = set()
        self._last_attempt: dict[str, datetime] = {}

    def restore(self, events: list[AlertEvent]) -> None:
        for event in events:
            if (event.source == "health-observer" and event.key in (DIFFERENCE, UNAVAILABLE)
                    and event.subject == _window(event.occurred_at) and _sent_to_ops(event)):
                self._sent.add((event.subject, event.key))

    def run(self, transport, now: datetime, sessions: set[date] | None) -> None:
        """只在主循环中调度。上一次尚未退出时跳过，绝不排队或等待。"""
        local = _local(now)
        window = _window(local)
        if not window or (sessions is not None and local.date() not in sessions):
            return
        minute = local.hour * 60 + local.minute
        slot = (window, minute)
        if self._last_slot == slot:
            return
        # 独立于采样线程统计连续未按时完成的分钟，不能让卡住的读取掩盖盲区。
        if self._last_slot and self._last_slot[0] == window and minute > self._last_slot[1]:
            # 主循环漏调度的分钟同样缺证，前一个有效快照只能覆盖其所在分钟。
            gap = minute - self._last_slot[1]
            self._misses = gap - 1 if self._last_valid == self._last_slot else self._misses + gap
        else:
            self._misses = 0
        self._last_slot = slot
        busy = self._worker is not None and self._worker.is_alive()
        # 最后一分钟没有下一轮调度。若上一分钟已缺证，提前设置有界超时检查。
        final_slot = minute in (9 * 60 + 14, 20 * 60 + 30)
        if ((self._misses >= 2 or (self._misses > 0 and final_slot))
                and (window, UNAVAILABLE) not in self._sent
                and not (self._timeout_notice and self._timeout_notice.is_alive())):
            remaining = 60 - local.second - local.microsecond / 1_000_000
            delay = 0 if self._misses >= 2 or busy else min(5, remaining * 0.9)
            check_slot = slot if self._misses < 2 else (window, minute - 1)
            self._timeout_notice = Timer(delay, self._missing, args=(check_slot,))
            self._timeout_notice.daemon = True
            try:
                self._timeout_notice.start()
            except RuntimeError:
                log.warning("cash_watch.timeout_notice_start_failed")
        if busy:
            return
        if sessions is None:
            transport = None  # 日历未知时不查询账户，也不能当成休市。
        self._worker = Thread(target=self._check, args=(transport, window, minute, self._misses),
                              name="cash-watch", daemon=True)
        try:
            self._worker.start()
        except RuntimeError:
            log.warning("cash_watch.start_failed")

    def _missing(self, slot: tuple[str, int]) -> None:
        if self._last_valid != slot:
            self._notify(slot[0], UNAVAILABLE,
                         "连续两次无法核对资金。请检查交易日历、执行端心跳、账户快照、在途委托及实盘账本。")

    def _check(self, transport, window: str, minute: int, misses: int) -> None:
        try:
            sample = _sample(transport, self.path, self.account_key, self.heartbeat_prefix, self.clock)
        except Exception as exc:
            # 验证错误可能携带原始账户 JSON，禁止记录异常正文。
            log.warning("cash_watch.read_failed", error_type=type(exc).__name__)
            sample = None
        previous = self._previous
        self._previous = None
        now = _local(self.clock())
        if _window(now) != window or now.hour * 60 + now.minute != minute:
            return
        if sample is None:
            if misses:
                self._missing((window, minute))
            return
        self._previous = (window, minute, sample)
        self._last_valid = (window, minute)
        if previous is None or previous[:2] != (window, minute - 1):
            return
        last = previous[2]
        if (sample.at > last.at
                and min(abs(sample.delta), abs(last.delta)) > LIVE_CASH_TOLERANCE
                and round(sample.delta, 2) == round(last.delta, 2)):
            key = DIFFERENCE
            direction = "多" if sample.delta > 0 else "少"
            detail = (f"快照 {sample.at:%Y-%m-%d %H:%M:%S}，券商可比资金比本地账本"
                      f"{direction} {abs(sample.delta):,.2f} 元，连续两次超过 "
                      f"{LIVE_CASH_TOLERANCE:g} 元容差。请在开盘前核对券商资金流水。")
        else:
            return
        self._notify(window, key, detail)

    def _notify(self, window: str, key: str, detail: str) -> None:
        now = _local(self.clock())
        with self._notice_lock:
            if _window(now) != window or (window, key) in self._sent:
                return
            attempted = self._last_attempt.get(key)
            if attempted and 0 <= (now - attempted).total_seconds() < 300:
                return
            self._last_attempt[key] = now
        try:
            event = self.alerts.emit(key, subject=window, detail=detail)
        except Exception as exc:
            log.warning("cash_watch.alert_failed", error_type=type(exc).__name__)
            return
        if _sent_to_ops(event):
            with self._notice_lock:
                self._sent = {item for item in self._sent if item[0] == window}
                self._sent.add((window, key))
        else:
            log.warning("cash_watch.ops_delivery_unconfirmed", key=key)
