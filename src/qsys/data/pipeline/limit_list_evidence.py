"""#881 单轮 U/Z 到货与写后回读证据，不判断是否最终收盘批次。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from qsys.data.query import WarehouseQuery
    from qsys.ops.services import ServiceRun


_FIELDS = ("trade_date", "ts_code", "limit", "limit_times", "open_times", "first_time")
_COLUMNS = ("dt", "symbol", "limit_type", "limit_times", "open_times", "first_time")
_TYPES = ("U", "Z")
_CAP = 2500


def _digest(rows: list[tuple]) -> str:
    # 每个类别内证券键唯一。整数和 null 不做字符串化或零填充。
    payload = json.dumps(sorted(rows), separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def _valid_values(symbol, height, opens, first) -> bool:
    if not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol):
        return False
    for value in (height, opens):
        if value is not None and (type(value) is not int or value < 0):
            return False
    # #669 直取 HMMSS / HHMMSS；"0" 表示缺时间，保留原值参与摘要。
    return first is None or (isinstance(first, str) and re.fullmatch(
        r"0|(?:[01]?[0-9]|2[0-3])[0-5][0-9][0-5][0-9]", first) is not None)


def read_limit_rows(day: date, query: WarehouseQuery) -> dict[str, list[tuple]] | None:
    """2A 写后与 2B 同步尾部使用完全相同的键、列和分组。"""
    frame = query.limit_list(None, day, day)
    rows: dict[str, list[tuple]] = {k: [] for k in _TYPES}
    symbols = set()
    for dt, symbol, kind, height, opens, first in frame.select(_COLUMNS).iter_rows():
        if dt != day or kind not in rows or symbol in symbols:
            return None
        symbols.add(symbol)
        rows[kind].append((dt.isoformat(), symbol, kind, height, opens, first))
    return rows


@dataclass(frozen=True)
class _Receipt:
    rows: int
    error: str | None
    sha256: str | None = None


class LimitListEvidence:
    def __init__(self, days: list[date]) -> None:
        self.days = days
        self.receipts: dict[tuple[date, str], _Receipt] = {}
        self.contaminated: set[date] = set()
        self.invalid = False

    def observe(self, params: dict, data: dict) -> None:
        """在 zip、类型转换和多日拼接前独立计算期望。异常时拒绝整轮。"""
        try:
            # 即使 has_more=False，带筛选或 offset 的末页也不能代表当日全集。
            if set(params) != {"trade_date", "limit_type"}:
                self.invalid = True
                return
            day = date.fromisoformat(params["trade_date"])
            kind = params["limit_type"]
            key = (day, kind)
            if (day not in self.days or params["trade_date"] != day.strftime("%Y%m%d")
                    or kind not in _TYPES or key in self.receipts):
                self.invalid = True
                return
            self.receipts[key] = self._receipt(day, kind, data)
        except Exception:
            self.invalid = True

    def _receipt(self, day: date, kind: str, data: dict) -> _Receipt:
        fields, items = data.get("fields"), data.get("items")
        if not isinstance(items, list):
            self.invalid = True
            return _Receipt(0, "invalid_items")
        count = len(items)
        if not count:
            return _Receipt(0, "empty")
        if (not isinstance(fields, list) or not all(isinstance(f, str) and f for f in fields)
                or len(set(fields)) != len(fields) or not set(_FIELDS).issubset(fields)
                or any(not isinstance(row, list) or len(row) != len(fields) for row in items)):
            self.invalid = True
            return _Receipt(count, "invalid_shape")

        positions = [fields.index(f) for f in _FIELDS]
        error = "pagination" if count >= _CAP or data.get("has_more") is not False else None
        rows = []
        symbols = set()
        for item in items:
            raw_day, symbol, actual, height, opens, first = (item[i] for i in positions)
            # 与 tushare_reference._date_expr 一致，错日行可能落入另一回补分区。
            normalized = raw_day.replace("-", "")
            if not re.fullmatch(r"[0-9]{8}", normalized):
                self.invalid = True
                return _Receipt(count, "invalid_date")
            source_day = date.fromisoformat(normalized)
            if raw_day not in (normalized, source_day.isoformat()):
                error = "invalid_date"
            if source_day != day:
                self.contaminated.update((day, source_day))
                error = "wrong_day"
            if actual != kind:
                error = "wrong_type"
            if not _valid_values(symbol, height, opens, first):
                error = "invalid_value"
            if error is None:
                if symbol in symbols:
                    error = "duplicate"
                symbols.add(symbol)
                rows.append((day.isoformat(), symbol, kind, height, opens, first))
        return _Receipt(count, error, None if error else _digest(rows))

    def _readback(self, day: date, query: WarehouseQuery) -> str | None:
        rows = read_limit_rows(day, query)
        if rows is None:
            return "unexpected_or_duplicate_key"
        for kind, values in rows.items():
            expected = self.receipts[day, kind]
            if expected.rows != len(values) or expected.sha256 != _digest(values):
                return "readback_mismatch"
        return None

    def progress(self, run: ServiceRun, query: WarehouseQuery) -> dict:
        # 目标日及最多四个回补日。
        if (not 1 <= len(self.days) <= 5 or run.session != self.days[-1]
                or run.service != "tushare-sync"
                or not re.fullmatch(r"tushare-sync-[0-9]{6}-[0-9]{1,12}", run.run_id)):
            return {"limit_list_evidence": {"version": 1, "error": "invalid_context"}}

        days = {}
        incomplete = self.invalid or len(self.receipts) != 2 * len(self.days)
        for day in self.days:
            requests = {}
            for kind in _TYPES:
                receipt = self.receipts.get((day, kind), _Receipt(0, "missing"))
                requests[kind] = {"rows": receipt.rows, "error": receipt.error,
                                  "sha256": receipt.sha256}
            if incomplete:
                error = "incomplete_observation"
            elif day in self.contaminated:
                error = "cross_day"
            elif any(r["error"] for r in requests.values()):
                error = "request_rejected"
            else:
                error = self._readback(day, query)
            days[day.isoformat()] = {"requests": requests, "error": error}
        result = {"limit_list_evidence": {
            "version": 1, "run_id": run.run_id,
            "started_at": run.started_at.isoformat(timespec="seconds"),
            "session": run.session.isoformat(), "days": days,
        }}
        json.dumps(result, allow_nan=False)
        return result
