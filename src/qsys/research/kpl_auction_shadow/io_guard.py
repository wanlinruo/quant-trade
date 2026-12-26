"""Fail-closed path security, 0644 atomic writes, and SHA-256 premarket hash chain.

Shared across prepare (09:00), live strategy (09:15-15:00), settle (20:10), and Web readers.
"""

from __future__ import annotations

import hashlib
import json
import os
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
    if root.exists() and root.is_symlink():
        raise ShadowPathError(f"受管根目录禁止为软链接: {root}")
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
    if root.exists() and root.is_symlink():
        raise ShadowPathError(f"受管根目录禁止为软链接: {root}")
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
    if root.exists() and root.is_symlink():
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
