"""费用模型。

费率是已知确定的，这块能做到与实盘一模一样。默认值为 A 股常见档位：
佣金万三（最低 5 元）、印花税万五（2023-08-28 起减半，仅卖出）、
过户费十万分之一（双向）。请按自己的实际费率调整。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from qsys.core.trading import Side, to_cents


# 实盘专用账户的券商佣金（维护者 2026-09-23 确认）：成交额万 0.75，不免五，
# 即 max(成交额 × 0.0075%, 5 元)。"qsys 实盘档位"与实盘配置按此计费；
# 在此之前的回测按万三计，其 config.json 的 cost_model 标签可区分。
ACCOUNT_COMMISSION_RATE = 0.000075
ACCOUNT_MIN_COMMISSION = 5.0
REPO_FEE_RATE = 0.00001  # 1 天期国债逆回购手续费：十万分之一

_SH_ETF_PREFIXES = ("51", "56", "58")
_SZ_ETF_PREFIXES = ("15",)
_REPO_SYMBOLS = frozenset({"204001.SH", "131810.SZ"})


def is_etf_symbol(symbol: str | None) -> bool:
    """判断是否为场内免印花税 ETF（沪市 51/56/58、深市 15）。"""
    if not symbol:
        return False
    code, _, exchange = str(symbol).upper().partition(".")
    if exchange == "SH":
        return code.startswith(_SH_ETF_PREFIXES)
    if exchange == "SZ":
        return code.startswith(_SZ_ETF_PREFIXES)
    return False


def is_repo_symbol(symbol: str | None) -> bool:
    """判断是否为 1 天期交易所国债逆回购标的。"""
    return bool(symbol and str(symbol).upper() in _REPO_SYMBOLS)


class FeeModel(ABC):
    @abstractmethod
    def fee_for(self, side: Side, gross: float, *, symbol: str | None = None) -> float:
        """给定方向与成交金额，返回该笔应收费用。"""


class ZeroFeeModel(FeeModel):
    def fee_for(self, side: Side, gross: float, *, symbol: str | None = None) -> float:
        return 0.0


@dataclass(frozen=True, slots=True)
class AShareFeeModel(FeeModel):
    commission_rate: float = 0.0003
    min_commission: float = 5.0
    stamp_duty_rate: float = 0.0005  # 仅股票卖出；场内 ETF 免印花税
    transfer_fee_rate: float = 0.00001  # 双向
    repo_fee_rate: float = REPO_FEE_RATE

    def fee_for(self, side: Side, gross: float, *, symbol: str | None = None) -> float:
        if gross < 0:
            raise ValueError(f"gross must be >= 0: {gross}")
        if is_repo_symbol(symbol):
            return to_cents(gross * self.repo_fee_rate)
        commission = max(gross * self.commission_rate, self.min_commission)
        transfer = gross * self.transfer_fee_rate
        stamp = (
            gross * self.stamp_duty_rate
            if side is Side.SELL and not is_etf_symbol(symbol)
            else 0.0
        )
        return to_cents(commission + transfer + stamp)
