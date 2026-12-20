"""SimBroker 保守撮合。

不可妥协的正确性原则：订单在**下一次** on_market_data 时以该 bar 的
开盘价成交。绝不允许用提交订单那一刻的 bar 数据成交——那是回测虚高的
第二大原因（第一是未来函数，已由数据层的 as_of 契约堵死）。

撮合只产生 Fill，不修改账户：账户由引擎负责应用，职责分离。
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from math import isfinite
from datetime import datetime, time

import structlog

from qsys.backtest.broker import Broker
from qsys.backtest.fees import FeeModel
from qsys.backtest.slippage import SlippageModel
from qsys.core.constraints import ConstraintContext, ConstraintPipeline
from qsys.core.events import MarketSnapshot, Reject
from qsys.core.portfolio import Portfolio
from qsys.core.trading import Fill, Order, OrderIntent, to_cents
from qsys.core.types import Bar, Symbol

# 按单定价：返回 (成交价, 拒单原因)。成交价为 None 即拒单；整个返回 None
# 表示这一单不归它管，走开盘价 + 通用滑点的默认路径。
Pricer = Callable[[Order, Bar], "tuple[float | None, str] | None"]

log = structlog.get_logger(__name__)

_OPEN_TIME = time(9, 30)

# 日线 volume 的单位是**手**，订单 qty 的单位是**股**。实测 86.5 万根日线，
# 99.88% 满足 low <= amount/(volume*100) <= high，按“股”解释则 0 条命中。
# 早先这里直接拿 volume 当股数比，成交量上限被收紧了 100 倍——小资金撞不到，
# 159.6 万本金对账时一天冒出 155 次 volume_capped 才暴露。
LOT = 100


class SimBroker(Broker):
    def __init__(
        self,
        portfolio: Portfolio,
        pipeline: ConstraintPipeline,
        fees: FeeModel,
        slippage: SlippageModel,
        *,
        volume_cap: float = 0.05,
    ) -> None:
        if not 0 < volume_cap <= 1:
            raise ValueError(f"volume_cap must be in (0, 1]: {volume_cap}")
        self._portfolio = portfolio
        self._pipeline = pipeline
        self._fees = fees
        self._slippage = slippage
        self._volume_cap = volume_cap
        self._pending: list[Order] = []
        self._fills: list[Fill] = []
        self._rejects: list[Reject] = []

    def submit(self, order: Order) -> None:
        self._pending.append(order)

    def pending(self) -> tuple[Order, ...]:
        return tuple(self._pending)

    def cancel_all(self) -> None:
        self._pending.clear()

    def poll_fills(self) -> tuple[Fill, ...]:
        drained = tuple(self._fills)
        self._fills.clear()
        return drained

    def poll_rejects(self) -> tuple[Reject, ...]:
        drained = tuple(self._rejects)
        self._rejects.clear()
        return drained

    def on_market_data(
        self, snapshot: MarketSnapshot, at: datetime | None = None,
        *, pricer: Pricer | None = None, consumed: dict[Symbol, int] | None = None,
    ) -> None:
        """撮合排队中的订单。

        `at` 只影响回报与拒单的时间戳；不给则按当日开盘时刻，
        与日频回测原来的行为一致。`pricer` 只替换成交价的来源（竞价入场口径），
        约束、成交量上限与费用仍走同一条路径。
        """
        at = at if at is not None else datetime.combine(snapshot.session, _OPEN_TIME)
        queued, self._pending = self._pending, []
        if not queued:
            return
        # 同一批次内逐笔结算，真实组合仍由引擎在回调前逐笔记账。
        available = deepcopy(self._portfolio)
        # 单根窗口共享额度；累计报价由引擎传入当日已成交股数。
        used = {} if consumed is None else consumed
        for order in queued:
            self._match(order, snapshot, at, available, used, pricer)

    def _reject(self, order: Order, qty: int, reason: str, at: datetime) -> None:
        self._rejects.append(
            Reject(order.order_id, order.symbol, order.side, qty, reason, at)
        )

    def _match(
        self, order: Order, snapshot: MarketSnapshot, at: datetime,
        available: Portfolio, used: dict[Symbol, int], pricer: Pricer | None = None,
    ) -> None:
        bar = snapshot.bar_of(order.symbol)
        if bar is None:
            self._reject(order, order.qty, "suspended: no bar for this session", at)
            return

        priced = pricer(order, bar) if pricer is not None else None
        if priced is None:
            price = self._slippage.adjust(order.side, bar.open)
        else:
            override, reason = priced
            if override is None:
                self._reject(order, order.qty, reason, at)
                return
            price = override
        limit_up, limit_down = snapshot.limit_of(order.symbol) or (None, None)
        ctx = ConstraintContext(
            portfolio=available,
            reference_price=price,
            limit_up=limit_up,
            limit_down=limit_down,
            board=snapshot.board_of(order.symbol),
            is_suspended=False,
        )
        result = self._pipeline.apply(
            OrderIntent(order.symbol, order.side, order.qty, order.order_type,
                        order.limit_price),
            ctx,
        )
        if result.is_rejected:
            self._reject(order, order.qty, result.binding_reason, at)
            return

        qty = result.allowed_qty
        if qty < order.qty:
            self._reject(order, order.qty - qty, result.binding_reason, at)
        if not isfinite(bar.volume) or bar.volume < 0:
            self._reject(order, qty, "volume cap: missing or invalid visible volume", at)
            return
        if bar.volume == 0:
            self._reject(order, qty, "volume cap: no executable visible volume", at)
            return
        cap = max(0, int(bar.volume * LOT * self._volume_cap) - used.get(order.symbol, 0))
        if qty > cap:
            dropped = qty - cap
            qty = cap
            # 被削减的部分作废并告警，不得静默丢弃
            self._reject(
                order, dropped,
                f"volume cap {self._volume_cap:.0%} of {bar.volume * LOT} shares: "
                f"{dropped} shares dropped",
                at,
            )
            log.warning(
                "sim_broker.volume_capped",
                symbol=str(order.symbol),
                session=str(snapshot.session),
                requested=result.allowed_qty,
                filled=qty,
            )

        # 成交量上限可能把数量削到不足整手，需再过一次约束
        recheck = self._pipeline.apply(
            OrderIntent(order.symbol, order.side, max(qty, 1), order.order_type,
                        order.limit_price),
            ctx,
        )
        if recheck.allowed_qty < qty:
            self._reject(order, qty - recheck.allowed_qty, recheck.binding_reason, at)
            qty = recheck.allowed_qty
        if qty <= 0:
            return

        gross = to_cents(price * qty)
        fee = self._fees.fee_for(order.side, gross, symbol=str(order.symbol))
        fill = Fill(order.order_id, order.symbol, order.side, qty, price, fee, at)
        # 预留比例可能覆盖不了最低佣金，以实际扣款为准。
        if to_cents(available.cash + fill.cash_delta) < 0:
            self._reject(order, qty, "cash: insufficient cash after fees", at)
            return
        available.apply_fill(fill)
        used[order.symbol] = used.get(order.symbol, 0) + qty
        self._fills.append(fill)
