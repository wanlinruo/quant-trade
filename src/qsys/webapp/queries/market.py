"""市场总览查询（设计文档 §8.8、§10）。

- 行情快照、交易时段、涨跌停核对来自 Redis，共用一个 15 秒单飞缓存（不快于发布间隔，#666）；
  某部分读取失败只把该部分置空并记入 errors，不回显异常；失败结果同样缓存 15 秒（退避）。
- 近 60 日市场情绪来自仓库（收盘后派生），300 秒缓存；按日期升序，逐行保留全部列与 null。
- 快照是否过期按读取时刻计算。
- 名录拆分（#460）：名录读不到或为空时不拆分——空名录不能当成“全部不在名录”。
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

import polars as pl

from qsys.data import schema
from qsys.live.messages import MarketOverviewSnapshot
from qsys.live.messages import MarketSchedule as ScheduleMessage
from qsys.webapp.cache import SingleFlightCache
from qsys.webapp.contracts.market import (
    LimitCheck,
    LimitCheckSample,
    LimitPair,
    LiveMarket,
    MarketOverview,
    MarketSchedule,
    MarketSnapshot,
    RegimeDay,
)

LIVE_TTL_SECONDS = 15.0
REGIME_TTL_SECONDS = 300.0
REGIME_DAYS = 60
STALE_SECONDS = 45.0
READ_FAILED = "读取失败"
NO_DISTRIBUTION = "行情快照没有涨跌幅分布（行情网关未升级，#675）；不由涨跌家数反推"


def compute_limit_up_rates(snap: MarketOverviewSnapshot | MarketSnapshot) -> tuple[float | None, float | None]:
    """统一计算（封板率, 触板未封率），供市场总览与今日运行共用（#850）。

    不变量（fail-closed）：
    - 触板数、封板涨停数、触板未封数均须为非负整数；
    - 零触板（touched == 0）时分母为 0，两者均返回 None（不可算），绝不返回 1.0 或 0.0；
    - 封板率 = limit_up_count / touched_limit_up_count，绝不以 1 - broken_board_rate 反推，
      避免把盘口缺失（limit_up_unknown_count）计入封板分子；
    - 若计数违反 0 <= limit_up <= touched、0 <= broken <= touched 或 limit_up + broken > touched，
      视为异常快照，两者均返回 None，不钳制为假百分比。
    """
    touched = snap.touched_limit_up_count
    limit_up = snap.limit_up_count
    broken = snap.broken_board_count
    if touched <= 0 or limit_up < 0 or broken < 0:
        return None, None
    if limit_up > touched or broken > touched or limit_up + broken > touched:
        return None, None
    return limit_up / touched, broken / touched


class Transport(Protocol):
    def get_key(self, key: str) -> str | None: ...


def _pair(value: Any) -> LimitPair | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    return LimitPair(up=value[0], down=value[1])


def _sample(item: dict) -> LimitCheckSample:
    return LimitCheckSample(symbol=item["symbol"], tushare=_pair(item.get("tushare")),
                            qmt=_pair(item.get("qmt")))


class MarketQuery:
    def __init__(self, transport: Transport | None, *,
                 regime_source: Callable[[], pl.DataFrame],
                 roster_source: Callable[[], frozenset[str] | set[str] | None],
                 snapshot_key: str = "state:market_overview",
                 schedule_key: str = "state:market_schedule",
                 limit_check_prefix: str = "state:price_limits_check",
                 stale_seconds: float = STALE_SECONDS,
                 now: Callable[[], datetime] = datetime.now,
                 clock: Callable[[], float] = time.monotonic,
                 health=None) -> None:
        self._t = transport
        self._health = health   # HealthStoreReader：指数分时（#675）
        self._regime_source, self._roster_source = regime_source, roster_source
        self._snapshot_key, self._schedule_key = snapshot_key, schedule_key
        self._limit_prefix, self._stale = limit_check_prefix, stale_seconds
        self._now = now
        self._live = SingleFlightCache(self._read_live, LIVE_TTL_SECONDS, clock=clock)
        self._regime = SingleFlightCache(self._read_regime, REGIME_TTL_SECONDS, clock=clock)

    @classmethod
    def from_warehouse(cls, transport: Transport | None, warehouse, **kw) -> MarketQuery:
        from qsys.data.cutover import CutoverConfig, CutoverMarketData
        from qsys.data.query import WarehouseQuery

        query = WarehouseQuery(warehouse)
        facade = CutoverMarketData(query, CutoverConfig.from_env())
        return cls(transport, regime_source=facade.market_regime,
                   roster_source=lambda: frozenset(query.instruments()["symbol"].to_list()), **kw)

    # ---- Redis 部分（15 秒单飞缓存） ----
    def _read_live(self) -> dict[str, Any]:
        out: dict[str, Any] = {"snapshot": None, "available": False, "schedule": None,
                               "limit_check": None, "errors": {}}
        if self._t is None:
            return out
        try:
            raw = self._t.get_key(self._snapshot_key)
            if raw is not None:
                try:
                    out["snapshot"] = MarketOverviewSnapshot.model_validate_json(raw)
                    out["available"] = True
                except ValueError:
                    pass  # 快照格式不符：按“不可用”展示，与发布中断同样处理
        except Exception:
            out["errors"]["live"] = READ_FAILED
        try:
            raw = self._t.get_key(self._schedule_key)
            out["schedule"] = ScheduleMessage.model_validate_json(raw) if raw else None
        except Exception:
            out["errors"]["schedule"] = READ_FAILED
        try:
            raw = self._t.get_key(f"{self._limit_prefix}:{self._now():%Y%m%d}")
            out["limit_check"] = self._limit_check(json.loads(raw)) if raw else None
        except Exception:
            out["errors"]["limit_check"] = READ_FAILED
        return out

    def _limit_check(self, report: dict) -> LimitCheck:
        samples = report.get("missing_samples") or []
        in_roster = outside = complete = None
        if samples:
            try:
                roster = self._roster_source()
            except Exception:
                roster = None
            if roster:
                symbols = [item["symbol"] for item in samples]
                in_roster = [s for s in symbols if s in roster]
                outside = [s for s in symbols if s not in roster]
                complete = len(symbols) == report.get("missing_in_qmt")
        checked_at = report.get("checked_at")
        return LimitCheck(
            session=report["session"], checked_at=datetime.fromisoformat(checked_at) if checked_at else None,
            checked=report["checked"], mismatched=report["mismatched"],
            unbounded_equivalent=report.get("unbounded_equivalent", 0),
            missing_in_qmt=report.get("missing_in_qmt", 0),
            samples=[_sample(i) for i in report.get("samples") or []],
            missing_samples=[_sample(i) for i in samples],
            missing_in_roster=in_roster, missing_outside_roster=outside,
            missing_split_complete=complete)

    # ---- 仓库部分（300 秒缓存） ----
    def _read_regime(self) -> list[RegimeDay]:
        frame = self._regime_source()
        if frame.height == 0:
            return []
        rows = frame.sort("dt").tail(REGIME_DAYS).to_dicts()
        names = schema.MARKET_REGIME.names
        return [RegimeDay(**{c: (None if isinstance(r.get(c), float) and math.isnan(r[c]) else r.get(c))
                             for c in names}) for r in rows]

    # ---- 对外 ----
    def schedule(self) -> MarketSchedule | None:
        s = self._live.get()["schedule"]
        return None if s is None else MarketSchedule(
            checked_at=s.checked_at, is_trading_day=s.is_trading_day,
            is_open=s.is_open, next_open_at=s.next_open_at)

    def overview(self) -> MarketOverview:
        parts = self._live.get()
        errors = dict(parts["errors"])
        snap: MarketOverviewSnapshot | None = parts["snapshot"]
        if "live" in errors:
            live = None
        else:
            stale = True if snap is None else (self._now() - snap.published_at).total_seconds() > self._stale
            if snap is None:
                snap_out = None
            else:
                seal_rate, broken_rate = compute_limit_up_rates(snap)
                snap_out = MarketSnapshot.model_validate(
                    snap.model_dump(exclude={"coverage"}) | {
                        "broken_board_rate": broken_rate,
                        "seal_rate": seal_rate,
                        "coverage": None if snap.coverage is None else
                        snap.coverage.model_dump(exclude={"universe_sha256"}),
                    })
            live = LiveMarket(available=parts["available"], stale=stale, snapshot=snap_out)
        try:
            regime = self._regime.get()
        except Exception:
            regime = None
            errors["regime"] = READ_FAILED
        missing: dict[str, str] = {}
        if live is None or live.snapshot is None:
            missing["return_distribution"] = "没有实时快照"
        elif live.snapshot.return_distribution is None:
            missing["return_distribution"] = NO_DISTRIBUTION
        from qsys.webapp.queries.index_intraday import index_intraday
        day = snap.session if snap is not None else self._now().date()
        intraday, why = index_intraday(self._health, day)
        if intraday is None:
            missing["index_intraday"] = why or "指数分时不可用"
        return MarketOverview(live=live, schedule=self.schedule(), limit_check=parts["limit_check"],
                              regime=regime, index_intraday=intraday, missing=missing, errors=errors)
