"""分级熔断状态机（#746）。"""

from datetime import datetime, timedelta

import pytest

from qsys.live.degradation import (
    ACCOUNT_ESCALATE_SECONDS,
    ANY_ESCALATE_SECONDS,
    QUOTE_ESCALATE_SECONDS,
    Degradation,
    FailureClass,
    classify,
)
from qsys.live.pricing import QuoteError
from qsys.live.runtime import AccountSnapshotError, LivePreflightError
from qsys.paper.quotes import QuoteTimeout, QuoteUnavailable

T0 = datetime(2026, 11, 27, 11, 25, 1)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_classify_uses_exception_types_not_messages():
    assert classify(QuoteError("STALE_QUOTE", "行情年龄 4.3s")) is FailureClass.QUOTE
    assert classify(QuoteTimeout("QMT 行情请求超时")) is FailureClass.QUOTE
    assert classify(AccountSnapshotError("券商账户快照已过期: 5.1s")) is FailureClass.ACCOUNT
    # 其他报价错误不是“行情过期”：涨停、缺涨跌停价等属于策略/数据问题
    assert classify(QuoteError("NO_PRICE_LIMIT", "缺价")) is FailureClass.UNCLASSIFIED
    # Redis 中断同样以 QuoteUnavailable 抛出，但它不是行情源问题
    assert classify(QuoteUnavailable("Redis 连接中断")) is FailureClass.UNCLASSIFIED
    # 消息里带“快照已过期”字样的普通前置错误不得被误判为账户类
    assert classify(LivePreflightError("券商账户快照已过期")) is FailureClass.UNCLASSIFIED
    assert classify(AttributeError("'AlertBus' object has no attribute 'info'")) is (
        FailureClass.UNCLASSIFIED
    )


def test_the_11_27_sequence_degrades_but_does_not_fuse():
    machine = Degradation()
    stale = QuoteError("STALE_QUOTE", "行情年龄 4.348s")
    for second in (0, 2, 3):
        assert machine.record_failure(stale, _at(second)) is None
        assert machine.state == "quote_degraded"
    assert machine.record_failure(AccountSnapshotError("已过期: 5.1s"), _at(5)) is None
    assert machine.state == "account_unconfirmed"
    machine.record_success(_at(6))
    assert machine.state == "trading"


def test_quote_failures_fuse_after_the_quote_window():
    machine = Degradation()
    stale = QuoteError("STALE_QUOTE", "x")
    assert machine.record_failure(stale, _at(0)) is None
    assert machine.record_failure(stale, _at(QUOTE_ESCALATE_SECONDS - 0.5)) is None
    decision = machine.record_failure(stale, _at(QUOTE_ESCALATE_SECONDS))
    assert decision is not None
    assert decision.posture == "reduce_only"
    assert decision.reason.startswith("live-core fuse[quote]:")
    assert "STALE_QUOTE" in decision.reason


def test_account_failures_fuse_after_the_account_window():
    machine = Degradation()
    err = AccountSnapshotError("券商账户快照已过期: 6.0s")
    assert machine.record_failure(err, _at(0)) is None
    assert machine.record_failure(err, _at(ACCOUNT_ESCALATE_SECONDS - 1)) is None
    decision = machine.record_failure(err, _at(ACCOUNT_ESCALATE_SECONDS))
    assert decision is not None and decision.posture == "halted"
    assert decision.reason.startswith("live-core fuse[account]:")


def test_account_window_starts_at_the_first_account_failure_not_the_streak():
    machine = Degradation()
    stale = QuoteError("STALE_QUOTE", "x")
    machine.record_failure(stale, _at(0))
    machine.record_failure(AccountSnapshotError("a"), _at(10))
    assert machine.record_failure(AccountSnapshotError("a"), _at(10 + ACCOUNT_ESCALATE_SECONDS - 1)) is None
    assert machine.record_failure(AccountSnapshotError("a"), _at(10 + ACCOUNT_ESCALATE_SECONDS)) is not None


def test_unclassified_failures_keep_the_three_strike_rule_and_reason():
    machine = Degradation()
    bug = AttributeError("'AlertBus' object has no attribute 'info'")
    assert machine.record_failure(bug, _at(0)) is None
    assert machine.record_failure(bug, _at(1)) is None
    decision = machine.record_failure(bug, _at(2))
    assert decision is not None and decision.posture == "halted"
    # infra_watch 与 kill_review 以该原文识别核心连续故障
    assert decision.reason == "three consecutive live-core loop failures"


def test_unclassified_strikes_count_even_when_interleaved_with_quote_failures():
    machine = Degradation()
    stale = QuoteError("STALE_QUOTE", "x")
    bug = RuntimeError("redis down")
    machine.record_failure(bug, _at(0))
    machine.record_failure(stale, _at(1))
    machine.record_failure(bug, _at(2))
    machine.record_failure(stale, _at(3))
    assert machine.record_failure(bug, _at(4)) is not None


def test_any_streak_fuses_at_the_backstop_window():
    machine = Degradation(quote_escalate=10_000)  # 只验证兜底
    stale = QuoteError("STALE_QUOTE", "x")
    machine.record_failure(stale, _at(0))
    decision = machine.record_failure(stale, _at(ANY_ESCALATE_SECONDS))
    assert decision is not None and decision.reason.startswith("live-core fuse[")


def test_success_resets_every_window():
    machine = Degradation()
    stale = QuoteError("STALE_QUOTE", "x")
    machine.record_failure(stale, _at(0))
    machine.record_failure(stale, _at(QUOTE_ESCALATE_SECONDS - 1))
    machine.record_success(_at(QUOTE_ESCALATE_SECONDS - 0.5))
    assert machine.record_failure(stale, _at(QUOTE_ESCALATE_SECONDS)) is None
    bug = RuntimeError("x")
    machine.record_failure(bug, _at(100))
    machine.record_failure(bug, _at(101))
    machine.record_success(_at(102))
    assert machine.record_failure(bug, _at(103)) is None


def test_a_fused_streak_does_not_fuse_again_until_it_recovers():
    machine = Degradation()
    bug = RuntimeError("x")
    for second in range(2):
        machine.record_failure(bug, _at(second))
    assert machine.record_failure(bug, _at(2)) is not None
    assert machine.state == "halted"
    assert machine.record_failure(bug, _at(3)) is None
    assert machine.state == "halted"


def test_windows_must_be_positive():
    with pytest.raises(ValueError):
        Degradation(quote_escalate=0)


def test_held_seconds_and_class():
    machine = Degradation()
    assert machine.held_seconds(_at(0)) == 0.0 and machine.current_class is None
    machine.record_failure(QuoteError("STALE_QUOTE", "x"), _at(0))
    assert machine.held_seconds(_at(7)) == 7.0
    assert machine.current_class is FailureClass.QUOTE
    machine.record_failure(AccountSnapshotError("a"), _at(8))
    assert machine.current_class is FailureClass.ACCOUNT
    assert machine.fused is False
