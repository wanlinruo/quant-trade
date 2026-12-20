"""#881 离线核对给定的 tushare-sync 记录，不证明清单完整或交易日已定版。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from qsys.data.catalog import checks
from qsys.data.pipeline import limit_list_evidence, sync_evidence
from qsys.ops.services import FAILED, SKIPPED, SUCCEEDED, WARNING


@dataclass(frozen=True)
class LimitBinding:
    rows: int
    sha256: str


@dataclass(frozen=True)
class CloseBinding:
    daily_rows: int
    daily_sha256: str
    st_sha256: str
    valid_prices: int
    valid_amounts: int
    verification_rows: int
    rules_sha256: str
    results_sha256: str


@dataclass(frozen=True)
class AttemptCheck:
    status: Literal["candidate_consistent", "rejected"]
    sources: tuple[str, ...]
    reason: str = ""
    run_id: str | None = None
    started_at: str | None = None
    session: date | None = None
    verification_run_id: str | None = None
    finished_at: datetime | None = None
    up: LimitBinding | None = None
    broken: LimitBinding | None = None
    close: CloseBinding | None = None


# v1 按 CLI 实际执行顺序。可选步骤存在时也必须核验，不能用缺步骤的成功摘要替代。
_TABLES = (
    None, "tushare_daily", "price_limits_daily", "suspend_daily", "stock_st_daily",
    "index_bars", "instruments", "name_history", "limit_list_daily", "moneyflow_daily",
    "block_trade_daily", "moneyflow_daily / industry_membership / auction_open_daily",
    "etf_daily", "corporate_actions", "adj_factors", "daily_flags", "market_regime",
    "valuation_snapshot", "delisting_pool", "bar_daily / state / reference",
    "minute_bars / bar_minute_1m", "metric_checks",
)
_OPTIONAL = {"block_trade_daily", "etf_daily", "corporate_actions", "minute_bars / bar_minute_1m"}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _invalid_number(_value):
    raise ValueError("unexpected JSON number")


def _time(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None or moment.isoformat(timespec="seconds") != value:
        raise ValueError("invalid ServiceRun timestamp")
    return moment


def _count(value, minimum=0):
    return type(value) is int and value >= minimum


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _envelope(run: dict, path: str, first_day: date, cutoff: datetime) -> bool:
    start, end = _time(run["started_at"]), _time(run["finished_at"])
    pid = run["pid"]
    expected = f"tushare-sync-{start:%H%M%S}-{pid}"
    relative = f"{start:%Y/%m/%d}/{expected}.json"
    if (not _count(pid, 1) or pid >= 10**12 or run["service"] != "tushare-sync"
            or run["run_id"] != expected or path not in (relative, f"tushare-sync/{relative}")
            or start.date() < first_day or not start <= end <= cutoff
            or run["status"] not in (SUCCEEDED, FAILED, WARNING, SKIPPED)
            or not isinstance(run["host"], str) or not run["host"]
            or not isinstance(run["error"], str) or not isinstance(run["steps"], list)
            or not run["steps"]):
        return False
    selection = run["steps"][0]
    if (selection["name"] != "确定交易日" or selection["table"] is not None
            or selection["detail"] != run["session"]):
        return False
    previous = start
    for step in run["steps"]:
        begin, finish = _time(step["started_at"]), _time(step["finished_at"])
        if (not previous <= begin <= finish <= end
                or step["status"] not in (SUCCEEDED, FAILED, WARNING, SKIPPED)
                or not isinstance(step["error"], str) or not isinstance(step["progress"], dict)
                or not isinstance(step["name"], str) or not step["name"]
                or (step["rows"] is not None and not _count(step["rows"]))
                or step["table"] not in _TABLES or step["affects_run"] is not True):
            return False
        previous = finish
    return True


def _bound(evidence, run):
    return (type(evidence["version"]) is int and evidence["version"] == 1
            and all(evidence[key] == run[key] for key in ("run_id", "started_at", "session")))


def _valid_day(day):
    # incomplete_observation 是整轮标志。历史日允许有完整的空响应或拒绝回执。
    requests = day["requests"]
    if not isinstance(requests, dict) or set(requests) != {"U", "Z"}:
        return False
    errors = set()
    for request in requests.values():
        if set(request) != {"rows", "sha256", "error"} or not _count(request["rows"]):
            return False
        error, count = request["error"], request["rows"]
        if error is None:
            if not 0 < count < limit_list_evidence._CAP or not _digest(request["sha256"]):
                return False
        else:
            if (request["sha256"] is not None or (count == 0) != (error == "empty")
                    or (error == "duplicate" and not 2 <= count < limit_list_evidence._CAP)
                    or error not in {"empty", "pagination", "invalid_date",
                                     "wrong_type", "invalid_value", "duplicate"}):
                return False
            errors.add(error)
    # 错日响应未携带原始日期，离线不能独立排除对目标日的影响。
    if errors:
        return day["error"] == "request_rejected"
    return day["error"] in (None, "unexpected_or_duplicate_key", "readback_mismatch")


def valid_limit_dates(receipt, session: str) -> bool:
    """历史补采可包含更早的日期，但必须包含本轮目标日。"""
    days = receipt.get("days")
    if (receipt.get("error") is not None or not isinstance(days, dict)
            or not 1 <= len(days) <= 5 or session not in days):
        return False
    try:
        return all(isinstance(key, str) and date.fromisoformat(key).isoformat() == key
                   and key <= session for key in days)
    except ValueError:
        return False


def _limits(run, step, summary):
    receipt = step["progress"]["limit_list_evidence"]
    if not _bound(receipt, run) or not valid_limit_dates(receipt, run["session"]):
        return False
    written = 0
    for day in receipt["days"].values():
        if not _valid_day(day):
            return False
        written += sum(r["rows"] for r in day["requests"].values())
    if written != step["rows"]:
        return False
    target = receipt["days"][run["session"]]
    if target["error"] is not None or set(summary["limits"]) != {"U", "Z"}:
        return False
    total = 0
    for kind, group in summary["limits"].items():
        request = target["requests"][kind]
        if (set(group) != {"rows", "sha256"} or not _count(group["rows"], 1)
                or group["rows"] >= limit_list_evidence._CAP or not _digest(group["sha256"])
                or request != {**group, "error": None}):
            return False
        total += group["rows"]
    return total <= summary["daily_rows"]


def _verification_time(step, vid, cutoff):
    if not re.fullmatch("[0-9]{8}T[0-9]{12}", vid):
        return False
    checked = datetime.strptime(vid, "%Y%m%dT%H%M%S%f")
    if checked > cutoff:
        return False
    checked = checked.replace(microsecond=0)
    # 运行记录只保留到秒，质检 ID 使用实际执行时间（补跑时可能跨日）。
    return _time(step["started_at"]) <= checked <= _time(step["finished_at"])


def _verification_error(step, summary, cutoff):
    progress = step["progress"]
    vid = progress["verification_run_id"]
    if vid != summary["verification_run_id"] or not _verification_time(step, vid, cutoff):
        return "invalid_verification"
    registered = {c.id: c for c in checks.CHECKS.values() if c.scope is checks.Scope.INCREMENTAL}
    keys = sorted({(c.id, m) for c in registered.values() for m in c.metrics})
    verified = summary["verification"]
    if not sync_evidence._REQUIRED <= registered.keys():
        return "incompatible_verification_rules"
    if (not _count(verified["rows"], 1) or not _count(progress["field_results"], 1)
            or not verified["rows"] == progress["field_results"] == len(keys)):
        return "invalid_verification"
    if verified["rules_sha256"] != sync_evidence._hash(keys):
        return "incompatible_verification_rules"
    if (not _digest(verified["results_sha256"])
            or not all(_count(progress[k]) and progress[k] == 0
                       for k in ("blocking_field_results", "blocking_rule_count"))
            or progress["blocking_rules"] != []):
        return "invalid_verification"
    return ""


def _candidate_error(run, cutoff):
    steps = run["steps"]
    if (run["status"] != SUCCEEDED or run["error"]
            or any(s["status"] != SUCCEEDED or s["error"] for s in steps)):
        return "unsuccessful_attempt"
    tables = [s["table"] for s in steps]
    if tables != [t for t in _TABLES if t not in _OPTIONAL or t in tables]:
        return "incomplete_steps"
    progress = steps[-1]["progress"]
    summary = progress["sync_consistency"]
    size = summary["daily_rows"]
    if (not _bound(summary, run) or not _count(size, 1) or size != steps[1]["rows"]
            or steps[tables.index("stock_st_daily")]["rows"] != size
            or not all(_count(summary[k]) and summary[k] <= size
                       for k in ("valid_prices", "valid_amounts"))
            or not _digest(summary["daily_sha256"]) or not _digest(summary["st_sha256"])):
        return "invalid_summary"
    error = _verification_error(steps[-1], summary, cutoff)
    if error:
        return error
    if not _limits(run, steps[tables.index("limit_list_daily")], summary):
        return "invalid_limits"
    return ""


def _history_error(run, latest_id, cutoff):
    # 早轮可以失败或没有摘要。只要声明了证据身份，就必须属于该轮。
    for step in run["steps"]:
        progress = step["progress"]
        if "limit_list_evidence" in progress:
            receipt = progress["limit_list_evidence"]
            if not (receipt in ({"version": 1, "error": "invalid_context"},
                                {"version": 1, "error": "observation_failed"})
                    and type(receipt["version"]) is int):
                if not _bound(receipt, run):
                    return "conflicting_identity"
        summary = progress.get("sync_consistency", {})
        if "sync_consistency" in progress and not _bound(summary, run):
            return "conflicting_identity"
        vid = progress.get("verification_run_id")
        if latest_id in (vid, summary.get("verification_run_id")):
            return "reused_verification"
        if "sync_consistency" in progress and (not vid or vid != summary["verification_run_id"]):
            return "conflicting_identity"
        if vid is not None and not _verification_time(step, vid, cutoff):
            return "invalid_verification"
    return ""


def check_attempts(
    session: date, *, first_day: date, cutoff: datetime, inventory: tuple[str, ...],
    records: Mapping[str, bytes | OSError], distinguish_rules: bool = False,
) -> AttemptCheck:
    """按上海本地启动日与观察截止时间核验。清单为两种布局下的相对路径。

    调用方提供范围内所有同步记录原文或读取错误。异日任务也会重写历史派生表，
    仅凭 U/Z 回执无法排除影响，故混合交易日保守拒绝。只报告所给证据的结果。
    """
    if (type(session) is not date or type(first_day) is not date
            or type(cutoff) is not datetime or cutoff.tzinfo is not None
            or not first_day <= session <= cutoff.date()):
        return AttemptCheck("rejected", (), "invalid_scope")
    if (not isinstance(inventory, tuple) or not inventory
            or not all(isinstance(p, str) for p in inventory)
            or not isinstance(records, Mapping) or len(set(inventory)) != len(inventory)
            or set(inventory) != records.keys()):
        return AttemptCheck("rejected", (), "invalid_inventory")

    attempts = {}
    for path in sorted(inventory):
        raw = records[path]
        if not isinstance(raw, bytes):
            return AttemptCheck("rejected", (path,), "unreadable")
        try:
            run = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                             parse_constant=_invalid_number, parse_float=_invalid_number)
            if not _envelope(run, path, first_day, cutoff):
                return AttemptCheck("rejected", (path,), "invalid_attempt")
            if run["session"] != session.isoformat() or run["started_at"][:10] < run["session"]:
                return AttemptCheck("rejected", (path,), "uncertain_session")
            for step in run["steps"]:
                progress = step["progress"]
                if (("limit_list_evidence" in progress and step["table"] != "limit_list_daily")
                        or ({"sync_consistency", "verification_run_id"} & progress.keys()
                            and step["table"] != "metric_checks")):
                    return AttemptCheck("rejected", (path,), "misplaced_evidence")
            identity = (run["started_at"], run["run_id"])
            prior, paths = attempts.setdefault(identity, (run, []))
            paths.append(path)
            # 不能用 Python 字典相等判断，布尔和整数可能比较相等。
            if prior is not run and json.dumps(prior, sort_keys=True) != json.dumps(run, sort_keys=True):
                return AttemptCheck("rejected", tuple(paths), "conflicting_copies")
        except (KeyError, TypeError, ValueError, RecursionError):
            return AttemptCheck("rejected", (path,), "malformed_record")

    ordered = [attempts[key] for key in sorted(attempts)]
    for (earlier, left), (later, right) in zip(ordered, ordered[1:]):
        if earlier["finished_at"] >= later["started_at"]:
            return AttemptCheck("rejected", tuple(left + right), "ambiguous_order")
    latest, paths = ordered[-1]
    try:
        reason = _candidate_error(latest, cutoff)
    except (KeyError, TypeError, ValueError, AttributeError):
        reason = "malformed_evidence"
    if reason:
        if reason == "incompatible_verification_rules" and not distinguish_rules:
            reason = "invalid_verification"
        return AttemptCheck("rejected", tuple(paths), reason)
    vid = latest["steps"][-1]["progress"]["verification_run_id"]
    for earlier, sources in ordered[:-1]:
        try:
            reason = _history_error(earlier, vid, cutoff)
        except (KeyError, TypeError, ValueError, AttributeError):
            reason = "malformed_evidence"
        if reason:
            return AttemptCheck("rejected", tuple(sources + paths), reason)
    # 只从已核验的同一份原文投影。下游不再按路径或 run_id 重取记录。
    summary = latest["steps"][-1]["progress"]["sync_consistency"]
    limits = summary["limits"]
    verified = summary["verification"]
    close = CloseBinding(
        summary["daily_rows"], summary["daily_sha256"], summary["st_sha256"],
        summary["valid_prices"], summary["valid_amounts"], verified["rows"],
        verified["rules_sha256"], verified["results_sha256"],
    )
    return AttemptCheck("candidate_consistent", tuple(paths), run_id=latest["run_id"],
                        started_at=latest["started_at"], session=session,
                        verification_run_id=vid, finished_at=_time(latest["finished_at"]),
                        up=LimitBinding(**limits["U"]), broken=LimitBinding(**limits["Z"]),
                        close=close)
