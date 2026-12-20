"""#881 在对账调用方持有的共享锁内验证同轮收盘投影，不判定批次最终性。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

import polars as pl

from qsys.data.pipeline import sync_evidence as evidence
from qsys.data.pipeline.sync_attempts import AttemptCheck, CloseBinding
from qsys.data.query import WarehouseQuery


def _daily(frame: pl.DataFrame, day: date, binding: CloseBinding):
    # 同键同值也必须拒绝，在转为字典前检查。保留 null 与零值的区别。
    if (frame.height != binding.daily_rows or frame["symbol"].n_unique() != frame.height
            or any(frame.schema[c] != pl.Float64 for c in ("close", "pre_close", "amount"))):
        return None
    result = {}
    for symbol, dt, close, previous, amount in frame.select(evidence._DAILY).sort("symbol").iter_rows():
        if (dt != day or not isinstance(symbol, str)
                or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol)):
            return None
        result[symbol] = (close, previous, amount)
    if evidence._hash(result) != binding.daily_sha256:
        return None
    return result


def _states(query: WarehouseQuery, day: date, daily):
    coverage = query.delisting_pool_coverage(day.year)
    if not coverage or not coverage[0] <= day <= coverage[1]:
        return None
    truth = query.stock_st(None, day, day).select("symbol", "dt", "is_st").sort("symbol")
    if (truth.select("symbol", "dt").rows() != [(s, day) for s in daily]
            or truth.schema["is_st"] != pl.Boolean or truth["is_st"].null_count()):
        return None
    # v1 只绑定退市覆盖后的有效 ST，无法据此证明被覆盖股票的原始 ST 未变。
    positives = set(truth.filter(pl.col("is_st"))["symbol"].to_list())
    removed = evidence._effective(query.delisting_pool(day, day), day)
    return evidence._effective_states(query, day, daily, positives, removed)


@dataclass(frozen=True)
class CloseProjection:
    daily: dict
    states: dict
    groups: dict[str, list[tuple]]
    verification: dict


def _readback_error(query: WarehouseQuery, day: date, attempt: AttemptCheck,
                    groups: dict[str, list[tuple]]) -> str:
    result = read_projection(query, day, attempt, groups)
    return result if isinstance(result, str) else ""


def read_projection(query: WarehouseQuery, day: date, attempt: AttemptCheck,
                    groups: dict[str, list[tuple]]) -> CloseProjection | str:
    """只交付经过同轮校验的投影，调用方仍须保障读取期间输入稳定。"""
    binding, vid = attempt.close, attempt.verification_run_id
    if not binding or not vid or attempt.session != day:
        return "missing_close_binding"
    calendar = query.trading_calendar(day, day)
    if (calendar.schema["is_open"] != pl.Boolean
            or calendar.select("market", "dt", "is_open").rows() != [("SSE", day, True)]):
        return "calendar_mismatch"
    daily = _daily(query.tushare_daily(None, day, day, columns=evidence._DAILY), day, binding)
    if not daily or _daily(query.bar_daily(None, day, day, columns=evidence._DAILY),
                           day, binding) != daily:
        return "daily_mismatch"
    if evidence._valid_counts(daily) != {
        "valid_prices": binding.valid_prices, "valid_amounts": binding.valid_amounts,
    }:
        return "daily_counts_mismatch"
    states = _states(query, day, daily)
    if not states or evidence._hash(states) != binding.st_sha256:
        return "effective_st_mismatch"
    for kind in ("U", "Z"):
        if any(s not in states or states[s][0] for _, s, *_ in groups[kind]):
            return "limit_state_mismatch_" + kind

    # catalog 可能在本轮结束后追加另一轮结果，必须按原轮 ID 查全量字段。
    frame = query.metric_checks(run_id=vid)
    verified = evidence._verification_summary(frame, day, vid, binding.daily_rows)
    if not verified or verified["rows"] != binding.verification_rows:
        return "invalid_stored_verification"
    if verified["rules_sha256"] != binding.rules_sha256:
        return "incompatible_verification_rules"
    if verified["results_sha256"] != binding.results_sha256:
        return "verification_digest_mismatch"
    return CloseProjection(daily, states, groups, verified)
