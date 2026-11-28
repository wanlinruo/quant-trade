"""实盘核心分级熔断：按故障类别和持续时间决定何时落闸（#746）。

旧规则是“任何异常连续 3 次即落闸”。主循环每秒一次，相当于任意故障持续 3 秒就全局停机。
11-27 11:25 单标的行情超龄 1.3 秒，事件 6 秒后本可重试成功，却被放大成全局 KILL。

本模块只决定何时升级，不放宽任何新鲜度阈值：期间每笔委托仍必须用新鲜行情定价，
账户快照过期时事件前置检查照常失败关闭，不产生任何委托。

- 行情类（``STALE_QUOTE``、行情请求超时）：持续 ``quote_escalate`` 秒才落闸（reduce_only）；
- 账户快照缺失/过期：从首次出现起持续 ``account_escalate`` 秒落闸（halted）；
- 其他未分类异常：沿用连续 3 次落闸，原因原文不变；
- 任何故障流持续 ``any_escalate`` 秒兜底落闸。

时钟由调用方传入，便于确定性测试。设计见 ``docs/plans/live-graded-fuse.md``。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime

QUOTE_ESCALATE_SECONDS = 60.0
ACCOUNT_ESCALATE_SECONDS = 15.0
ANY_ESCALATE_SECONDS = 60.0
UNCLASSIFIED_STRIKES = 3
UNCLASSIFIED_REASON = "three consecutive live-core loop failures"


class FailureClass(enum.Enum):
    QUOTE = "quote"
    ACCOUNT = "account"
    UNCLASSIFIED = "unclassified"


def classify(exc: BaseException) -> FailureClass:
    """只按异常类型分类，不匹配消息文本；拿不准一律算未分类（最保守）。"""
    from qsys.live.pricing import QuoteError
    from qsys.live.runtime import AccountSnapshotError
    from qsys.paper.quotes import QuoteTimeout

    if isinstance(exc, QuoteError) and exc.code == "STALE_QUOTE":
        return FailureClass.QUOTE
    if isinstance(exc, QuoteTimeout):
        return FailureClass.QUOTE
    if isinstance(exc, AccountSnapshotError):
        return FailureClass.ACCOUNT
    return FailureClass.UNCLASSIFIED


@dataclass(frozen=True)
class FuseDecision:
    reason: str
    posture: str  # "reduce_only" | "halted"
    failure_class: FailureClass


class Degradation:
    """一段连续故障（两次成功 tick 之间）的状态机。"""

    def __init__(
        self,
        *,
        quote_escalate: float = QUOTE_ESCALATE_SECONDS,
        account_escalate: float = ACCOUNT_ESCALATE_SECONDS,
        any_escalate: float = ANY_ESCALATE_SECONDS,
        unclassified_strikes: int = UNCLASSIFIED_STRIKES,
    ) -> None:
        if min(quote_escalate, account_escalate, any_escalate) <= 0 or unclassified_strikes < 1:
            raise ValueError("escalation windows must be positive")
        self.quote_escalate = quote_escalate
        self.account_escalate = account_escalate
        self.any_escalate = any_escalate
        self.unclassified_strikes = unclassified_strikes
        self._reset()

    def _reset(self) -> None:
        self._streak_at: datetime | None = None
        self._account_at: datetime | None = None
        self._unclassified = 0
        self._last: FailureClass | None = None
        self.failures = 0
        self._fused: FuseDecision | None = None

    @property
    def fused(self) -> bool:
        return self._fused is not None

    @property
    def current_class(self) -> FailureClass | None:
        """本段故障流的类别：出现过账户类即为账户类，否则取最近一次失败的类别。"""
        if self._account_at is not None:
            return FailureClass.ACCOUNT
        return self._last

    @property
    def streak_started_at(self) -> datetime | None:
        return self._streak_at

    def held_seconds(self, now: datetime) -> float:
        return 0.0 if self._streak_at is None else (now - self._streak_at).total_seconds()

    @property
    def state(self) -> str:
        if self._fused is not None:
            return self._fused.posture
        if self._streak_at is None:
            return "trading"
        if self._account_at is not None or self._unclassified:
            return "account_unconfirmed" if self._account_at is not None else "degraded"
        return "quote_degraded"

    def record_success(self, now: datetime) -> None:
        self._reset()

    def record_failure(self, exc: BaseException, now: datetime) -> FuseDecision | None:
        """记录一次失败；需要落闸时返回决定（同一故障流只返回一次）。"""
        kind = classify(exc)
        self._last = kind
        self.failures += 1
        if self._streak_at is None:
            self._streak_at = now
        if kind is FailureClass.ACCOUNT and self._account_at is None:
            self._account_at = now
        if kind is FailureClass.UNCLASSIFIED:
            self._unclassified += 1
        if self._fused is not None:
            return None
        decision = self._decide(kind, exc, now)
        if decision is not None:
            self._fused = decision
        return decision

    def _decide(self, kind: FailureClass, exc: BaseException, now: datetime) -> FuseDecision | None:
        if self._unclassified >= self.unclassified_strikes:
            return FuseDecision(UNCLASSIFIED_REASON, "halted", FailureClass.UNCLASSIFIED)
        assert self._streak_at is not None
        if self._account_at is not None:
            held = (now - self._account_at).total_seconds()
            if held >= self.account_escalate:
                return FuseDecision(
                    f"live-core fuse[account]: 账户快照不可确认持续 {held:.0f}s：{exc}",
                    "halted", FailureClass.ACCOUNT,
                )
        streak = (now - self._streak_at).total_seconds()
        if kind is FailureClass.QUOTE and streak >= self.quote_escalate:
            return FuseDecision(
                f"live-core fuse[quote]: 行情类故障持续 {streak:.0f}s：{exc}",
                "reduce_only", FailureClass.QUOTE,
            )
        if streak >= self.any_escalate:
            return FuseDecision(
                f"live-core fuse[{kind.value}]: 连续故障持续 {streak:.0f}s：{exc}",
                "halted", kind,
            )
        return None
