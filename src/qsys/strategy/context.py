"""策略运行时上下文。

显式注入，不使用全局变量——换来两项实在的收益：策略可单元测试
（注入假 ctx，断言它下了什么单，无需跑回测），多策略并行不互相污染状态。

Context 只暴露 DataFeed，策略永远拿不到 WarehouseQuery——
数据访问的 as_of 由 BoundFeed 强制绑定到 ctx.now。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

import polars as pl
import structlog

from qsys.core.portfolio import Portfolio, Position
from qsys.core.trading import to_cents
from qsys.core.types import Symbol
from qsys.data.feed import Adjustment, DataFeed
from qsys.data.market_feed import BoundMarket, MarketFeed
from qsys.ops.strategy_log import RunReport
from qsys.strategy.schedule import Schedule


class BoundFeed:
    """把 as_of 钉死在构造时刻的数据视图。

    策略不能自己指定 as_of——那等于绕过 PIT 契约。
    """

    def __init__(self, feed: DataFeed, as_of: datetime) -> None:
        self._feed = feed
        self._as_of = as_of

    def get(
        self,
        symbols: Sequence[str],
        start: date,
        end: date,
        adjustment: Adjustment = Adjustment.NONE,
    ) -> pl.DataFrame:
        return self._feed.get(
            symbols, start, end, as_of=self._as_of, adjustment=adjustment
        )


@dataclass(frozen=True, slots=True)
class PortfolioView:
    """只读账户视图，每次回调前重建。"""

    cash: float
    total_value: float
    _positions: Mapping[Symbol, Position]

    @classmethod
    def of(cls, portfolio: Portfolio, prices: Mapping[Symbol, float]) -> PortfolioView:
        market = 0.0
        for symbol, held in portfolio.positions.items():
            market += held.total_qty * prices.get(symbol, 0.0)
        return cls(
            cash=portfolio.cash,
            total_value=to_cents(portfolio.cash + market),
            _positions={s: replace(p) for s, p in portfolio.positions.items()},
        )

    def position(self, symbol: Symbol) -> Position:
        held = self._positions.get(symbol)
        return replace(held) if held is not None else Position(symbol)

    @property
    def symbols(self) -> frozenset[Symbol]:
        return frozenset(self._positions)


class Context:
    def __init__(
        self,
        clock,
        feed: DataFeed,
        portfolio: PortfolioView,
        order_api,
        *,
        params: dict[str, Any],
        state: dict[str, Any],
        market: MarketFeed | None = None,
        schedule: Schedule | None = None,
        calendar=None,
        log=None,
        report: RunReport | None = None,
    ) -> None:
        self._clock = clock
        self._feed = feed
        self._portfolio = portfolio
        self._order = order_api
        self._market = market
        # 只有 on_init 那一次的 ctx 带 schedule——调度在别处声明没有意义
        self._schedule = schedule
        # 交易日历：策略状态里没攒到"上一交易日"时用它查。由运行时注入，
        # 这样已存档的策略源码（模拟账户的快照）不改也能用上。
        self._calendar = calendar
        self.params = params
        self.state = state
        self.log = log if log is not None else structlog.get_logger("strategy")
        self._report = report if report is not None else RunReport()

    @property
    def now(self) -> datetime:
        return self._clock.now

    @property
    def data(self) -> BoundFeed:
        return BoundFeed(self._feed, self.now)

    @property
    def portfolio(self) -> PortfolioView:
        return self._portfolio

    @property
    def order(self):
        return self._order

    def report(
        self,
        candidates: int | None = None,
        passed: int | None = None,
        reasons: Mapping[str, int] | None = None,
        note: str | None = None,
        routed: int | None = None,
        details: list[Mapping[str, Any]] | None = None,
    ) -> None:
        """上报事件筛选漏斗（池子 → 入档 → 闸门通过）和无动作原因。"""
        self._report.report(
            candidates=candidates, passed=passed, reasons=reasons, note=note,
            routed=routed,
            details=details,
        )

    @property
    def schedule(self) -> Schedule:
        """声明调度。**只在 `on_init` 里可用**——之后再声明也不会生效，
        与其静默无效，不如直接报错。"""
        if self._schedule is None:
            raise RuntimeError("ctx.schedule 只在 on_init 里可用")
        return self._schedule

    @property
    def calendar(self):
        """交易日历；运行时没注入时为 None，策略要自己容错。"""
        return self._calendar

    @property
    def market(self) -> BoundMarket:
        """派生数据（涨跌停标记、生态因子、估值、竞价）的 PIT 视图。

        与 `data` 一样，as_of 由框架绑定到 ctx.now——策略不能自己指定。
        """
        if self._market is None:
            raise RuntimeError("此 Context 未接入 MarketFeed")
        return self._market.bind(self.now)
