"""滑点模型。

买入向上、卖出向下——滑点永远对你不利。
五期会加入基于实盘对账校准的经验模型。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_UP, localcontext

from qsys.core.trading import Side, to_cents

_MIN_PRICE = 0.01
_PRICE_CONTEXT = Context(
    prec=34, rounding=ROUND_HALF_UP, Emin=-999999, Emax=999999, capitals=1, clamp=0,
    flags=[], traps=[InvalidOperation, DivisionByZero, Overflow],
)


def fixed_rate(jq_compat: bool) -> float:
    return 0.00123 if jq_compat else 0.0005


class SlippageModel(ABC):
    @abstractmethod
    def adjust(self, side: Side, price: float) -> float:
        """返回考虑滑点后的成交价。"""


class NoSlippage(SlippageModel):
    def adjust(self, side: Side, price: float) -> float:
        return price


class FixedRateSlippage(SlippageModel):
    def __init__(self, rate: float) -> None:
        if rate < 0:
            raise ValueError(f"rate must be >= 0: {rate}")
        self._rate = rate

    def adjust(self, side: Side, price: float) -> float:
        factor = 1.0 + self._rate if side is Side.BUY else 1.0 - self._rate
        return max(_MIN_PRICE, to_cents(price * factor))


class DecimalRateSlippage(SlippageModel):
    """工作台新版固定比例滑点。乘法前转十进制，半分边界只舍入一次。"""

    VERSION = "fixed-rate-decimal-v2"

    def __init__(self, rate: float) -> None:
        self.rate = Decimal(str(rate))
        if not self.rate.is_finite() or self.rate < 0:
            raise ValueError(f"invalid slippage rate: {rate}")

    def adjust(self, side: Side, price: float) -> float:
        # 策略可能更改进程的 decimal 上下文，不能影响撮合结果。
        with localcontext(_PRICE_CONTEXT):
            factor = 1 + self.rate if side is Side.BUY else 1 - self.rate
            shifted = Decimal(str(price)) * factor
            return max(_MIN_PRICE, float(shifted.quantize(Decimal("0.01"))))

    def identity(self) -> dict:
        return {"slippage_version": self.VERSION, "slippage_rate": float(self.rate)}


class FixedTickSlippage(SlippageModel):
    def __init__(self, ticks: int, tick_size: float = 0.01) -> None:
        if ticks < 0:
            raise ValueError(f"ticks must be >= 0: {ticks}")
        self._offset = ticks * tick_size

    def adjust(self, side: Side, price: float) -> float:
        shifted = price + self._offset if side is Side.BUY else price - self._offset
        return max(_MIN_PRICE, to_cents(shifted))
