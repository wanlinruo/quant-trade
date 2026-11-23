"""指数分时的只读留存（#675）。

行情网关每 15 秒把市场概览原子写到 ``state:market_overview``，只有当前值。观察器在交易日
09:15–15:05 每 60 秒读一次这个小键，把其中各指数的价格、涨跌幅、成交额连同快照自带的
``published_at`` 存进健康库：

- 快照时刻没变、或快照不是当日会话的，不重复写；读取失败不重试，下一分钟再读（#666 让路）。
- 只存直取值，不插值、不补点；缺采样就是缺口。口径是“按快照采样（约 1 分钟）”，
  不是交易所 1 分钟 K 线。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time

import structlog

from qsys.live.messages import MarketOverviewSnapshot
from qsys.ops.health import HealthStore, IndexSample

log = structlog.get_logger(__name__)

INDEX_INTERVAL_S = 60.0
INDEX_WINDOW = (time(9, 15), time(15, 5))


def index_samples(snapshot: MarketOverviewSnapshot) -> list[IndexSample]:
    return [IndexSample(snapshot_at=snapshot.published_at, symbol=q.symbol, name=q.name, price=q.price,
                        change_pct=q.change_pct, amount=q.amount)
            for q in snapshot.indices]


class MarketIndexWatch:
    """挂在观察器主循环上，按 60 秒节拍采样市场概览快照里的指数。"""

    def __init__(self, store: HealthStore, *, key: str, interval_s: float = INDEX_INTERVAL_S,
                 monotonic: Callable[[], float] | None = None) -> None:
        import time as _time

        self.store, self.key, self.interval_s = store, key, interval_s
        self._mono = monotonic or _time.monotonic
        self._next = 0.0
        self._last_published: datetime | None = None

    def run(self, transport, now: datetime, sessions: set[date] | None) -> int:
        if transport is None or sessions is None or now.date() not in sessions:
            return 0
        if not (INDEX_WINDOW[0] <= now.time() <= INDEX_WINDOW[1]):
            return 0
        mono = self._mono()
        if mono < self._next:
            return 0
        self._next = mono + self.interval_s
        try:
            raw = transport.get_key(self.key)
            if not raw:
                return 0
            snapshot = MarketOverviewSnapshot.model_validate_json(raw)
        except Exception as exc:  # noqa: BLE001 —— 读不到只影响分时，下一分钟再读
            log.info("index_watch.unavailable", error_type=type(exc).__name__)
            return 0
        if snapshot.session != now.date() or snapshot.published_at == self._last_published:
            return 0
        written = self.store.record_index_samples(index_samples(snapshot), now=now)
        self._last_published = snapshot.published_at
        return written
