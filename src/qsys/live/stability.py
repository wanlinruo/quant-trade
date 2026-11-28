"""实盘链路稳定性日报（#747）：按交易日汇总分级熔断的故障流。

只读 ``live_degradation_events``，不访问 Redis、不触碰停机闸。百分位用最近秩法，
样本为空时为 ``None``（不补 0）。
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


def summarize(events: Iterable[Mapping[str, object]]) -> dict[str, object]:
    rows = list(events)
    held = [float(r["held_s"]) for r in rows]
    recovered = [float(r["held_s"]) for r in rows if r["outcome"] == "recovered"]
    return {
        "streaks": len(rows),
        "by_class": dict(Counter(str(r["failure_class"]) for r in rows)),
        "fused": sum(1 for r in rows if r["outcome"] == "fused"),
        "fuse_reasons": [str(r["reason"]) for r in rows if r["outcome"] == "fused"],
        "failures": sum(int(r["failures"]) for r in rows),
        "held_s": {"p50": _percentile(held, 50), "p95": _percentile(held, 95),
                   "p99": _percentile(held, 99), "max": max(held) if held else None},
        "recovery_s": {"p50": _percentile(recovered, 50), "p95": _percentile(recovered, 95),
                       "max": max(recovered) if recovered else None},
    }
