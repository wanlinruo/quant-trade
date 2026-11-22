"""近 N 个交易日的连板晋级率（#709，打板看板“近 20 日接力成功率”）。

只用 warehouse ``limit_list_d`` 的直取 ``limit_times``（连板数）做纯派生：
k→k+1 的分母是前一交易日 ``limit_type='U'`` 且连板数为 k 的股票，分子是其中当日
``limit_type='U'`` 且连板数为 k+1 的股票（按代码求交集）。limit_list_d 不含 ST，
结果同样不含 ST。任一端交易日没有任何 limit_list_d 记录时，当日比例为 None（未知），
不按 0 处理，也不跳过缺口去接更早的日子。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, timedelta

import polars as pl

from qsys.webapp.contracts.board import RelayDay, RelayRate

LEVELS = (1, 2)  # 1→2、2→3


def relay_days(frame: pl.DataFrame, sessions: Sequence[date], days: int) -> list[RelayDay]:
    """``sessions`` 是升序交易日；返回最后 ``days`` 个交易日（需有前一交易日）的晋级率。"""
    ordered = sorted(set(sessions))
    present = set(frame["dt"].to_list()) if frame.height else set()
    up = frame.filter(pl.col("limit_type") == "U") if frame.height else frame
    by_day: dict[date, dict[int, set[str]]] = {}
    max_height: dict[date, int] = {}
    for row in up.iter_rows(named=True):
        times = row["limit_times"]
        if times is None:
            continue
        by_day.setdefault(row["dt"], {}).setdefault(int(times), set()).add(row["symbol"])
        max_height[row["dt"]] = max(max_height.get(row["dt"], 0), int(times))
    out: list[RelayDay] = []
    for prev, day in list(zip(ordered, ordered[1:]))[-days:]:
        known = prev in present and day in present
        rates = []
        for k in LEVELS:
            base = by_day.get(prev, {}).get(k, set()) if known else set()
            hit = base & by_day.get(day, {}).get(k + 1, set()) if known else set()
            rates.append(RelayRate(
                level=k, base=len(base) if known else None, promoted=len(hit) if known else None,
                rate=(len(hit) / len(base)) if known and base else None))
        out.append(RelayDay(day=day, prev_day=prev, rates=rates,
                            max_height=max_height.get(day) if day in present else None))
    return out


def relay_reader(limit_list: Callable[[date, date], pl.DataFrame],
                 trading_days: Callable[[date, date], dict[date, bool]],
                 *, days: int = 20, today: Callable[[], date] = date.today
                 ) -> Callable[[], list[RelayDay]]:
    """组装读取函数：日历取足够长的窗口，只用 warehouse 已有的交易日。"""

    def read() -> list[RelayDay]:
        end = today()
        start = end - timedelta(days=days * 2 + 20)
        sessions = [d for d, is_open in sorted(trading_days(start, end).items()) if is_open]
        # 只到 limit_list_d 已有数据的最后一个交易日：当日收盘同步前不把今天当缺口
        frame = limit_list(start, end)
        last = max(frame["dt"].to_list()) if frame.height else None
        sessions = [d for d in sessions if last is not None and d <= last]
        return relay_days(frame, sessions, days)

    return read
