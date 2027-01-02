"""Fail-closed path security, 0644 atomic writes, and SHA-256 premarket hash chain.

Shared across prepare (09:00), live strategy (09:15-15:00), settle (20:10), and Web readers.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BJ_TZ = ZoneInfo("Asia/Shanghai")
PREMARKET_CUTOFF = time(9, 25, 0)
GENESIS_HASH = "0" * 64


class ShadowPathError(RuntimeError):
    """Raised when a managed path violates symlink or containment invariants."""


class PremarketChainError(RuntimeError):
    """Raised when the premarket snapshot or hash chain fails fail-closed verification."""


def _reject_symlink_chain(root: Path, target: Path) -> None:
    """Ensure neither root nor any component between root and target is a symlink."""
    if root.is_symlink():
        raise ShadowPathError(f"受管根目录禁止为软链接: {root}")
    if root.exists() and not root.is_dir():
        raise ShadowPathError(f"受管根目录不是有效目录: {root}")
    for parent in root.parents:
        if parent.is_symlink():
            # Allow OS-level system symlinks like /var -> /private/var on macOS only outside managed root
            break
    rel = target.relative_to(root)
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ShadowPathError(f"受管路径禁止包含软链接: {cur}")


def validate_managed_path(root: Path, rel_path: str | Path) -> Path:
    """Resolve rel_path strictly inside root without allowing traversal or symlinks."""
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise ShadowPathError(f"非法的相对路径: {rel_path}")
    target = root / rel
    _reject_symlink_chain(root, target)
    return target


def ensure_safe_dir(root: Path, *parts: str) -> Path:
    if root.is_symlink():
        raise ShadowPathError(f"受管根目录禁止为软链接: {root}")
    if root.exists() and not root.is_dir():
        raise ShadowPathError(f"受管根目录不是有效目录: {root}")
    root.mkdir(parents=True, exist_ok=True)
    cur = root
    for part in parts:
        if not part or "/" in part or "\\" in part or part in (".", ".."):
            raise ShadowPathError(f"非法子目录名: {part!r}")
        cur = cur / part
        if cur.is_symlink():
            raise ShadowPathError(f"受管目录禁止为软链接: {cur}")
        cur.mkdir(exist_ok=True)
    return cur


def compute_payload_sha256(payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def atomic_write_json(root: Path, rel_path: str | Path, payload: Any) -> Path:
    """Atomically write JSON with fsync + chmod 0o644 + os.replace."""
    target = validate_managed_path(root, rel_path)
    parent = target.parent
    if root.is_symlink():
        raise ShadowPathError(f"受管根目录禁止为软链接: {root}")
    parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_chain(root, target)

    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def append_jsonl_safe(root: Path, rel_path: str | Path, record: dict[str, Any]) -> Path:
    """Append one JSON line safely (rejects symlink, enforces 0o644 and fsync)."""
    target = validate_managed_path(root, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_chain(root, target)
    line = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, 0o644)
    try:
        os.write(fd, line)
        os.fsync(fd)
        os.chmod(target, 0o644)
    finally:
        os.close(fd)
    return target


def read_json_safe(root: Path, rel_path: str | Path) -> dict[str, Any] | None:
    """Read a JSON object inside root; returns None if missing, raises on symlink."""
    target = validate_managed_path(root, rel_path)
    if not target.exists():
        return None
    if not target.is_file():
        raise ShadowPathError(f"目标不是普通文件: {target}")
    raw = target.read_text(encoding="utf-8")
    if not raw.strip():
        raise ValueError(f"空 JSON 文件: {target}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"JSON 根节点必须为对象: {target}")
    return data


def read_jsonl_safe(root: Path, rel_path: str | Path) -> list[dict[str, Any]]:
    target = validate_managed_path(root, rel_path)
    if not target.exists():
        return []
    if not target.is_file():
        raise ShadowPathError(f"目标不是普通文件: {target}")
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        obj = json.loads(stripped)
        if not isinstance(obj, dict):
            raise ValueError(f"JSONL 第 {lineno} 行不是对象: {target}")
        out.append(obj)
    return out


def _parse_cst_datetime(iso_text: str) -> datetime:
    dt = datetime.fromisoformat(iso_text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BJ_TZ)
    return dt.astimezone(BJ_TZ)


def append_premarket_chain(
    root: Path,
    *,
    session: date,
    frozen_at: datetime,
    snapshot_payload: dict[str, Any],
    chain_rel_path: str = "premarket_chain.jsonl",
) -> dict[str, Any]:
    """Append a tamper-evident hash chain entry for a premarket snapshot."""
    frozen_cst = frozen_at.astimezone(BJ_TZ) if frozen_at.tzinfo else frozen_at.replace(tzinfo=BJ_TZ)
    if frozen_cst.date() != session or frozen_cst.time() >= PREMARKET_CUTOFF:
        raise PremarketChainError(
            f"盘前冻结时刻非法（必须为交易日 {session} 且 < 09:25:00 CST）: {frozen_cst.isoformat()}"
        )
    existing = read_jsonl_safe(root, chain_rel_path)
    prev_hash = GENESIS_HASH
    for entry in existing:
        if entry.get("session") == session.isoformat():
            raise PremarketChainError(f"交易日 {session} 的盘前哈希链已存在，禁止重复覆盖")
        prev_hash = str(entry.get("chain_hash") or "")
    snap_sha = compute_payload_sha256(snapshot_payload)
    body = {
        "session": session.isoformat(),
        "frozen_at": frozen_cst.isoformat(timespec="seconds"),
        "snapshot_sha256": snap_sha,
        "prev_hash": prev_hash,
    }
    chain_hash = compute_payload_sha256(body)
    record = {**body, "chain_hash": chain_hash}
    append_jsonl_safe(root, chain_rel_path, record)
    return record


def verify_premarket_chain(
    root: Path,
    *,
    session: date | None = None,
    chain_rel_path: str = "premarket_chain.jsonl",
) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify full hash-chain continuity and (if session given) the target snapshot."""
    try:
        entries = read_jsonl_safe(root, chain_rel_path)
    except Exception as exc:
        return False, f"读取盘前哈希链失败: {exc}", None

    ok, message, target_entry = verify_chain_entries(entries, session)
    if not ok or session is None or target_entry is None:
        return ok, message, target_entry

    snap_rel = f"snapshots/premarket_{session:%Y%m%d}.json"
    try:
        snap = read_json_safe(root, snap_rel)
    except Exception as exc:
        return False, f"读取盘前快照失败: {exc}", None
    if snap is None:
        return False, f"盘前快照文件缺失: {snap_rel}", None
    actual_sha = compute_payload_sha256(snap)
    if actual_sha != target_entry["snapshot_sha256"]:
        return False, f"盘前快照 {snap_rel} 内容哈希与链不匹配（疑似被篡改）", None
    return True, "PASS", target_entry


def verify_chain_entries(
    entries: list[dict[str, Any]], session: date | None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """仅验证链和目标条目。调用方须另验冻结快照摘要。"""
    if not entries:
        return False, "盘前哈希链为空", None

    prev_hash = GENESIS_HASH
    target_entry: dict[str, Any] | None = None
    seen_sessions: set[str] = set()
    for idx, entry in enumerate(entries):
        sess_str = str(entry.get("session") or "")
        if not sess_str or sess_str in seen_sessions:
            return False, f"哈希链第 {idx + 1} 条 session 缺失或重复: {sess_str!r}", None
        seen_sessions.add(sess_str)
        if entry.get("prev_hash") != prev_hash:
            return False, f"哈希链第 {idx + 1} 条 prev_hash 断裂", None
        body = {
            "session": sess_str,
            "frozen_at": entry.get("frozen_at"),
            "snapshot_sha256": entry.get("snapshot_sha256"),
            "prev_hash": prev_hash,
        }
        expected_chain_hash = compute_payload_sha256(body)
        if entry.get("chain_hash") != expected_chain_hash:
            return False, f"哈希链第 {idx + 1} 条 chain_hash 被篡改", None
        try:
            sess_dt = date.fromisoformat(sess_str)
            frozen_cst = _parse_cst_datetime(str(entry.get("frozen_at") or ""))
        except Exception as exc:
            return False, f"哈希链第 {idx + 1} 条时间格式无效: {exc}", None
        if frozen_cst.date() != sess_dt or frozen_cst.time() >= PREMARKET_CUTOFF:
            return False, f"哈希链第 {idx + 1} 条冻结时刻晚于 09:25:00 CST: {frozen_cst.isoformat()}", None
        prev_hash = expected_chain_hash
        if session is not None and sess_dt == session:
            target_entry = entry

    if session is None:
        return True, "PASS", entries[-1]

    if target_entry is None:
        return False, f"哈希链中缺少交易日 {session} 记录", None
    return True, "PASS", target_entry


def _coerce_calendar_date(raw: Any) -> date:
    if type(raw) is date:
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if len(text) == 8 and text.isdigit():
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            return date.fromisoformat(text)
    raise ValueError(f"unsupported calendar date value: {raw!r}")


def _read_calendar_partition(part_path: Path, *, expected_year: int) -> dict[date, bool]:
    """Read one trading_calendar partition with strict fail-closed validation.

    Requires ``market`` (string, filtered to ``SSE``), ``dt``, and ``is_open`` (bool) columns,
    no nulls, no duplicate dates, and every row ``dt.year == expected_year``.
    """
    import polars as pl

    try:
        df = pl.read_parquet(part_path)
        schema = df.collect_schema()
        cols = set(schema.names())
        missing = {"market", "dt", "is_open"} - cols
        if missing:
            raise PremarketChainError(f"交易日历分区缺少必需列 {sorted(missing)}: {part_path}")
        if schema["market"] not in (pl.String, pl.Utf8):
            raise PremarketChainError(f"交易日历分区 market 列类型非法 ({schema['market']}): {part_path}")
        if schema["is_open"] != pl.Boolean:
            raise PremarketChainError(f"交易日历分区 is_open 列必须为 Boolean ({schema['is_open']}): {part_path}")
        if schema["dt"] not in (pl.Date, pl.String, pl.Utf8):
            raise PremarketChainError(f"交易日历分区 dt 列类型非法 ({schema['dt']}): {part_path}")

        if df.filter(pl.col("market").is_null()).height > 0:
            raise PremarketChainError(f"交易日历分区存在空 market 记录: {part_path}")
        if (
            df.filter(
                (pl.col("market").str.strip_chars().str.to_uppercase() == "SSE")
                & (pl.col("market") != "SSE")
            ).height
            > 0
        ):
            raise PremarketChainError(f"交易日历分区存在非规范 SSE market 写法: {part_path}")

        sse_df = df.filter(pl.col("market") == "SSE")
        if sse_df.is_empty():
            raise PremarketChainError(f"交易日历分区缺少 SSE 市场记录: {part_path}")

        sub = sse_df.select(["dt", "is_open"])
        if sub.filter(pl.col("dt").is_null() | pl.col("is_open").is_null()).height > 0:
            raise PremarketChainError(f"交易日历分区存在空 dt 或 is_open: {part_path}")
        rows = list(sub.iter_rows())
    except PremarketChainError:
        raise
    except (OSError, pl.exceptions.PolarsError) as exc:
        raise PremarketChainError(f"读取交易日历分区失败 ({part_path}): {exc}") from exc

    mapping: dict[date, bool] = {}
    for raw_dt, raw_open in rows:
        try:
            dt_val = _coerce_calendar_date(raw_dt)
        except Exception as exc:
            raise PremarketChainError(f"交易日历日期格式非法 ({raw_dt!r}): {part_path}") from exc
        if dt_val.year != expected_year:
            raise PremarketChainError(
                f"交易日历分区年份归属错误（目录 year={expected_year} 含日期 {dt_val}）: {part_path}"
            )
        if not isinstance(raw_open, bool):
            raise PremarketChainError(f"交易日历 is_open 必须为布尔值 ({raw_open!r}): {part_path}")
        if dt_val in mapping:
            if mapping[dt_val] != raw_open:
                raise PremarketChainError(f"交易日历存在矛盾的开休市状态 ({dt_val}): {part_path}")
            raise PremarketChainError(f"交易日历存在重复的日期记录 ({dt_val}): {part_path}")
        mapping[dt_val] = raw_open

    return mapping


def _resolve_calendar_partition_path(warehouse_root: Path, year: int) -> Path:
    """Resolve ``trading_calendar/year=<year>/part.parquet`` under real warehouse_root without symlinks."""
    rel_part = Path("trading_calendar") / f"year={year}" / "part.parquet"
    part_path = validate_managed_path(warehouse_root, rel_part)
    try:
        exists_file = part_path.exists() and part_path.is_file()
    except OSError as exc:
        raise PremarketChainError(f"访问 {year} 年交易日历分区失败 ({part_path}): {exc}") from exc
    if not exists_file:
        raise PremarketChainError(f"缺少 {year} 年交易日历分区: {part_path}")
    return part_path


def assert_no_holiday_artifacts(shadow_root: Path, session: date) -> None:
    """Shared fail-closed conflict guard on non-trading days for both prepare and settle.

    Verifies that neither a premarket snapshot nor a settled book state exists for ``session``
    and that ``shadow_root``/subpaths are not symlinks or malformed files, without creating dirs.
    """
    for rel in (
        f"snapshots/premarket_{session:%Y%m%d}.json",
        f"state/book_state_{session:%Y%m%d}.json",
    ):
        target = validate_managed_path(shadow_root, rel)
        try:
            if not stat.S_ISDIR(target.parent.lstat().st_mode):
                raise ShadowPathError(f"休市产物父路径不是目录: {target.parent}")
            target.lstat()
        except FileNotFoundError:
            continue
        raise PremarketChainError(f"休市日 {session} 已存在运行产物 {rel}，与交易日历冲突")


def resolve_trading_day(
    warehouse: Path,
    session: date,
    *,
    need_prev_day: bool = False,
) -> tuple[bool, date | None]:
    """Fail-closed authoritative SSE trading-day check shared by prepare (09:00) and settle (20:10).

    Returns ``(is_open_today, prev_trading_day)``. ``prev_trading_day`` is populated only when
    ``is_open_today`` and ``need_prev_day`` are both True, and is verified to have continuous
    natural-date coverage with no gaps between ``prev_trading_day`` and ``session``.

    Note: ``warehouse`` itself may be a deployment mount symlink (e.g. ``/home/ubuntu/qsys/warehouse
    -> /data/qsys/warehouse``), which is resolved once via ``resolve(strict=True)``; any symlink
    inside ``warehouse_root`` along ``trading_calendar/year=YYYY/part.parquet`` is rejected.
    """
    from datetime import timedelta

    try:
        warehouse_root = warehouse.resolve(strict=True)
        is_wh_dir = warehouse_root.is_dir()
    except (OSError, RuntimeError) as exc:
        raise PremarketChainError(f"warehouse 路径无效或不可访问 ({warehouse}): {exc}") from exc
    if not is_wh_dir:
        raise PremarketChainError(f"warehouse 不是有效目录: {warehouse_root}")

    cal_dir = validate_managed_path(warehouse_root, "trading_calendar")
    try:
        is_cal_dir = cal_dir.exists() and cal_dir.is_dir()
    except OSError as exc:
        raise PremarketChainError(f"访问交易日历目录失败 ({cal_dir}): {exc}") from exc
    if not is_cal_dir:
        raise PremarketChainError(f"缺少交易日历目录: {cal_dir}")

    year_part = _resolve_calendar_partition_path(warehouse_root, session.year)
    year_map = _read_calendar_partition(year_part, expected_year=session.year)
    if session not in year_map:
        raise PremarketChainError(f"交易日历缺少目标日期 {session} 的 SSE 记录: {year_part}")

    is_open_today = year_map[session]
    if not is_open_today or not need_prev_day:
        return is_open_today, None

    combined: dict[date, bool] = dict(year_map)
    same_year_prev = [d for d, opened in year_map.items() if opened and d < session]
    if same_year_prev:
        prev_day = max(same_year_prev)
    else:
        prev_year = session.year - 1
        prev_part = _resolve_calendar_partition_path(warehouse_root, prev_year)
        prev_map = _read_calendar_partition(prev_part, expected_year=prev_year)
        prev_open = [d for d, opened in prev_map.items() if opened]
        if not prev_open:
            raise PremarketChainError(f"{prev_year} 年交易日历无开市记录，无法确定 {session} 的上一交易日")
        prev_day = max(prev_open)
        combined.update(prev_map)

    # Verify continuous natural-date coverage between prev_day and session (no silent gaps)
    cursor = prev_day + timedelta(days=1)
    while cursor < session:
        if cursor not in combined:
            raise PremarketChainError(
                f"交易日历在上一交易日 {prev_day} 与 {session} 之间缺少自然日 {cursor} 的记录"
            )
        if combined[cursor]:
            raise PremarketChainError(
                f"交易日历连续性异常：{prev_day} 与 {session} 之间存在未计入的开市日 {cursor}"
            )
        cursor += timedelta(days=1)

    return True, prev_day
