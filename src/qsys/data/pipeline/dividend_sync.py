"""固定窗口送配快照：完整性验收后仅追加，既有事件冲突时整批拒绝。"""
from __future__ import annotations

import csv
from collections.abc import Callable
import hashlib
import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic

import polars as pl
import pyarrow.parquet as pq

from qsys.data import schema
from qsys.data.pipeline.dividends import DIVIDEND_SCHEMA
from qsys.data.providers.tushare_client import TushareClient
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.data.windows_data_transport import WindowsDataTransport


def _sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def validate_snapshot(directory: Path, *, symbols: list[str], start: date,
                      end: date, run_id: str) -> pl.DataFrame:
    """不以子进程exit0替代逐证券完整响应、身份、schema和真实值检查。"""
    if {p.name for p in directory.iterdir()} != {"events.parquet", "result.json"}:
        raise ValueError("unexpected dividend bundle inventory")
    result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
    identity = {"protocol": "qsys-dividends-v2", "symbols": symbols,
                "start": start.strftime("%Y%m%d"), "end": end.strftime("%Y%m%d"),
                "run_id": run_id}
    if any(result.get(k) != v for k, v in identity.items()):
        raise ValueError("dividend snapshot identity mismatch")
    if not symbols or len(symbols) != len(set(symbols)):
        raise ValueError("empty/duplicate dividend universe")
    path = directory / "events.parquet"
    if _sha(path) != result.get("sha256"):
        raise ValueError("dividend snapshot digest mismatch")
    arrow = pq.read_table(path)
    if not arrow.schema.equals(DIVIDEND_SCHEMA):
        raise ValueError("dividend snapshot schema mismatch")
    if type(result.get("rows")) is not int or result["rows"] != arrow.num_rows:
        raise ValueError("dividend snapshot row count mismatch")
    receipts = result.get("receipts")
    if not isinstance(receipts, list) or [r.get("symbol") for r in receipts] != symbols:
        raise ValueError("dividend snapshot coverage mismatch")
    counts = dict.fromkeys(symbols, 0)
    seen = set()
    for row in arrow.to_pylist():
        symbol, stamp = row["symbol"], row["ex_date"]
        if symbol not in counts or stamp is None or not start <= stamp <= end:
            raise ValueError("dividend event outside requested scope")
        key = (symbol, stamp)
        if key in seen:
            raise ValueError("duplicate dividend event")
        seen.add(key)
        counts[symbol] += 1
        if any(row[n] is None or not math.isfinite(row[n]) for n in DIVIDEND_SCHEMA.names[2:]):
            raise ValueError("incomplete/nonfinite dividend event")
    for receipt in receipts:
        rows = counts[receipt["symbol"]]
        if (type(receipt.get("rows")) is not int or receipt["rows"] != rows
                or receipt.get("null_cells") != 0
                or receipt.get("status") != ("done" if rows else "empty")):
            raise ValueError("dividend source receipt incomplete")
    return pl.from_arrow(arrow).select(schema.CORPORATE_ACTIONS.names)


def append_events(warehouse: Warehouse, fresh: pl.DataFrame) -> int:
    """同键同值幂等；任何旧值冲突整批拒绝，不自动覆盖旧事实。"""
    old = WarehouseQuery(warehouse).corporate_actions()
    keys = ["symbol", "ex_date"]
    if fresh.select(keys).is_duplicated().any():
        raise ValueError("duplicate incoming dividend event")
    if old.select(keys).is_duplicated().any():
        raise ValueError("duplicate existing dividend event")
    joined = old.join(fresh, on=keys, how="inner", suffix="_incoming")
    values = schema.CORPORATE_ACTIONS.names[2:]
    if joined.filter(pl.any_horizontal([
        ~pl.col(n).eq_missing(pl.col(n + "_incoming")) for n in values
    ])).height:
        raise ValueError("existing dividend event conflicts; explicit review required")
    added = fresh.join(old.select(keys), on=keys, how="anti")
    if added.height:
        merged = pl.concat([old, added], how="vertical")
        warehouse.write("corporate_actions", merged.to_arrow().cast(schema.CORPORATE_ACTIONS))
    return added.height


_CASH_FIELDS = (
    "ts_code", "ann_date", "div_proc",
    "cash_div", "cash_div_tax",
    "stk_div", "stk_bo_rate", "stk_co_rate",
    "ex_date", "pay_date",
)
_REGULAR_WINDOW_MAX_DAYS = 31
_DEFERRED_WINDOW_HARD_MAX_DAYS = 90
_RUN_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
_DIVIDEND_JOB_RE = re.compile(r"dividend_[0-9]{8}_[A-Za-z0-9_-]{1,100}")


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_json_exclusive(path: Path, payload: dict, *, fsync_parent: bool = False) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    if fsync_parent:
        _fsync_dir(path.parent)


def _validate_dividend_run_identity(run_id: str, end: date) -> tuple[str, str]:
    """前置校验 run_id 与派生 job 均满足 Windows data_gateway 契约。"""
    if type(run_id) is not str or not _RUN_ID_RE.fullmatch(run_id):
        raise ValueError("invalid dividend run identity")
    job = f"dividend_{end:%Y%m%d}_{run_id}"
    if not _DIVIDEND_JOB_RE.fullmatch(job):
        raise ValueError("invalid dividend job identity")
    return run_id, job


def _validate_dividend_segments(
    segments: list[tuple[date, date]],
    *,
    start: date,
    end: date,
    max_span_days: int = _REGULAR_WINDOW_MAX_DAYS,
) -> None:
    """消费侧显式断言分段闭区间连续、无重叠、无缺口且单段不超过网关上限。"""
    if not segments or segments[0][0] != start or segments[-1][1] != end:
        raise ValueError("dividend segments do not cover requested window")
    for idx, (seg_start, seg_end) in enumerate(segments):
        if seg_start > seg_end or (seg_end - seg_start).days > max_span_days:
            raise ValueError("dividend segment exceeds allowed span")
        if idx > 0 and seg_start != segments[idx - 1][1] + timedelta(days=1):
            raise ValueError("dividend segments must be contiguous and non-overlapping")


def split_dividend_windows(
    start: date,
    end: date,
    *,
    max_span_days: int = _REGULAR_WINDOW_MAX_DAYS,
) -> list[tuple[date, date]]:
    """将 [start, end] 切分为连续、无重叠、单段跨度 <= max_span_days 的闭区间列表（#871）。"""
    if (not isinstance(start, date) or isinstance(start, datetime)
            or not isinstance(end, date) or isinstance(end, datetime)):
        raise ValueError("dividend window bounds must be date instances")
    if start > end:
        raise ValueError("dividend window start must not exceed end")
    if type(max_span_days) is not int or max_span_days < 1 or max_span_days > _REGULAR_WINDOW_MAX_DAYS:
        raise ValueError(
            f"max_span_days must be an int in [1, {_REGULAR_WINDOW_MAX_DAYS}]"
        )
    segments: list[tuple[date, date]] = []
    cur = start
    while cur <= end:
        seg_end = min(end, cur + timedelta(days=max_span_days))
        segments.append((cur, seg_end))
        cur = seg_end + timedelta(days=1)
    _validate_dividend_segments(segments, start=start, end=end, max_span_days=max_span_days)
    return segments


def validate_max_deferred_gap_days(days: int) -> int:
    """统一校验暂缓分红显式恢复窗口：拒绝 bool、低于默认 31 天或超过 90 天上限。"""
    if type(days) is not int or days < _REGULAR_WINDOW_MAX_DAYS or days > _DEFERRED_WINDOW_HARD_MAX_DAYS:
        raise ValueError(
            f"max_deferred_gap_days must be an int in "
            f"[{_REGULAR_WINDOW_MAX_DAYS}, {_DEFERRED_WINDOW_HARD_MAX_DAYS}]"
        )
    return days


def _audit_value(value: object) -> object:
    """显式规范化审计字段，确保非有限浮点或非 JSON 原生对象不导致收据序列化失败。"""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            return {"nonfinite_float": repr(value)}
        return value
    try:
        rendered = repr(value)
    except Exception:
        rendered = "<unrepresentable>"
    return {"non_json_value": rendered, "type": type(value).__name__}


def _strict_finite_number(value: object) -> float | None:
    """严格有限数值解析：显式排除 bool、字符串、非有限浮点与超精度整数。"""
    if type(value) not in (int, float):
        return None
    try:
        as_float = float(value)
    except OverflowError:
        return None
    if not math.isfinite(as_float) or as_float != value:
        return None
    return as_float


_MAX_PURE_STOCK_RATIO = 10.0  # A 股单次每股送转上限（10 送转 100），拦截异常极大失真值


def _is_confirmed_pure_stock_zero_cash(match: dict, qmt_row: dict) -> bool:
    """双源交叉证实纯送转/零现金派息（#869）：任一条件不满足仍 fail-closed 暂缓。

    生产实测 Tushare 纯转增实施行（如 603596.SH 2026-11-10）为
    stk_div=0.42, stk_bo_rate=None, stk_co_rate=0.42, cash_div=None, cash_div_tax=None, pay_date=None；
    允许单侧送股/转增率为 None，但另一侧必须显式非空且加和与 stk_div 严格一致。
    """
    if match.get("cash_div_tax") is not None:
        return False
    cash_div = match.get("cash_div")
    if cash_div is not None:
        cash_div_num = _strict_finite_number(cash_div)
        if cash_div_num is None or cash_div_num != 0.0:
            return False
    pay_date = match.get("pay_date")
    if pay_date is not None and (type(pay_date) is not str or pay_date != ""):
        return False
    stk_div = _strict_finite_number(match.get("stk_div"))
    if stk_div is None or stk_div <= 0.0 or stk_div > _MAX_PURE_STOCK_RATIO:
        return False
    bo_raw, co_raw = match.get("stk_bo_rate"), match.get("stk_co_rate")
    if bo_raw is None and co_raw is None:
        return False
    bo = 0.0 if bo_raw is None else _strict_finite_number(bo_raw)
    co = 0.0 if co_raw is None else _strict_finite_number(co_raw)
    if bo is None or co is None or bo < 0.0 or co < 0.0:
        return False
    if not math.isclose(stk_div, bo + co, rel_tol=1e-9, abs_tol=1e-6):
        return False
    qmt_cash = _strict_finite_number(qmt_row.get("cash_per_share"))
    qmt_stock = _strict_finite_number(qmt_row.get("stock_per_share"))
    if qmt_cash is None or qmt_cash != 0.0:
        return False
    if qmt_stock is None or qmt_stock <= 0.0 or qmt_stock > _MAX_PURE_STOCK_RATIO:
        return False
    return math.isclose(qmt_stock, stk_div, rel_tol=1e-9, abs_tol=1e-6)


def prepare_cash_source(work_root: Path, *, cash_source: str,
                        cash_client: TushareClient | None, run_id: str) -> None:
    """策略绑定独立于成功导入收据；兼容基线在任何外部调用前拒绝静默换回。"""
    if cash_source not in {"qmt", "tushare"} or (cash_source == "tushare" and cash_client is None):
        raise ValueError("explicit supported dividend cash source and client required")
    root = work_root / "dividends"
    policy = root / "cash-source-policy.json"
    if policy.exists():
        record = json.loads(policy.read_text(encoding="utf-8"))
        if (record.get("protocol") != "qsys-dividend-cash-policy-v1"
                or record.get("cash_source") != "tushare"):
            raise ValueError("invalid dividend cash policy binding")
        if cash_source != "tushare":
            raise ValueError("dividend cash source cannot silently revert to QMT")
    checkpoint = root / "last-imported.json"
    if checkpoint.exists():
        imported = json.loads(checkpoint.read_text(encoding="utf-8"))
        if imported.get("protocol") != "qsys-dividend-import-v1":
            raise ValueError("invalid dividend checkpoint")
        # 已发布v1旧协议固定使用QMT；这是版本契约，不以缺失字段猜市场数据。
        previous_source = imported.get("cash_source", "qmt")
        if previous_source not in {"qmt", "tushare"}:
            raise ValueError("invalid dividend cash checkpoint")
        if previous_source == "tushare" and cash_source != "tushare":
            raise ValueError("dividend cash source cannot silently revert to QMT")
    if cash_source == "tushare" and not policy.exists():
        root.mkdir(parents=True, exist_ok=True)
        with policy.open("x", encoding="utf-8") as handle:
            json.dump({"protocol": "qsys-dividend-cash-policy-v1", "cash_source": "tushare",
                       "requested_at": datetime.now(timezone.utc).isoformat(), "run_id": run_id}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        for directory in (root, root.parent):
            _fsync_dir(directory)


def select_tushare_cash(fresh: pl.DataFrame, *, client: TushareClient,
                        audit_dir: Path, run_id: str,
                        qmt_sha256: str,
                        source_segments: list[dict] | None = None) -> tuple[pl.DataFrame, list[dict]]:
    """独立保存现金直取收据；返回（可入库事件，暂缓事件）。

    Tushare 上游缺值、重复、非实施或请求失败只暂缓对应事件（#636）：审计候选保留
    null，不补值、不回退 QMT 现金；其余事件照常入库，暂缓事件由后续运行回查。
    """
    if fresh.select("symbol", "ex_date").is_duplicated().any():
        raise ValueError("duplicate incoming dividend event")
    rows = fresh.to_dicts()
    selected = [None] * len(rows)
    issues = []
    receipts = audit_dir / "cash-source.jsonl"
    with receipts.open("x", encoding="utf-8") as handle:
        def record(value: dict) -> None:
            handle.write(json.dumps({"observed_at": datetime.now(timezone.utc).isoformat(), **value},
                                    ensure_ascii=False, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

        header = {"protocol": "qsys-dividend-cash-v1", "run_id": run_id,
                  "source": "tushare.dividend.cash_div_tax", "qmt_sha256": qmt_sha256,
                  "validation_scope": "cash_selection_only"}
        if source_segments:
            header["source_segments"] = source_segments
        record(header)
        deadline = monotonic() + 120
        for index, row in enumerate(rows):
            symbol, stamp = row["symbol"], row["ex_date"].strftime("%Y%m%d")
            if monotonic() >= deadline:
                record({"symbol": symbol, "ex_date": stamp, "error": "cash_source_deadline_exceeded"})
                issues.extend((rest, "cash_source_deadline_exceeded")
                              for rest in range(index, len(rows)))
                break
            try:
                response = client.call("dividend", {"ts_code": symbol, "ex_date": stamp},
                                       ",".join(_CASH_FIELDS))
                raw = [{key: value.get(key) for key in _CASH_FIELDS} for value in response]
            except Exception as exc:
                # 私有配置/HTTP异常可能包含输入或凭据，只保留类型，禁止外传原消息。
                record({"symbol": symbol, "ex_date": stamp,
                        "error_type": type(exc).__name__})
                issues.extend((rest, "cash_source_request_failed")
                              for rest in range(index, len(rows)))
                break
            # 非有限数与非 JSON 原生对象用带类型的审计表示保留，不能生成非标准 JSON 或写成业务 0。
            audited = [{key: _audit_value(value) for key, value in values.items()} for values in raw]
            record({"symbol": symbol, "ex_date": stamp, "rows": audited})
            matches = [
                value for value in raw
                if type(value["ts_code"]) is str and value["ts_code"] == symbol
                and type(value["ex_date"]) is str and value["ex_date"] == stamp
                and type(value["div_proc"]) is str and value["div_proc"] == "实施"
            ]
            if len(matches) != 1:
                issues.append((index, "cash_implementation_missing_or_ambiguous"))
                continue
            cash = matches[0]["cash_div_tax"]
            if cash is None:
                if _is_confirmed_pure_stock_zero_cash(matches[0], row):
                    selected[index] = 0.0
                    record({"symbol": symbol, "ex_date": stamp, "pure_stock_zero_cash_confirmed": True,
                            "stk_div": matches[0]["stk_div"], "qmt_stock_per_share": row["stock_per_share"]})
                else:
                    issues.append((index, "cash_value_missing"))
            else:
                cash_num = _strict_finite_number(cash)
                if cash_num is not None and cash_num >= 0.0:
                    selected[index] = 0.0 if cash_num == 0.0 else cash_num
                else:
                    issues.append((index, "cash_value_invalid"))
        candidate = fresh.with_columns(pl.Series("cash_per_share", selected, dtype=pl.Float64))
        with (audit_dir / "cash-selected.parquet").open("xb") as output:
            pq.write_table(candidate.to_arrow().cast(schema.CORPORATE_ACTIONS), output)
            output.flush()
            os.fsync(output.fileno())
        deferred = [{"symbol": rows[index]["symbol"],
                     "ex_date": rows[index]["ex_date"].isoformat(), "issue": issue}
                    for index, issue in issues]
        record({"status": "deferred" if deferred else "accepted", "rows": candidate.height,
                "null_cash_cells": candidate["cash_per_share"].null_count(),
                "deferred": deferred})
    held = {index for index, _ in issues}
    keep = [index not in held for index in range(candidate.height)]
    accepted = candidate.filter(pl.Series(keep, dtype=pl.Boolean)) if held else candidate
    if accepted["cash_per_share"].null_count():
        raise AssertionError("accepted dividend cash must be complete")
    return accepted, deferred


def import_window(day: date, initial_start: date, checkpoint: Path, *,
                  max_deferred_gap_days: int = _REGULAR_WINDOW_MAX_DAYS) -> date:
    """以成功导入窗口而非最后事件日期续采，回看7天并拒绝超出协议窗口的断流。

    常规续采主断流上限始终固定 31 天；仅当显式传入 ``max_deferred_gap_days`` 时，
    允许暂缓事件（``deferred_cash``）的回查跨度在受控上限内单独放宽（#869）。
    """
    validate_max_deferred_gap_days(max_deferred_gap_days)
    previous = initial_start
    if checkpoint.exists():
        record = json.loads(checkpoint.read_text(encoding="utf-8"))
        if record.get("protocol") != "qsys-dividend-import-v1":
            raise ValueError("invalid dividend checkpoint")
        if record.get("initial_start") != initial_start.isoformat():
            raise ValueError("dividend initial scope changed")
        previous = date.fromisoformat(record["end"])
        deferred = [date.fromisoformat(item["ex_date"]) for item in record.get("deferred_cash", [])]
    else:
        deferred = []
    if previous > day or initial_start > day:
        raise ValueError("dividend import cannot move backwards")
    regular_start = max(initial_start, previous - timedelta(days=7))
    if (day - regular_start).days > _REGULAR_WINDOW_MAX_DAYS:
        raise ValueError("dividend gap exceeds approved window; explicit recovery required")
    deferred_starts = [max(initial_start, value) for value in deferred]
    if any((day - value).days > max_deferred_gap_days for value in deferred_starts):
        raise ValueError("dividend gap exceeds approved window; explicit recovery required")
    return min([regular_start, *deferred_starts])


def dividend_universe(instruments: pl.DataFrame, actions: pl.DataFrame,
                      start: date) -> tuple[list[str], list[dict]]:
    """原生身份保持；非原生历史身份只按直取退市日期排除，不做别名映射。"""
    if instruments["symbol"].is_duplicated().any():
        raise ValueError("duplicate dividend instrument identity")
    metadata = {row["symbol"]: row for row in instruments.to_dicts()}
    symbols, excluded = [], []
    for symbol in set(metadata) | set(actions["symbol"].to_list()):
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("invalid dividend identity")
        if re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol):
            symbols.append(symbol)
            continue
        row = metadata.get(symbol)
        if row is None or row["delist_date"] is None or row["delist_date"] >= start:
            raise ValueError("non-native dividend identity requires explicit source verification")
        excluded.append({"symbol": symbol, "delist_date": row["delist_date"].isoformat(),
                         "as_of": row["as_of"].isoformat() if row["as_of"] is not None else None})
    if not symbols:
        raise ValueError("empty dividend universe")
    return sorted(symbols), sorted(excluded, key=lambda row: row["symbol"])


def _write_manifest(path: Path, symbols: list[str], end: date) -> str:
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["symbol", "dt"])
        writer.writerows((symbol, end.isoformat()) for symbol in symbols)
        handle.flush()
        os.fsync(handle.fileno())
    return _sha(path)


def _fetch_and_validate_segment(
    *,
    transport: WindowsDataTransport,
    script: Path,
    symbols: list[str],
    seg_start: date,
    seg_end: date,
    seg_run_id: str,
    seg_job: str,
    seg_manifest: Path,
    seg_requested_path: Path,
    seg_requested_payload: dict,
    seg_bundle_dir: Path,
) -> tuple[pl.DataFrame, str]:
    """单段与多段共用抓取链：prepare -> 落盘 requested.json -> run_snapshot -> receive -> validate_snapshot。"""
    transport.prepare(seg_job, seg_manifest)
    # Persist intent before any download RPC. A timeout/connection error exits;
    # only the strictly identified preauthentication reset may be retried.
    _write_json_exclusive(seg_requested_path, seg_requested_payload, fsync_parent=True)
    transport.run_snapshot(seg_job, script, seg_run_id, seg_start, seg_end, timeout=900)
    transport.receive(seg_job, seg_bundle_dir)
    frame = validate_snapshot(
        seg_bundle_dir, symbols=symbols, start=seg_start, end=seg_end, run_id=seg_run_id,
    )
    return frame, _sha(seg_bundle_dir / "events.parquet")


def _merge_and_persist_segments(
    frames: list[pl.DataFrame], merged_parquet: Path,
) -> tuple[pl.DataFrame, str]:
    """多段合并为 6 列 CORPORATE_ACTIONS，独占落盘并回读验证 schema、行数与摘要。"""
    non_empty = [frame for frame in frames if frame.height > 0]
    if not non_empty:
        fresh = pl.from_arrow(schema.CORPORATE_ACTIONS.empty_table())
    else:
        fresh = pl.concat(non_empty, how="vertical")
        if fresh.select("symbol", "ex_date").is_duplicated().any():
            raise ValueError("duplicate incoming dividend event")
        fresh = fresh.sort(["symbol", "ex_date"])
    merged_parquet.parent.mkdir(parents=True, exist_ok=False)
    table = fresh.to_arrow().cast(schema.CORPORATE_ACTIONS)
    with merged_parquet.open("xb") as output:
        pq.write_table(table, output)
        output.flush()
        os.fsync(output.fileno())
    _fsync_dir(merged_parquet.parent)
    read_back = pq.read_table(merged_parquet)
    if not read_back.schema.equals(schema.CORPORATE_ACTIONS) or read_back.num_rows != fresh.height:
        raise ValueError("merged dividend snapshot verification failed")
    return fresh, _sha(merged_parquet)


def sync_dividends(warehouse: Warehouse, day: date, *, initial_start: date,
                   work_root: Path, transport: WindowsDataTransport,
                   script: Path, run_id: str, cash_source: str = "qmt",
                   cash_client: TushareClient | None = None,
                   max_deferred_gap_days: int = _REGULAR_WINDOW_MAX_DAYS,
                   warn: Callable[[str], None] | None = None) -> int:
    """调用方持实际warehouse写锁；不重发run，不自动恢复未知送达请求。

    Tushare 现金暂缓的事件不入库，记入检查点并通过 ``warn`` 报告（#636）。
    当显式放宽 ``max_deferred_gap_days > 31`` 且实际区间跨度超过 31 天时，
    客户端按 <= 31 天连续子窗口分段请求 Windows data_gateway 并逐段校验合并（#871）。
    """
    validate_max_deferred_gap_days(max_deferred_gap_days)
    _, job = _validate_dividend_run_identity(run_id, day)
    root = work_root / "dividends"
    checkpoint = root / "last-imported.json"
    start = import_window(day, initial_start, checkpoint, max_deferred_gap_days=max_deferred_gap_days)
    segments = split_dividend_windows(start, day)
    _validate_dividend_segments(segments, start=start, end=day)
    segmented = len(segments) > 1
    segment_specs: list[dict] = []
    if segmented:
        for idx, (seg_start, seg_end) in enumerate(segments, start=1):
            seg_run_id, seg_job = _validate_dividend_run_identity(f"{run_id}_s{idx}", seg_end)
            segment_specs.append({
                "index": idx,
                "start": seg_start,
                "end": seg_end,
                "run_id": seg_run_id,
                "job": seg_job,
            })
    prepare_cash_source(work_root, cash_source=cash_source, cash_client=cash_client, run_id=run_id)
    query = WarehouseQuery(warehouse)
    symbols, excluded = dividend_universe(query.instruments(), query.corporate_actions(), start)
    digest = _sha(script)
    probe = transport.probe()
    if probe.get("scripts", {}).get("dividend") != digest:
        raise ValueError("dividend downloader is not approved")
    work = root / job
    work.mkdir(parents=True, exist_ok=False)
    scope_payload = {
        "start": start.isoformat(),
        "end": day.isoformat(),
        "symbols": symbols,
        "excluded_retired_catalog_identities": excluded,
    }
    if segmented:
        scope_payload["segments"] = [
            {
                "index": spec["index"],
                "start": spec["start"].isoformat(),
                "end": spec["end"].isoformat(),
                "run_id": spec["run_id"],
                "job": spec["job"],
            }
            for spec in segment_specs
        ]
    scope = work / "scope.json"
    _write_json_exclusive(scope, scope_payload, fsync_parent=True)
    scope_sha256 = _sha(scope)

    segment_records: list[dict] = []
    if not segmented:
        manifest = work / "manifest.csv"
        manifest_sha256 = _write_manifest(manifest, symbols, day)
        intent = {
            "run_id": run_id,
            "job": job,
            "start": start.isoformat(),
            "end": day.isoformat(),
            "script_sha256": digest,
            "cash_source": cash_source,
            "manifest_sha256": manifest_sha256,
            "scope_sha256": scope_sha256,
        }
        destination = work / "bundle"
        fresh, bundle_sha256 = _fetch_and_validate_segment(
            transport=transport,
            script=script,
            symbols=symbols,
            seg_start=start,
            seg_end=day,
            seg_run_id=run_id,
            seg_job=job,
            seg_manifest=manifest,
            seg_requested_path=work / "requested.json",
            seg_requested_payload=intent,
            seg_bundle_dir=destination,
        )
    else:
        prepared_specs: list[dict] = []
        for spec in segment_specs:
            seg_dir = work / f"segment_{spec['index']:02d}"
            seg_dir.mkdir(parents=True, exist_ok=False)
            seg_manifest = seg_dir / "manifest.csv"
            seg_manifest_sha256 = _write_manifest(seg_manifest, symbols, spec["end"])
            prepared_specs.append({
                **spec,
                "dir": seg_dir,
                "manifest": seg_manifest,
                "manifest_sha256": seg_manifest_sha256,
            })
        intent = {
            "run_id": run_id,
            "job": job,
            "start": start.isoformat(),
            "end": day.isoformat(),
            "script_sha256": digest,
            "cash_source": cash_source,
            "scope_sha256": scope_sha256,
            "segments": [
                {
                    "index": spec["index"],
                    "start": spec["start"].isoformat(),
                    "end": spec["end"].isoformat(),
                    "run_id": spec["run_id"],
                    "job": spec["job"],
                    "manifest_sha256": spec["manifest_sha256"],
                }
                for spec in prepared_specs
            ],
        }
        _write_json_exclusive(work / "requested.json", intent, fsync_parent=True)
        seg_frames: list[pl.DataFrame] = []
        for spec in prepared_specs:
            seg_intent = {
                "run_id": spec["run_id"],
                "parent_run_id": run_id,
                "job": spec["job"],
                "segment_index": spec["index"],
                "start": spec["start"].isoformat(),
                "end": spec["end"].isoformat(),
                "script_sha256": digest,
                "cash_source": cash_source,
                "manifest_sha256": spec["manifest_sha256"],
                "scope_sha256": scope_sha256,
            }
            seg_frame, seg_source_sha256 = _fetch_and_validate_segment(
                transport=transport,
                script=script,
                symbols=symbols,
                seg_start=spec["start"],
                seg_end=spec["end"],
                seg_run_id=spec["run_id"],
                seg_job=spec["job"],
                seg_manifest=spec["manifest"],
                seg_requested_path=spec["dir"] / "requested.json",
                seg_requested_payload=seg_intent,
                seg_bundle_dir=spec["dir"] / "bundle",
            )
            seg_frames.append(seg_frame)
            segment_records.append({
                "index": spec["index"],
                "start": spec["start"].isoformat(),
                "end": spec["end"].isoformat(),
                "run_id": spec["run_id"],
                "job": spec["job"],
                "manifest_sha256": spec["manifest_sha256"],
                "rows": seg_frame.height,
                "source_bundle_sha256": seg_source_sha256,
            })
        destination = work / "bundle"
        fresh, bundle_sha256 = _merge_and_persist_segments(
            seg_frames, destination / "events.parquet",
        )

    cash_evidence = {}
    deferred: list[dict] = []
    if cash_source == "tushare":
        fresh, deferred = select_tushare_cash(
            fresh, client=cash_client, audit_dir=work,
            run_id=run_id, qmt_sha256=bundle_sha256,
            source_segments=segment_records if segmented else None)
        cash_evidence = {"cash_receipts_sha256": _sha(work / "cash-source.jsonl"),
                         "cash_selected_sha256": _sha(work / "cash-selected.parquet")}
    rows = append_events(warehouse, fresh)
    record = {**intent, "protocol": "qsys-dividend-import-v1",
              "initial_start": initial_start.isoformat(), "added": rows,
              "cash_source": cash_source, **cash_evidence, "deferred_cash": deferred,
              "bundle_sha256": bundle_sha256}
    if segmented:
        record["segments"] = segment_records
    temporary = root / f".last-imported-{run_id}.tmp"
    _write_json_exclusive(temporary, record)
    os.replace(temporary, checkpoint)
    _fsync_dir(root)
    if deferred and warn is not None:
        shown = "、".join(f"{d['symbol']} {d['ex_date']} {d['issue']}" for d in deferred[:10])
        more = f" 等 {len(deferred)} 条" if len(deferred) > 10 else ""
        warn(f"Tushare 现金上游缺陷，暂缓 {len(deferred)} 条事件入库（下次运行回查）：{shown}{more}")
    return rows
