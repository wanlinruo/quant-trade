"""#881 单次同步的盘后输入对照。仅提供同轮证据，不证明最终批次或允许排名。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from typing import TYPE_CHECKING

import polars as pl

from qsys.data.pipeline import limit_list_evidence
from qsys.data.providers.tushare_client import observe_daily_facts
from qsys.data.query import WarehouseQuery

if TYPE_CHECKING:
    from qsys.ops.services import ServiceRun

_DAILY = ("symbol", "dt", "close", "pre_close", "amount")
_FIELDS = {
    "daily": ("ts_code", "trade_date", "close", "pre_close", "amount"),
    "composed": _DAILY,
    "stock_st": ("ts_code", "trade_date"),
    "delisting": ("symbol", "dt", "ann_date"),
    "calendar": ("exchange", "cal_date", "is_open"),
}
_POSTCLOSE = {
    "security_master", "security_name_history", "trading_calendar", "bar_daily",
    "valuation_daily", "share_capital_history", "adjustment_factor_daily",
    "price_limit_daily", "security_status_daily", "market_flags_daily", "market_regime_daily",
}
_REQUIRED = {"B1.calendar", "B3.null_rate", "B4.zero_limit_up", "A3.limit_list_vs_selfcalc"}
_MAX_BYTES = 8192
_current: ContextVar[dict | None] = ContextVar("sync_inputs", default=None)


@contextmanager
def observe_sync() -> Iterator[dict]:
    inputs = {}
    token = _current.set(inputs)
    try:
        with observe_daily_facts(_observe_response):
            yield inputs
    finally:
        _current.reset(token)


def _observe_response(api: str, params: dict, data: dict) -> None:
    inputs = _current.get()
    if inputs is None:
        return
    try:
        # 选日及查次日是区间请求。只比较用于发布的 SSE 单日请求。
        if api == "trade_cal" and params.get("start_date") != params.get("end_date"):
            return
        fields, rows = data["fields"], data["items"]
        if (api in inputs or data.get("has_more") is not False
                or not isinstance(fields, list)
                or not all(isinstance(f, str) and f for f in fields)
                or len(fields) != len(set(fields)) or not isinstance(rows, list) or not rows
                or any(not isinstance(r, list) or len(r) != len(fields) for r in rows)):
            inputs["invalid"] = True
            return
        if api == "trade_cal":
            stamp = params["start_date"]
            if (params != {"exchange": "SSE", "start_date": stamp, "end_date": stamp}
                    or len(rows) != 1):
                inputs["invalid"] = True
                return
            inputs[api] = tuple(rows[0][fields.index(f)] for f in _FIELDS["calendar"])
            if inputs[api][:2] != ("SSE", stamp):
                inputs["invalid"] = True
            return
        if set(params) != {"trade_date"}:
            inputs["invalid"] = True
            return
        columns = _FIELDS[api]
        positions = [fields.index(name) for name in columns]
        projected = [tuple(row[i] for i in positions) for row in rows]
        if any(not isinstance(s, str) or not isinstance(dt, str) or dt != params["trade_date"]
               or any(v is not None and type(v) not in (int, float) for v in values)
               for s, dt, *values in projected):
            inputs["invalid"] = True
            return
        inputs[api] = pl.DataFrame(projected, schema=columns, orient="row", infer_schema_length=None)
    except Exception:
        inputs["invalid"] = True


def capture(name: str, value: pl.DataFrame | tuple[str, ...], *,
            verification_id: str | None = None, query: WarehouseQuery | None = None) -> None:
    """在合并、去重或写盘之前截取本轮投影。重复观测不取最后一次。"""
    inputs = _current.get()
    if inputs is None:
        return
    try:
        if name in inputs:
            inputs["invalid"] = True
        elif name == "checks":
            inputs["query"] = query
            inputs["verification_id"] = verification_id
            inputs[name] = value.clone()
        elif name in _FIELDS:
            inputs[name] = value.select(_FIELDS[name])
        else:
            inputs[name] = tuple(value)
    except Exception:
        inputs["invalid"] = True


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode()).hexdigest()


def _source_keys(frame: pl.DataFrame, day: date) -> set[str] | None:
    symbols = set()
    for symbol, dt in frame.select("ts_code", "trade_date").iter_rows():
        if (dt != day.strftime("%Y%m%d") or not isinstance(symbol, str)
                or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol) or symbol in symbols):
            return None
        symbols.add(symbol)
    return symbols or None


def _effective(frame: pl.DataFrame, day: date) -> set[str]:
    return set(frame.filter(
        (pl.col("dt") == day) & (pl.col("ann_date").is_null() | (pl.col("ann_date") <= day))
    )["symbol"].to_list())


def _daily(inputs, query, day):
    raw = inputs["daily"]
    if not _source_keys(raw, day):
        return None
    # 独立从原始千元换算。只比较同一天的逐股原值，null 不等于 0。
    expected = raw.select(
        pl.col("ts_code").alias("symbol"), pl.lit(day).alias("dt"),
        "close", "pre_close", (pl.col("amount") * 1000.0).alias("amount"),
    ).sort("symbol").rows()
    if inputs["composed"].select(_DAILY).sort("symbol").rows() != expected:
        return None
    # 原值先逐行精确比对，再按落库的 Float64 生成摘要，避免整数价格与回读表示不同。
    stored = query.bar_daily(None, day, day, columns=_DAILY).select(_DAILY).sort("symbol").rows()
    source = query.tushare_daily(None, day, day, columns=_DAILY).select(_DAILY).sort("symbol").rows()
    if stored != expected or source != expected:
        return None
    return {symbol: (close, previous, amount) for symbol, _, close, previous, amount in stored}


def _states(inputs, query, day, daily):
    positives = _source_keys(inputs["stock_st"], day)
    coverage = query.delisting_pool_coverage(day.year)
    if not positives or not coverage or not coverage[0] <= day <= coverage[1]:
        return None
    removed = _effective(inputs["delisting"], day)
    if removed != _effective(query.delisting_pool(day, day), day):
        return None
    truth = query.stock_st(None, day, day).select("symbol", "dt", "is_st").rows()
    if sorted(truth) != [(s, day, s in positives) for s in daily]:
        return None
    return _effective_states(query, day, daily, positives, removed)


def _effective_states(query, day, daily, positives, removed):
    states = {
        s: (False, "delisting_pool_override") if s in removed else (s in positives, "stock_st")
        for s in daily
    }
    # canonical 状态还有停牌事件等无日线键，只核对日线全集。
    status = query.security_status_daily(None, day, day)
    for frame in (query.daily_flags(day, day), query.market_flags_daily(None, day, day),
                  status.filter(pl.col("symbol").is_in(list(daily)))):
        rows = frame.select("symbol", "dt", "is_st", "st_source").sort("symbol").rows()
        if (frame.schema["is_st"] != pl.Boolean
                or rows != [(s, day, *state) for s, state in states.items()]):
            return None
    return states


def _limits(receipt, identity, query, day, states):
    if (type(receipt.get("version")) is not int or receipt["version"] != 1
            or receipt.get("error") is not None
            or any(receipt.get(k) != v for k, v in identity.items())):
        return None
    target = receipt["days"][day.isoformat()]
    if target["error"] is not None or set(target["requests"]) != {"U", "Z"}:
        return None
    groups = limit_list_evidence.read_limit_rows(day, query)
    if groups is None:
        return None
    result = {}
    for kind, rows in groups.items():
        if not rows or any(symbol not in states or states[symbol][0] for _, symbol, *_ in rows):
            return None
        if type(target["requests"][kind]["rows"]) is not int:
            return None
        digest = limit_list_evidence._digest(rows)
        if target["requests"][kind] != {"rows": len(rows), "sha256": digest, "error": None}:
            return None
        result[kind] = {"rows": len(rows), "sha256": digest}
    return result


def _verification(frame, query, day, verification_id, size):
    if query is None:
        return None
    return _verification_summary(frame, day, verification_id, size, compare_with=query)


def _verification_summary(frame, day, verification_id, size, *, compare_with=None):
    """写入时另与落盘记录逐行比对。后续只读核验直接使用按原轮 ID 查询的结果。"""
    from qsys.data.catalog.checks import CHECKS, Scope

    registered = {c.id: c for c in CHECKS.values() if c.scope is Scope.INCREMENTAL}
    keys = {(c.id, metric) for c in registered.values() for metric in c.metrics}
    if (not _REQUIRED <= registered.keys() or frame.height != len(keys)
            or set(frame.select("check_id", "metric_id").rows()) != keys
            or not re.fullmatch(r"[0-9]{8}T[0-9]{12}", verification_id)):
        return None
    order = ["check_id", "metric_id"]
    frame = frame.sort(order)
    if compare_with is not None:
        stored = compare_with.metric_checks(run_id=verification_id).sort(order)
        if frame.columns != stored.columns or frame.rows() != stored.rows():
            return None
    denominators = {"B1.calendar": 1, "B3.null_rate": size,
                    "B4.zero_limit_up": 1, "A3.limit_list_vs_selfcalc": size}
    for row in frame.iter_rows(named=True):
        rule = row["check_id"]
        if (row["run_id"] != verification_id
                or row["checked_at"].strftime("%Y%m%dT%H%M%S%f") != verification_id
                or row["category"] != registered[rule].category.value
                or row["scope_end"] != day or row["scope_start"] != day
                or row["passed"] is not True or row["violations"] != 0
                or row["severity"] != "warning" or row["known_issue"] is not None
                or row["checked_rows"] < 0):
            return None
        if rule in denominators and (
            row["checked_rows"] != denominators[rule]
            or "本次范围不适用" in row["detail"]
        ):
            return None
    return {"rows": len(keys), "rules_sha256": _hash(sorted(keys)),
            "results_sha256": hashlib.sha256(frame.write_json().encode()).hexdigest()}


def _valid_counts(daily):
    return {
        "valid_prices": sum(c is not None and c > 0 and p is not None and p > 0
                            for c, p, _ in daily.values()),
        "valid_amounts": sum(a is not None and a >= 0 for _, _, a in daily.values()),
    }


def _summary(inputs, run, query, day, step):
    identity = {"run_id": run.run_id, "started_at": run.started_at.isoformat(timespec="seconds"),
                "session": day.isoformat()}
    if (inputs.get("invalid") or run.session != day or run.service != "tushare-sync"
            or not re.fullmatch(r"tushare-sync-[0-9]{6}-[0-9]{1,12}", run.run_id)
            or any(s.status != "succeeded" or not s.finished_at or s.error for s in run.steps)
            or sorted(inputs["reconciled"]) != sorted(_POSTCLOSE)):
        return None
    calendar = inputs["calendar"].rows()
    if (calendar != [inputs["trade_cal"]] or calendar[0][:2] != ("SSE", day.strftime("%Y%m%d"))
            or str(calendar[0][2]) != "1"
            or query.trading_calendar(day, day).select("market", "dt", "is_open").rows()
            != [("SSE", day, True)]):
        return None
    daily = _daily(inputs, query, day)
    if not daily:
        return None
    states = _states(inputs, query, day, daily)
    if not states:
        return None
    limit_step, = (s for s in run.steps if s.table == "limit_list_daily")
    limits = _limits(limit_step.progress["limit_list_evidence"], identity, query, day, states)
    if not limits:
        return None
    verification_id = step.progress["verification_run_id"]
    if (verification_id != inputs["verification_id"]
            or step.progress.get("field_results") != inputs["checks"].height
            or step.progress.get("blocking_field_results") != 0):
        return None
    verified = _verification(inputs["checks"], query, day, verification_id, len(daily))
    if not verified:
        return None
    return {
        "version": 1, **identity, "verification_run_id": verification_id,
        "daily_rows": len(daily), "daily_sha256": _hash(daily), "st_sha256": _hash(states),
        **_valid_counts(daily),
        "limits": limits, "verification": verified,
    }


def record_consistency(inputs: dict, run: ServiceRun, day: date) -> None:
    """仅 CLI 正常尾部调用。缺证、序列化或回读失败都保留原始质检结果。"""
    try:
        step, = (s for s in run.steps if s.table == "metric_checks")
        if run.steps[-1] is not step or "sync_consistency" in step.progress:
            return
        result = _summary(inputs, run, inputs["query"], day, step)
        if result is None:
            return
        candidate = {**step.progress, "sync_consistency": result}
        encoded = json.dumps(candidate, ensure_ascii=False, indent=2, allow_nan=False)
        if len(encoded.encode("utf-8")) <= _MAX_BYTES and json.loads(encoded) == candidate:
            step.progress = candidate
    except Exception:
        # 不记录异常原文。观察失败不能改变同步、告警或触发补跑。
        return
