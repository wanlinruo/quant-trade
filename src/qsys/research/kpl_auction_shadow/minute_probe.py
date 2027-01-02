"""#971 沪深小样本的单窗口分钟缓存探针。只读，不产生名单、实收或正式资格。

调用方提供同日已核实的开市与全日停牌信息，以及绑定本地缓存的只读
get_local_data。这里不建立连接。窗口截止只能拒绝迟到结果，不能中断
阻塞中的原生调用，实际运行须由外层限制进程时长。本机和 test 仅用合成输入。
"""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from math import isfinite
from time import monotonic_ns

from .io_guard import BJ_TZ
from .tail_result import _cents
from .tail_screen import FINAL, FREEZE, _CLOCKS

SYMBOLS = ("600000.SH", "000001.SZ")
_FIELDS = ("time", "open", "high", "low", "close", "volume", "amount")


@dataclass(frozen=True)
class Session:
    day: date
    is_open: bool
    halted: frozenset[str]  # 限两只样本


@dataclass(frozen=True)
class Sample:
    symbol: str
    status: str
    rows: int = 0
    missing: tuple[str, ...] = ()
    zero_volume: tuple[str, ...] = ()
    invalid: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observation:
    session: date
    point: time
    status: str
    started: datetime
    returned: datetime | None
    checked: datetime | None
    read_ns: int | None
    total_ns: int | None
    samples: tuple[Sample, ...]
    official: bool = field(default=False, init=False)


def _stamp():
    return datetime.now(BJ_TZ), monotonic_ns()


def _number(value):
    return type(value) in (float, int) and isfinite(value)


def _valid(opening, high, low, close, volume, amount):
    if not all(_number(v) for v in (opening, high, low, close, volume, amount)):
        return False
    if not (0 < low <= min(opening, close) <= max(opening, close) <= high
            and 0 <= volume < 2**63 and volume == int(volume) and amount >= 0
            and (volume == 0) == (amount == 0)):
        return False
    try:
        return all(_cents(v) for v in (opening, high, low, close))
    except (ValueError, ArithmeticError):
        return False


def _inspect(symbol, response, halted, expected):
    import pandas as pd

    if type(response) is not dict or set(response) != {symbol}:
        return Sample(symbol, "wrong_symbol")
    frame = response[symbol]
    if (not isinstance(frame, pd.DataFrame) or frame.columns.duplicated().any()
            or not set(_FIELDS) <= set(frame.columns) or len(frame) > len(expected)):
        return Sample(symbol, "invalid_frame")
    if symbol in halted:
        return Sample(symbol, "halt_conflict" if len(frame) else "halted", len(frame))

    zero, invalid, seen = [], [], set()
    last = ""
    for index, ms, opening, high, low, close, volume, amount in frame.loc[:, list(_FIELDS)].itertuples(
        index=True, name=None
    ):
        label = str(index)
        if (label not in expected or label <= last or not _number(ms) or ms != expected[label]):
            return Sample(symbol, "invalid_time", len(frame))
        last = label
        seen.add(label)
        if not _valid(opening, high, low, close, volume, amount):
            invalid.append(label)
        elif volume == 0:
            zero.append(label)
    missing = tuple(k for k in expected if k not in seen)
    # 原生零量行应保留，但不满足尾盘所需的正量额。
    status = "incomplete" if missing or invalid or zero else "complete"
    return Sample(symbol, status, len(seen), missing, tuple(zero), tuple(invalid))


def observe(session: Session, point: time, get_local_data) -> Observation:
    """单次调用只测当前窗口。两只证券分别单次取数，不重试、不跨窗补采。"""
    if (type(session) is not Session or type(session.day) is not date or type(point) is not time
            or point not in (FREEZE, FINAL) or type(session.halted) is not frozenset
            or not session.halted <= set(SYMBOLS) or type(session.is_open) is not bool):
        raise ValueError("分钟核验日期、窗口或停牌依据不符")
    start = datetime.combine(session.day, point, BJ_TZ)
    end = start + timedelta(minutes=1)
    expected = {}
    for clock in _CLOCKS:
        if clock <= point:
            t = datetime.combine(session.day, clock, BJ_TZ)
            expected[t.strftime("%Y%m%d%H%M%S")] = int(t.timestamp()) * 1000

    started, origin = previous = _stamp()
    if not session.is_open or not start <= started < end:
        status = "closed" if not session.is_open else "outside_window"
        return Observation(session.day, point, status, started, None, None, None, None, ())

    def timing(current):
        stamp, elapsed = current
        if stamp < previous[0] or elapsed < previous[1]:
            return "clock_reversed"
        if stamp >= end or elapsed - origin >= (end - started) // timedelta(microseconds=1) * 1000:
            return "late"
        return None

    results = []
    returned = checked = None
    read_ns = 0
    for symbol in SYMBOLS:
        before = _stamp()
        reason = timing(before)
        if reason:
            # 第二只尚未读取时保留上一只的实际返回和校验时间。拒绝检查只计入总耗时。
            return Observation(session.day, point, reason, started,
                               returned[0] if returned else None, checked[0] if checked else None,
                               read_ns if returned else None, before[1] - origin, tuple(results))
        previous = before
        try:
            response = get_local_data(
                field_list=list(_FIELDS), stock_list=[symbol], period="1m",
                start_time=session.day.strftime("%Y%m%d"), end_time=start.strftime("%Y%m%d%H%M%S"),
                count=-1, dividend_type="none", fill_data=False,
            )
        except Exception:
            # 原生错误可能含本地目录和连接参数。不转发异常内容，也不重新请求。
            response = None
        returned = _stamp()
        reason = timing(returned)
        read_ns += returned[1] - previous[1]
        previous = returned
        if reason or response is None:
            sample = Sample(symbol, reason or "read_failed")
        else:
            try:
                sample = _inspect(symbol, response, session.halted, expected)
            except (ValueError, TypeError, ArithmeticError, KeyError, IndexError):
                sample = Sample(symbol, "invalid_frame")
        results.append(sample)
        checked = _stamp()
        reason = reason or timing(checked)
        previous = checked
        if reason or sample.status == "read_failed":
            break
    status = reason or ("sample_complete" if all(s.status == "complete" for s in results) else "insufficient")
    return Observation(session.day, point, status, started, returned[0], checked[0], read_ns,
                       checked[1] - origin, tuple(results))
