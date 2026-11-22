"""急停事件与账户分时的只读留存（#709 B1 / B2）。

只读三道停机闸与券商账户快照的已有来源，不写 Redis、不碰交易判定：
- Redis 停机键（``control:kill``）与 Linux 本地闸文件：写入方原样写下 ``<ISO 时间> <原因>``，
  落闸时刻与原因直取；解除没有写入方时间，只有“观测到解除”的时刻（精度 = 观测周期）。
- Windows 网关只在心跳里上报 ``local_kill_engaged`` 布尔，没有原因与时间。
- 账户快照 ``state:account``：交易日 09:15–15:05 每 60 秒读一次，只留三个金额与快照自带时刻；
  快照时刻未变不重复写。读失败不重试，下一分钟再读（#666：读频率远低于发布频率）。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, datetime, time
from pathlib import Path

import structlog

from qsys.ops.health import AccountSample, HealthStore, KillSourceState

log = structlog.get_logger(__name__)

KILL_KEY = "control:kill"
ACCOUNT_KEY = "state:account"
ACCOUNT_INTERVAL_S = 60.0
ACCOUNT_WINDOW = (time(9, 15), time(15, 5))


def parse_stamp(value: str) -> tuple[str | None, datetime | None]:
    """``<ISO 时间> <原因>`` → (原因, 时间)。不是这个格式时整段当原因、时间为空，不猜。"""
    text = value.strip()
    head, sep, rest = text.partition(" ")
    try:
        at = datetime.fromisoformat(head)
    except ValueError:
        return (text or None), None
    return (rest.strip() or None) if sep else None, at


def read_kill_states(transport, local_path: Path | None, heartbeat_prefix: str) -> list[KillSourceState]:
    """三道闸各一行；读不到的那道记 unknown，不当作 clear。"""
    out: list[KillSourceState] = []
    if transport is None:
        out.append(KillSourceState("redis", "unknown", "Redis 未连接"))
        out.append(KillSourceState("windows_gateway", "unknown", "Redis 未连接"))
    else:
        try:
            raw = transport.get_key(KILL_KEY)
            if raw is None:
                out.append(KillSourceState("redis", "clear"))
            else:
                reason, stamp = parse_stamp(raw.decode() if isinstance(raw, bytes) else str(raw))
                out.append(KillSourceState("redis", "engaged", reason, stamp))
        except Exception as exc:  # noqa: BLE001
            out.append(KillSourceState("redis", "unknown", f"读取失败：{type(exc).__name__}"))
        try:
            raw = transport.get_key(f"{heartbeat_prefix}:agent")
            engaged = json.loads(raw).get("local_kill_engaged") if raw else None
            out.append(KillSourceState(
                "windows_gateway",
                "unknown" if engaged is None else ("engaged" if engaged else "clear"),
                "网关心跳缺失或未上报本地闸" if engaged is None else None))
        except Exception as exc:  # noqa: BLE001
            out.append(KillSourceState("windows_gateway", "unknown", f"读取失败：{type(exc).__name__}"))
    if local_path is None:
        out.append(KillSourceState("linux_local", "unknown", "未配置本地闸路径"))
    else:
        try:
            if local_path.exists():
                reason, stamp = parse_stamp(local_path.read_text(encoding="utf-8"))
                out.append(KillSourceState("linux_local", "engaged", reason, stamp))
            elif local_path.parent.is_dir():
                out.append(KillSourceState("linux_local", "clear"))
            else:
                out.append(KillSourceState("linux_local", "unknown", "本地闸目录不可访问"))
        except OSError as exc:
            out.append(KillSourceState("linux_local", "unknown", f"读取失败：{type(exc).__name__}"))
    return out


def read_account(transport) -> AccountSample | None:
    raw = transport.get_key(ACCOUNT_KEY)
    if not raw:
        return None
    d = json.loads(raw)
    at = datetime.fromisoformat(str(d["at"]))

    def num(key: str) -> float | None:
        v = d.get(key)
        return None if v is None else float(v)

    return AccountSample(snapshot_at=at, cash=num("cash"), market_value=num("market_value"),
                         total_asset=num("total_asset"))


class KillAccountWatch:
    """挂在观察器主循环上：急停每轮比对，账户按 60 秒节拍采样。"""

    def __init__(self, store: HealthStore, *, local_kill: Path | None, heartbeat_prefix: str,
                 account_interval_s: float = ACCOUNT_INTERVAL_S,
                 monotonic: Callable[[], float] | None = None) -> None:
        import time as _time

        self.store, self.local_kill, self.prefix = store, local_kill, heartbeat_prefix
        self.account_interval_s = account_interval_s
        self._mono = monotonic or _time.monotonic
        self._next_account = 0.0
        self._baseline_done = False

    def run(self, transport, now: datetime, sessions: set[date] | None) -> None:
        try:
            states = read_kill_states(transport, self.local_kill, self.prefix)
            written = self.store.record_kill_states(states, now=now, baseline=not self._baseline_done)
            self._baseline_done = True
            for st in written:
                log.info("kill_watch.changed", source=st.source, state=st.state)
        except Exception as exc:  # noqa: BLE001 —— 留存失败不能影响观察器
            log.warning("kill_watch.failed", error_type=type(exc).__name__)
        if transport is None or sessions is None or now.date() not in sessions:
            return
        if not (ACCOUNT_WINDOW[0] <= now.time() <= ACCOUNT_WINDOW[1]):
            return
        mono = self._mono()
        if mono < self._next_account:
            return
        self._next_account = mono + self.account_interval_s
        try:
            sample = read_account(transport)
            if sample is not None:
                self.store.record_account_sample(sample, now=now)
        except Exception as exc:  # noqa: BLE001
            log.info("account_watch.unavailable", error_type=type(exc).__name__)
