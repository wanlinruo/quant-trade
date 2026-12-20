"""派生数据的 PIT 访问契约。

日线 bar 的可见时刻是收盘，而 `daily_flags` / `market_regime` /
`valuation_snapshot` 描述的也是收盘后事实，因此适用同一条规则。

**唯一的例外是当日开盘价**：`open` 在 09:25 集合竞价撮合后就已确定，与同一根 bar 的
high/low/close 可见时刻不同。策略判低开/高开正是用它。为此单开一个
`session_open()`，**只返回 open**——把整根 bar 放出来就成了绕过 PIT 的后门。

竞价量取自分钟线 09:30 那根（实测 QMT 把开盘集合竞价单独成根，四价相等）。
分钟线只覆盖最近约一年，取不到时**返回空而不是 0**：返回 0 会让
「竞价量不足」的判定静默通过，调用方分不清「没数据」和「量真的不够」。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time

import polars as pl

from qsys.core.calendar import TradingCalendar, last_closed_session
from qsys.data.cutover import CutoverConfig, CutoverMarketData
from qsys.data.query import WarehouseQuery

# QMT 的开盘集合竞价 bar 以 09:30 标注（收盘时刻约定）
AUCTION_AT = time(9, 30)

# 集合竞价撮合结果（开盘价、竞价量）的可见时刻。09:25:00 撮合，QMT 快照在
# 09:25:04 前给出撮合价与撮合量：2026-08-17..09-21 的 1,397/1,399 个标的日，
# 撮合价与日线开盘价、撮合量与 09:30 竞价 bar 均 100% 一致
# （docs/reference/auction-order-timing-study.md 第 5 节）。
AUCTION_RESULT_VISIBLE_AT = time(9, 25, 5)


@dataclass(frozen=True, slots=True)
class IntradayQuote:
    price: float  # 该时刻的最新价
    volume: int  # 截至该时刻的累计成交量（手）


class BoundMarket:
    """as_of 钉死的派生数据视图。策略拿不到别的 as_of。"""

    def __init__(
        self, query: WarehouseQuery, calendar: TradingCalendar, as_of: datetime,
        market_data: CutoverMarketData,
    ) -> None:
        self._query = query
        self._calendar = calendar
        self._as_of = as_of
        self._market_data = market_data

    def _clip(self, start: date, end: date) -> tuple[date, date] | None:
        through = last_closed_session(self._calendar, self._as_of)
        if through is None:
            return None
        effective = min(end, through)
        return None if effective < start else (start, effective)

    def flags(self, symbols: Sequence[str], start: date, end: date) -> pl.DataFrame:
        window = self._clip(start, end)
        if window is None:
            return self._market_data.daily_flags(start, start).clear()
        return self._market_data.daily_flags(*window).filter(
            pl.col("symbol").is_in(list(symbols))
        )

    def regime(self, start: date, end: date) -> pl.DataFrame:
        window = self._clip(start, end)
        if window is None:
            return self._market_data.market_regime(start, start).clear()
        return self._market_data.market_regime(*window)

    def valuation(self, symbols: Sequence[str], start: date, end: date) -> pl.DataFrame:
        window = self._clip(start, end)
        if window is None:
            return self._market_data.valuation(start, start).clear()
        return self._market_data.valuation(*window).filter(
            pl.col("symbol").is_in(list(symbols))
        )

    def _open_is_visible(self, day: date) -> bool:
        return self._as_of >= datetime.combine(day, AUCTION_RESULT_VISIBLE_AT)

    def session_open(self, symbols: Sequence[str], day: date) -> dict[str, float]:
        """当日开盘价，09:25:05 起可见。**只返回 open。**"""
        if not self._open_is_visible(day):
            return {}
        bars = self._market_data.daily_bars(list(symbols), day, day)
        if bars.height == 0:
            return {}
        return dict(zip(bars["symbol"].to_list(), bars["open"].to_list()))

    def intraday(
        self, symbols: Sequence[str], day: date, at: time, *, execution: bool = False
    ) -> dict[str, IntradayQuote]:
        """某时刻的最新价与截至该时刻的累计成交量。

        取不晚于 `at` 的最后一根分钟线。累计量用于成交量上限——拿全日量
        会让盘中撮合放行超出当时实际可成交的数量，是回测乐观的常见来源。

        **超过 as_of 的时刻一律拿不到**：在 11:25 问 14:50 的价是未来函数。
        """
        moment = datetime.combine(day, at)
        if moment > self._as_of:
            return {}
        bars = self._market_data.intraday_bars(list(symbols), day).filter(
            pl.col("visible_at") <= moment
        )
        if bars.height == 0:
            return {}
        if execution:
            if bars.filter(
                pl.col("volume").is_null() | ~pl.col("volume").is_finite() | (pl.col("volume") < 0)
            ).height:
                raise ValueError(f"{moment} 检查点成交量缺失或非法")
            # 聚宽首根混合竞价与连续量。检查点保留可见报价，不计这根的量。
            bars = bars.with_columns(
                pl.when((pl.col("source") == "joinquant") & (pl.col("dt").dt.time() == time(9, 31)))
                .then(0.).otherwise(pl.col("volume")).alias("volume")
            )
        latest = (
            bars.sort(["symbol", "dt"])
            .group_by("symbol", maintain_order=True)
            .agg(
                pl.col("close").last().alias("price"),
                pl.col("volume").sum().alias("volume"),
            )
            .filter(pl.col("price").is_finite() & (pl.col("price") > 0))
        )
        return {
            row["symbol"]: IntradayQuote(float(row["price"]), int(row["volume"]))
            for row in latest.iter_rows(named=True)
        }

    def limit_up_price(self, symbols: Sequence[str], day: date) -> dict[str, float]:
        """当日涨停价，09:25:05 起可见（与开盘价同一时刻）。

        涨停价在盘前由 Tushare ``stk_limit`` 直取，因此不该像 high/low/close
        那样锁到当日收盘。迁移期仅对未回填日期读取旧派生表。
        """
        if not self._open_is_visible(day):
            return {}
        hit = self._market_data.price_limits(list(symbols), day, day)
        # 同一模式内兼容早期旧派生字段；canonical 模式不会回退旧表。
        if hit.height == 0:
            hit = self._market_data.daily_flags(day, day).filter(
                pl.col("symbol").is_in(list(symbols))
            )
        hit = hit.filter(pl.col("limit_up").is_not_null())
        return dict(zip(hit["symbol"].to_list(), hit["limit_up"].to_list()))

    def suspended_symbols(self, symbols: Sequence[str], day: date) -> set[str]:
        """当日开盘后可见的直取停牌集合。"""
        if not self._open_is_visible(day):
            return set()
        return self._market_data.suspended_symbols(list(symbols), day)

    def security_eligibility(
        self, symbols: Sequence[str], day: date
    ) -> dict[str, tuple[bool, bool]]:
        """当日盘前可知的 ``(is_st, is_delisting)`` 状态。

        只在竞价结果可见后开放，而且只投影盘前证券状态；停牌继续走保留
        ``suspend_timing`` 的 :meth:`suspended_symbols`，避免把盘中临停误当全天
        不可交易。缺行由调用方 fail closed，不能把未知状态解释为普通股票。
        """
        if not self._open_is_visible(day):
            return {}
        rows = self._query.security_status_daily(list(symbols), day, day).select(
            "symbol", "is_st", "is_delisting"
        )
        return {
            row["symbol"]: (bool(row["is_st"]), bool(row["is_delisting"]))
            for row in rows.iter_rows(named=True)
            if row["is_st"] is not None and row["is_delisting"] is not None
        }

    def opening_volume(self, symbols: Sequence[str], day: date) -> dict[str, int]:
        """回测开盘撮合量（手）。ETF 只补受管 QMT 表中的同刻记录。"""
        moment = datetime.combine(day, AUCTION_AT)
        if moment > self._as_of:
            return {}
        out = self.auction_volume(symbols, day)
        missing = [s for s in symbols if s not in out]
        if missing:
            etf = self._query.etf_minute_bars(missing, moment, moment)
            if etf["symbol"].is_duplicated().any():
                raise ValueError(f"{day} ETF 竞价量重复")
            out.update(zip(etf["symbol"].to_list(), etf["volume"].to_list()))
        return out

    def auction_volume(self, symbols: Sequence[str], day: date) -> dict[str, int]:
        """集合竞价成交量，取自分钟线 09:30 那根。取不到返回空。"""
        if not self._open_is_visible(day):
            return {}
        moment = datetime.combine(day, AUCTION_AT)
        # 竞价量独立取 QMT 集合撮合结果。paid 的 09:30 是首根连续竞价。
        bars = self._query.minute_bars(list(symbols), moment, moment)
        if bars["symbol"].is_duplicated().any():
            raise ValueError(f"{day} QMT 竞价量重复")
        out = dict(zip(bars["symbol"].to_list(), bars["volume"].to_list()))
        rest = [symbol for symbol in symbols if symbol not in out]
        if rest:
            ticks = self._query.auction_ticks(rest, day, day).filter(
                (pl.col("volume") > 0)
                & (pl.col("ts") >= datetime.combine(day, time(9, 25)))
                & (pl.col("ts") <= datetime.combine(day, AUCTION_RESULT_VISIBLE_AT))
            )
            if ticks.height:
                first = ticks.sort("ts").group_by("symbol", maintain_order=True).first()
                out.update(zip(first["symbol"].to_list(), first["volume"].to_list()))
        return out


class MarketFeed:
    def __init__(
        self, query: WarehouseQuery, calendar: TradingCalendar,
        market_data: CutoverMarketData | None = None,
    ) -> None:
        self._query = query
        self._calendar = calendar
        self._market_data = market_data or CutoverMarketData(
            query, CutoverConfig.from_env()
        )

    def bind(self, as_of: datetime) -> BoundMarket:
        return BoundMarket(
            self._query, self._calendar, as_of, self._market_data
        )
