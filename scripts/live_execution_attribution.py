#!/usr/bin/env python3
"""Structural V1.2 实盘执行质量只读归因（#804 阶段一：纯描述性只读执行审计）。

特性与不变量：
- 严格只读访问 SQLite（mode=ro + PRAGMA query_only=ON + 单短读事务）与 Warehouse；
- 不持久化生产策略谱系/期初持仓前提下，固定输出 ``calibration_ready=false``；
- 买卖双侧费用严格按整数分守恒（缺费不报绿灯）；冲突委托传播排除出逐成交统计与完成率分母；
- 基准价严格遵循未复权原始价与分钟可见性契约，缺数返回 ``null`` 不补 0。

示例：
    uv run --locked --no-sync python scripts/live_execution_attribution.py \
        --state /path/to/offline-live-state.sqlite3 \
        --warehouse /path/to/offline-warehouse \
        --format markdown
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import sys
from collections import Counter, defaultdict, deque
from contextlib import closing, redirect_stdout
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA_VERSION = "live_execution_attribution.v1"
SCHEMA_VERSION_V2 = "live_execution_attribution.v2"
ALLOWED_REFERENCE_STRATEGIES = frozenset({"structural_v1_2"})
ALLOWED_REFERENCE_ENTRY_FILLS = frozenset({"open"})
MAX_REFERENCE_WINDOW_DAYS = 180
KNOWN_BRANCH_TAGS = frozenset({"HIGH_MAIN", "HIGH_CHINEXT", "LOW_MAIN", "LOW_CHINEXT"})

_VALID_SIDES = frozenset({"buy", "sell"})
_EVENT_KEY_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}):(auction|checkpoint):(\d{2}:\d{2}:\d{2})$"
)
_BROKER_RATIO_RE = re.compile(r"(\d+)\s*/\s*(\d+)")
_LOCAL_BLOCK_PREFIXES = (
    "kill_switch:",
    "unresolved dispatch",
    "position_reservation:",
    "cash_reservation:",
)

_CORE_SNAPSHOT_TABLES: tuple[tuple[str, str], ...] = (
    ("live_orders", "order_id"),
    ("live_runtime_fills", "id"),
    ("live_runtime_rejects", "id"),
    ("live_order_transitions", "id"),
    ("live_strategy_runs", "event_key"),
)


def parse_shanghai_dt(raw: Any) -> datetime | None:
    """将 ISO 时间文本标准化为 Asia/Shanghai aware datetime；naive 视为上海钟面。"""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        text = str(raw).strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except (ValueError, OverflowError):
            return None
    try:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=SHANGHAI)
        return dt.astimezone(SHANGHAI)
    except (ValueError, OverflowError):
        return None


def _is_pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_finite_pos(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        num = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(num) and num > 0.0


def _is_finite_nonneg(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        num = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(num) and num >= 0.0


def _percentile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return float(ordered[rank - 1])


def _median(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return float(ordered[mid])
    return float((ordered[mid - 1] + ordered[mid]) / 2.0)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _canonical_json_sha256(obj: Any) -> str:
    payload = json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _has_symlink_component(path: Path) -> bool:
    """检查路径自身及全部已存在祖先是否包含软链接。"""
    cur = Path(os.path.abspath(str(path)))
    for candidate in (cur, *cur.parents):
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def _is_within(path: Path, root: Path) -> bool:
    try:
        Path(os.path.abspath(str(path))).relative_to(Path(os.path.abspath(str(root))))
        return True
    except ValueError:
        return False


_LINEAGE_SNAPSHOT_TABLES: tuple[tuple[str, str], ...] = (
    ("live_strategy_lineage", "run_instance_id"),
    ("live_event_lineage", "id"),
)


def _optional_table_row_digests(
    con: sqlite3.Connection, specs: Sequence[tuple[str, str]]
) -> dict[str, dict[str, Any]]:
    tables = {
        r[0]
        for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    out: dict[str, dict[str, Any]] = {}
    for tbl, pk in specs:
        if tbl not in tables:
            continue
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({tbl})").fetchall()]
        order_col = pk if pk in cols else "rowid"
        rows = [
            dict(zip(cols, row, strict=True))
            for row in con.execute(f"SELECT * FROM {tbl} ORDER BY {order_col}").fetchall()
        ]
        out[tbl] = {
            "present": True,
            "row_count": len(rows),
            "sha256": _canonical_json_sha256(rows),
        }
    return out


def _table_row_digests(con: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """对已封存只读副本的核心表计算确定性逐行 SHA-256（不依赖 id 列）。"""
    existing = {
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    digests: dict[str, dict[str, Any]] = {}
    for table, order_col in _CORE_SNAPSHOT_TABLES:
        if table not in existing:
            digests[table] = {"present": False, "rows": 0, "sha256": None}
            continue
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()]
        order_expr = order_col if order_col in cols else ", ".join(cols)
        h = hashlib.sha256()
        count = 0
        for row in con.execute(f"SELECT * FROM {table} ORDER BY {order_expr}"):
            rec = {cols[i]: row[i] for i in range(len(cols))}
            h.update(
                json.dumps(
                    rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
            )
            h.update(b"\n")
            count += 1
        digests[table] = {"present": True, "rows": count, "sha256": h.hexdigest()}
    return digests


def snapshot_sqlite_with_row_digests(
    src_path: Path,
    dst_path: Path,
    *,
    require_binding: bool = False,
) -> dict[str, Any]:
    """用 SQLite 在线备份 API 在 0700 暂存目录内生成 0400 只读副本并经 dir_fd 原子无覆盖发布。"""
    from qsys.live.state_binding import STATE_ROOT

    resolved_src, err = _resolve_state_path(src_path, require_binding=require_binding)
    if err is not None or resolved_src is None:
        raise RuntimeError(f"无法解析源状态库：{err}")

    abs_dst = Path(os.path.abspath(str(dst_path)))
    if _has_symlink_component(abs_dst):
        raise ValueError(f"目标路径或其父目录包含软链接，拒绝导出：{dst_path}")
    if _is_within(abs_dst, STATE_ROOT):
        raise ValueError(f"拒绝向生产受管状态根内写入离线副本：{abs_dst}")

    parent = abs_dst.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if _has_symlink_component(parent):
        raise ValueError(f"目标父目录包含软链接，拒绝导出：{parent}")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd = os.open(str(parent), dir_flags)
    stage_name: str | None = None
    stage_created = False
    stage_fd: int | None = None
    staged_file_created = False
    published = False
    cleanup_warning: str | None = None
    try:
        try:
            os.lstat(abs_dst.name, dir_fd=parent_fd)
            raise FileExistsError(f"目标副本路径已存在：{abs_dst}")
        except FileNotFoundError:
            pass

        stage_name = f".qsys-snap-stage-{secrets.token_hex(8)}"
        os.mkdir(stage_name, 0o700, dir_fd=parent_fd)
        stage_created = True
        stage_fd = os.open(stage_name, dir_flags, dir_fd=parent_fd)
        os.fchmod(stage_fd, 0o700)

        staged_rel = "snapshot.sqlite3"
        file_flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(staged_rel, file_flags, 0o600, dir_fd=stage_fd)
        staged_file_created = True
        try:
            created_ino = os.fstat(fd).st_ino
        finally:
            os.close(fd)

        stage_file_path = parent / stage_name / staged_rel
        # 源库仅执行短时在线备份并转为单文件 DELETE 模式
        with closing(sqlite3.connect(str(stage_file_path), timeout=30)) as dst_con:
            with closing(
                sqlite3.connect(f"{resolved_src.as_uri()}?mode=ro", uri=True, timeout=30)
            ) as src_con:
                src_con.execute("PRAGMA query_only=ON")
                src_con.backup(dst_con)
            dst_con.execute("PRAGMA journal_mode=DELETE")

        # 全程经 stage_fd 锚定：先核验 st_ino == created_ino，再 fchmod 0400，
        # 读出同一份字节 raw_bytes 同时算 SHA-256 并经 :memory: deserialize 验 integrity_check 与逐表摘要
        ro_fd = os.open(staged_rel, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=stage_fd)
        try:
            if os.fstat(ro_fd).st_ino != created_ino:
                raise RuntimeError("暂存快照 inode 发生变化，拒绝发布")
            os.fchmod(ro_fd, 0o400)
            st_now = os.fstat(ro_fd)
            mode_octal = oct(stat.S_IMODE(st_now.st_mode))
            chunks: list[bytes] = []
            h = hashlib.sha256()
            while True:
                chunk = os.read(ro_fd, 1 << 20)
                if not chunk:
                    break
                chunks.append(chunk)
                h.update(chunk)
            raw_bytes = b"".join(chunks)
            snap_sha256 = h.hexdigest()
        finally:
            os.close(ro_fd)

        if not raw_bytes:
            raise RuntimeError("暂存快照文件为空，拒绝发布")
        with closing(sqlite3.connect(":memory:")) as mem_con:
            mem_con.deserialize(raw_bytes)
            integrity = mem_con.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RuntimeError(f"离线副本 integrity_check 失败：{integrity}")
            dst_digests = _table_row_digests(mem_con)
            lineage_digests = _optional_table_row_digests(mem_con, _LINEAGE_SNAPSHOT_TABLES)

        # 经 (stage_fd -> parent_fd) 原子无覆盖硬链接发布并验证发布目标 inode 一致
        os.link(staged_rel, abs_dst.name, src_dir_fd=stage_fd, dst_dir_fd=parent_fd)
        published = True
        if os.lstat(abs_dst.name, dir_fd=parent_fd).st_ino != created_ino:
            raise RuntimeError("已发布快照 inode 与校验对象不一致")
    finally:
        cleanup_err: BaseException | None = None
        if stage_fd is not None:
            if staged_file_created:
                for suffix in ("", "-wal", "-shm", "-journal"):
                    try:
                        os.unlink(f"snapshot.sqlite3{suffix}", dir_fd=stage_fd)
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        cleanup_err = cleanup_err or exc
            try:
                os.close(stage_fd)
            except OSError as exc:
                cleanup_err = cleanup_err or exc
        if stage_created and stage_name is not None:
            try:
                os.rmdir(stage_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            except OSError as exc:
                cleanup_err = cleanup_err or exc
        try:
            os.close(parent_fd)
        except OSError as exc:
            cleanup_err = cleanup_err or exc
        if published and cleanup_err is not None:
            cleanup_warning = f"暂存目录清理失败（副本已原子发布）：{cleanup_err}"

    receipt: dict[str, Any] = {
        "source_path": str(resolved_src),
        "destination_path": str(abs_dst),
        "mode_octal": mode_octal,
        "integrity_check": "ok",
        "snapshot_file_sha256": snap_sha256,
        "table_digests": dst_digests,
        "lineage_table_digests": lineage_digests,
    }
    if cleanup_warning is not None:
        receipt["cleanup_warning"] = cleanup_warning
    return receipt


def _resolve_state_path(
    configured: Path, *, require_binding: bool = False
) -> tuple[Path | None, str | None]:
    """解析状态库路径；--require-binding 时无条件强制核验现役受管绑定且防 .. 绕过。"""
    from qsys.live.state_binding import STATE_ROOT, current_binding

    legacy_abs = {
        Path(os.path.abspath("var/live-state.sqlite3")),
        Path("/home/ubuntu/qsys/var/live-state.sqlite3"),
    }
    cfg_abs = Path(os.path.abspath(str(configured)))

    if require_binding:
        try:
            binding = current_binding()
        except (OSError, ValueError):
            return None, "invalid_binding"
        if binding is None:
            return None, "binding_missing"
        target = binding.state
        target_abs = Path(os.path.abspath(str(target)))
        state_root_abs = Path(os.path.abspath(str(STATE_ROOT)))
        if (not _is_within(target_abs, state_root_abs)) or (target_abs == state_root_abs):
            return None, "invalid_binding"
        if _has_symlink_component(target_abs):
            return None, "invalid_binding"
        # 允许传入旧迁移路径或精确等于绑定路径，拒绝其他任意路径冒充绑定库
        if cfg_abs not in legacy_abs and cfg_abs != target_abs:
            return None, "binding_path_mismatch"
    else:
        target = configured
        if cfg_abs in legacy_abs:
            try:
                binding = current_binding()
            except (OSError, ValueError):
                return None, "invalid_binding"
            if binding is not None:
                target = binding.state

    try:
        is_link = target.is_symlink()
        if is_link and not target.exists():
            return None, "dangling_symlink"
        if not target.exists():
            return None, "missing_db"
        resolved = target.resolve()
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode):
            return None, "non_regular_file"
        return resolved, None
    except PermissionError:
        return None, "open_or_permission_error"
    except OSError:
        return None, "db_error"


@dataclass(frozen=True)
class LiveSnapshot:
    resolved_path: Path
    orders: list[dict[str, Any]]
    fills: list[dict[str, Any]]
    rejects: list[dict[str, Any]]
    transitions: list[dict[str, Any]]
    strategy_runs: list[dict[str, Any]]
    optional_columns: dict[str, list[str]]
    missing_tables: list[str]
    live_events: list[dict[str, Any]] = field(default_factory=list)
    degradation_events: list[dict[str, Any]] = field(default_factory=list)
    strategy_lineage: list[dict[str, Any]] = field(default_factory=list)
    event_lineage: list[dict[str, Any]] = field(default_factory=list)
    present_tables: frozenset[str] = field(default_factory=frozenset)


def _sqlite_error_kind(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return "open_or_permission_error"
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorcode", None)
        primary = (code & 0xFF) if isinstance(code, int) else None
        if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return "db_locked"
        if primary in (
            sqlite3.SQLITE_CANTOPEN,
            sqlite3.SQLITE_PERM,
            sqlite3.SQLITE_READONLY,
            sqlite3.SQLITE_IOERR,
        ):
            return "open_or_permission_error"
        return "db_error"
    return "db_error"


def load_live_snapshot(
    state_path: Path, *, require_binding: bool = False
) -> tuple[LiveSnapshot | None, str | None, str | None]:
    """在单次只读短事务中拉取状态库核心表（仅取数，不做全表哈希拖长事务）。"""
    resolved, err = _resolve_state_path(state_path, require_binding=require_binding)
    if err is not None or resolved is None:
        return None, err, f"状态库路径检查失败：{err}"

    try:
        with closing(
            sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=30)
        ) as con:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only=ON")
            con.execute("BEGIN DEFERRED")
            try:
                tables = {
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                required = ("live_orders", "live_runtime_fills")
                missing_req = [t for t in required if t not in tables]
                if missing_req:
                    return (
                        None,
                        "missing_table",
                        f"状态库缺少必需表：{', '.join(missing_req)}",
                    )

                fill_cols = {
                    r[1]
                    for r in con.execute("PRAGMA table_info(live_runtime_fills)").fetchall()
                }
                optional_columns = {
                    "live_runtime_fills": sorted(
                        c
                        for c in ("broker_order_id", "broker_trade_id")
                        if c in fill_cols
                    )
                }

                def _fetch(tbl: str, order_by: str) -> list[dict[str, Any]]:
                    if tbl not in tables:
                        return []
                    return [
                        dict(r)
                        for r in con.execute(f"SELECT * FROM {tbl} ORDER BY {order_by}")
                    ]

                def _fetch_optional(tbl: str, preferred_order: str) -> list[dict[str, Any]]:
                    if tbl not in tables:
                        return []
                    cols = {
                        r[1] for r in con.execute(f"PRAGMA table_info({tbl})").fetchall()
                    }
                    order_cols = [c.strip() for c in preferred_order.split(",") if c.strip()]
                    order_clause = preferred_order if all(c in cols for c in order_cols) else "rowid"
                    return [
                        dict(r)
                        for r in con.execute(f"SELECT * FROM {tbl} ORDER BY {order_clause}")
                    ]

                orders = _fetch("live_orders", "created_at, order_id")
                fills = _fetch("live_runtime_fills", "filled_at, id")
                rejects = _fetch("live_runtime_rejects", "at, id")
                transitions = _fetch("live_order_transitions", "at, id")
                strategy_runs = _fetch("live_strategy_runs", "session, started_at, event_key")
                live_events = _fetch_optional("live_events", "scheduled_at, event_key")
                degradation_events = _fetch_optional("live_degradation_events", "started_at, id")
                strategy_lineage = _fetch_optional(
                    "live_strategy_lineage", "recorded_at_utc, run_instance_id"
                )
                event_lineage = _fetch_optional("live_event_lineage", "id")
                missing_tables = [
                    t for t, _ in _CORE_SNAPSHOT_TABLES if t not in tables
                ]
                present_tables = frozenset(tables)
            finally:
                con.rollback()
    except (sqlite3.Error, OSError) as exc:
        kind = _sqlite_error_kind(exc)
        code = getattr(exc, "sqlite_errorcode", None)
        detail = f"{type(exc).__name__}(code={code}): {exc}"
        return None, kind, detail

    return (
        LiveSnapshot(
            resolved_path=resolved,
            orders=orders,
            fills=fills,
            rejects=rejects,
            transitions=transitions,
            strategy_runs=strategy_runs,
            optional_columns=optional_columns,
            missing_tables=missing_tables,
            live_events=live_events,
            degradation_events=degradation_events,
            strategy_lineage=strategy_lineage,
            event_lineage=event_lineage,
            present_tables=present_tables,
        ),
        None,
        None,
    )


def parse_event_key(raw: str | None) -> dict[str, Any]:
    """解析含日期事件键，识别 auction / checkpoint 与 fill:<order_id>:<iso> 非决策键。"""
    text = str(raw or "").strip()
    if not text:
        return {"kind": "missing", "raw": text}
    if text.startswith("fill:"):
        return {"kind": "non_decision_fill", "raw": text}
    m = _EVENT_KEY_RE.match(text)
    if not m:
        return {"kind": "unrecognized", "raw": text}
    day_str, phase, clock_str = m.groups()
    try:
        ev_day = date.fromisoformat(day_str)
        ev_time = dtime.fromisoformat(clock_str)
    except ValueError:
        return {"kind": "unrecognized", "raw": text}
    return {
        "kind": phase,
        "day": ev_day,
        "moment": datetime.combine(ev_day, ev_time, tzinfo=SHANGHAI),
        "clock": clock_str,
        "raw": text,
    }


def _trading_session_segment(dt: datetime) -> str | None:
    """将上海时刻映射到连续交易时段（am / pm），午休或盘外返回 None。"""
    t = dt.timetz().replace(tzinfo=None)
    if dtime(9, 30) <= t <= dtime(11, 30):
        return "am"
    if dtime(13, 0) <= t <= dtime(15, 0):
        return "pm"
    return None


@dataclass(frozen=True)
class BenchmarkBundle:
    decision_by_fill_id: dict[int, dict[str, Any]]
    proxy_by_fill_id: dict[int, dict[str, Any]]
    corporate_actions_by_symbol: dict[str, list[dict[str, Any]]]
    corporate_actions_file_present: bool
    read_files: list[dict[str, Any]]


def load_market_benchmarks(
    warehouse_path: Path,
    fills: Sequence[dict[str, Any]],
    orders_by_id: Mapping[str, dict[str, Any]],
    *,
    as_of: datetime | None = None,
    proxy_max_staleness_s: float = 60.0,
) -> BenchmarkBundle:
    """通过受管 WarehouseQuery 与 query_budget 加载未复权开盘/分钟基准与公司行动。"""
    from qsys.data.query import WarehouseQuery
    from qsys.data.query_budget import query_budget
    from qsys.data.storage import Warehouse

    decision_by_fill: dict[int, dict[str, Any]] = {}
    proxy_by_fill: dict[int, dict[str, Any]] = {}
    corp_by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
    read_files: list[dict[str, Any]] = []
    seen_files: set[Path] = set()

    def _record_file(path: Path, dataset: str, rows: int | None = None) -> None:
        resolved = path.resolve()
        if resolved in seen_files or not resolved.is_file():
            return
        seen_files.add(resolved)
        read_files.append({
            "dataset": dataset,
            "path": str(resolved),
            "rows": rows,
            "sha256": _sha256_file(resolved),
        })

    wh = Warehouse(warehouse_path)
    ca_path = wh.path_for("corporate_actions")
    ca_present = ca_path.is_file()

    as_of_sh = parse_shanghai_dt(as_of) if as_of is not None else None

    # 仅保留有合法成交时间的成交来确定需要加载的日期与标的（含跨日事件日期）
    valid_fill_days: set[date] = set()
    checkpoint_days: set[date] = set()
    daily_days: set[date] = set()
    symbols_set: set[str] = set()

    for f in fills:
        fdt = parse_shanghai_dt(f.get("filled_at"))
        if fdt is None:
            continue
        if as_of_sh is not None and fdt > as_of_sh:
            continue
        if f.get("symbol"):
            symbols_set.add(str(f["symbol"]))
        valid_fill_days.add(fdt.date())
        daily_days.add(fdt.date())
        order = orders_by_id.get(str(f.get("order_id") or ""))
        if order is not None:
            ev = parse_event_key(order.get("event_key"))
            if ev["kind"] in ("checkpoint", "auction"):
                if as_of_sh is not None and ev["moment"] > as_of_sh:
                    continue
                if ev["kind"] == "checkpoint":
                    checkpoint_days.add(ev["day"])
                else:
                    daily_days.add(ev["day"])

    all_minute_days = sorted(valid_fill_days | checkpoint_days)
    all_daily_days = sorted(daily_days)
    symbols = sorted(symbols_set)

    if not fills or (not all_minute_days and not all_daily_days):
        return BenchmarkBundle(
            decision_by_fill_id={},
            proxy_by_fill_id={},
            corporate_actions_by_symbol={},
            corporate_actions_file_present=ca_present,
            read_files=[],
        )

    # 必须先进入 query_budget(temp_root=...)，再构造 WarehouseQuery(wh)
    with TemporaryDirectory(prefix="qsys-exec-attr-") as tmpdir:
        with query_budget(
            memory_limit_mb=256,
            temp_root=Path(tmpdir),
            max_temp_directory_mb=512,
            threads=1,
        ):
            query = WarehouseQuery(wh)

            # 1) 日线开盘参考价（tushare_daily.open，未复权原始价）
            daily_open_map: dict[tuple[str, date], float] = {}
            if all_daily_days and symbols:
                min_d, max_d = all_daily_days[0], all_daily_days[-1]
                for year in range(min_d.year, max_d.year + 1):
                    dp = wh.path_for("tushare_daily", year)
                    if dp.is_file():
                        _record_file(dp, "tushare_daily")
                daily_df = query.daily_bars(symbols, min_d, max_d)
                for row in daily_df.iter_rows(named=True):
                    if _is_finite_pos(row.get("open")):
                        daily_open_map[(str(row["symbol"]), row["dt"])] = float(row["open"])

            # 2) 分钟线基准（按成交日与事件日并集检查分区并加载 bar_minute_1m）
            day_partition_exists: dict[date, bool] = {}
            minute_rows_by_key: dict[tuple[str, date], list[dict[str, Any]]] = defaultdict(list)
            for day in all_minute_days:
                mp = wh.day_path("bar_minute_1m", day)
                exists = mp.is_file()
                day_partition_exists[day] = exists
                if not exists or not symbols:
                    continue
                day_df = query.bar_minute_1m(
                    symbols,
                    datetime.combine(day, dtime(0, 0)),
                    datetime.combine(day, dtime(23, 59, 59)),
                )
                _record_file(mp, "bar_minute_1m", rows=int(day_df.height))
                for row in day_df.iter_rows(named=True):
                    ts_dt = parse_shanghai_dt(row.get("ts"))
                    vis_dt = parse_shanghai_dt(row.get("visible_at"))
                    if ts_dt is None:
                        continue
                    minute_rows_by_key[(str(row["symbol"]), day)].append({
                        "ts": ts_dt,
                        "visible_at": vis_dt,
                        "close": row.get("close"),
                        "source": row.get("source"),
                    })

            # 3) 公司行动（观察清单，不声称全历史连续覆盖已验）
            if ca_present and symbols:
                ca_df = query.corporate_actions(symbols)
                _record_file(ca_path, "corporate_actions", rows=int(ca_df.height))
                for row in ca_df.iter_rows(named=True):
                    corp_by_symbol[str(row["symbol"])].append({
                        "ex_date": row["ex_date"].isoformat()
                        if hasattr(row["ex_date"], "isoformat")
                        else str(row["ex_date"]),
                        "cash_per_share": row.get("cash_per_share"),
                        "stock_per_share": row.get("stock_per_share"),
                        "rights_per_share": row.get("rights_per_share"),
                    })

    # 逐笔匹配 decision_benchmark 与 execution_proxy_benchmark
    for fill in fills:
        fid = int(fill["id"])
        sym = str(fill["symbol"])
        side = str(fill["side"]).lower()
        filled_dt = parse_shanghai_dt(fill.get("filled_at"))
        order = orders_by_id.get(str(fill["order_id"]))

        # --- decision_benchmark ---
        if order is None or filled_dt is None:
            decision_by_fill[fid] = {
                "price": None,
                "source": None,
                "kind": None,
                "bar_ts": None,
                "visible_at": None,
                "compared_at": filled_dt.isoformat() if filled_dt else None,
                "staleness_s": None,
                "unavailable_reason": "missing_order_decision_context",
            }
        else:
            ev = parse_event_key(order.get("event_key"))
            order_created_dt = parse_shanghai_dt(order.get("created_at"))
            if ev["kind"] not in ("auction", "checkpoint"):
                decision_by_fill[fid] = {
                    "price": None,
                    "source": None,
                    "kind": None,
                    "bar_ts": None,
                    "visible_at": None,
                    "compared_at": None,
                    "staleness_s": None,
                    "unavailable_reason": "missing_order_decision_context",
                }
            elif order_created_dt is not None and ev["day"] != order_created_dt.date():
                decision_by_fill[fid] = {
                    "price": None,
                    "source": None,
                    "kind": None,
                    "bar_ts": None,
                    "visible_at": None,
                    "compared_at": ev["moment"].isoformat(),
                    "staleness_s": None,
                    "unavailable_reason": "event_key_date_mismatch",
                }
            elif ev["moment"] > filled_dt or (as_of_sh is not None and ev["moment"] > as_of_sh):
                # 防止同日 checkpoint 使用晚于成交或晚于 as_of 的事件分钟
                decision_by_fill[fid] = {
                    "price": None,
                    "source": None,
                    "kind": None,
                    "bar_ts": None,
                    "visible_at": None,
                    "compared_at": ev["moment"].isoformat(),
                    "staleness_s": None,
                    "unavailable_reason": "decision_after_fill_or_as_of",
                }
            elif side == "buy" and ev["kind"] == "auction":
                open_px = daily_open_map.get((sym, ev["day"]))
                if _is_finite_pos(open_px):
                    decision_by_fill[fid] = {
                        "price": float(open_px),
                        "source": "tushare_daily.open",
                        "kind": "post_hoc_daily_open",
                        "bar_ts": ev["day"].isoformat(),
                        "visible_at": None,
                        "compared_at": ev["moment"].isoformat(),
                        "staleness_s": None,
                        "unavailable_reason": None,
                    }
                else:
                    decision_by_fill[fid] = {
                        "price": None,
                        "source": "tushare_daily.open",
                        "kind": "post_hoc_daily_open",
                        "bar_ts": ev["day"].isoformat(),
                        "visible_at": None,
                        "compared_at": ev["moment"].isoformat(),
                        "staleness_s": None,
                        "unavailable_reason": "missing_daily_open",
                    }
            elif ev["kind"] == "checkpoint":
                target_day = ev["day"]
                target_moment = ev["moment"]
                if not day_partition_exists.get(target_day, False):
                    reason = "missing_partition"
                    matched_bar = None
                else:
                    bars = minute_rows_by_key.get((sym, target_day), [])
                    exact = [b for b in bars if b["ts"] == target_moment]
                    if not exact:
                        reason = "missing_symbol_bar"
                        matched_bar = None
                    else:
                        bar = exact[-1]
                        vis = bar["visible_at"]
                        if vis is None or vis > target_moment:
                            reason = "bar_not_visible_yet"
                            matched_bar = bar
                        elif not _is_finite_pos(bar["close"]):
                            reason = "invalid_bar_price"
                            matched_bar = bar
                        else:
                            reason = None
                            matched_bar = bar
                if reason is None and matched_bar is not None:
                    decision_by_fill[fid] = {
                        "price": float(matched_bar["close"]),
                        "source": matched_bar["source"] or "bar_minute_1m",
                        "kind": "canonical_minute_checkpoint",
                        "bar_ts": matched_bar["ts"].isoformat(),
                        "visible_at": matched_bar["visible_at"].isoformat()
                        if matched_bar["visible_at"]
                        else None,
                        "compared_at": target_moment.isoformat(),
                        "staleness_s": 0.0,
                        "unavailable_reason": None,
                    }
                else:
                    decision_by_fill[fid] = {
                        "price": None,
                        "source": matched_bar["source"] if matched_bar else None,
                        "kind": "canonical_minute_checkpoint",
                        "bar_ts": matched_bar["ts"].isoformat()
                        if matched_bar
                        else target_moment.isoformat(),
                        "visible_at": matched_bar["visible_at"].isoformat()
                        if matched_bar and matched_bar["visible_at"]
                        else None,
                        "compared_at": target_moment.isoformat(),
                        "staleness_s": None,
                        "unavailable_reason": reason,
                    }
            else:
                decision_by_fill[fid] = {
                    "price": None,
                    "source": None,
                    "kind": None,
                    "bar_ts": None,
                    "visible_at": None,
                    "compared_at": ev["moment"].isoformat(),
                    "staleness_s": None,
                    "unavailable_reason": "unsupported_side_phase_pair",
                }

        # --- execution_proxy_benchmark ---
        if filled_dt is None:
            proxy_by_fill[fid] = {
                "price": None,
                "source": None,
                "bar_ts": None,
                "visible_at": None,
                "compared_at": None,
                "staleness_s": None,
                "unavailable_reason": "invalid_filled_at",
            }
            continue
        fday = filled_dt.date()
        if not day_partition_exists.get(fday, False):
            proxy_by_fill[fid] = {
                "price": None,
                "source": None,
                "bar_ts": None,
                "visible_at": None,
                "compared_at": filled_dt.isoformat(),
                "staleness_s": None,
                "unavailable_reason": "missing_partition",
            }
            continue
        bars = minute_rows_by_key.get((sym, fday), [])
        # 先按时间与可见性选最新 bar，不跳过价格非法的最新 bar 静默回退旧 bar
        visible_prior = [
            b
            for b in bars
            if b["ts"] <= filled_dt
            and b["visible_at"] is not None
            and b["visible_at"] <= filled_dt
        ]
        if not visible_prior:
            proxy_by_fill[fid] = {
                "price": None,
                "source": None,
                "bar_ts": None,
                "visible_at": None,
                "compared_at": filled_dt.isoformat(),
                "staleness_s": None,
                "unavailable_reason": "missing_visible_proxy_bar",
            }
            continue
        latest = max(visible_prior, key=lambda b: b["ts"])
        if not _is_finite_pos(latest["close"]):
            proxy_by_fill[fid] = {
                "price": None,
                "source": latest["source"],
                "bar_ts": latest["ts"].isoformat(),
                "visible_at": latest["visible_at"].isoformat(),
                "compared_at": filled_dt.isoformat(),
                "staleness_s": round((filled_dt - latest["ts"]).total_seconds(), 3),
                "unavailable_reason": "invalid_latest_proxy_bar",
            }
            continue
        fill_seg = _trading_session_segment(filled_dt)
        bar_seg = _trading_session_segment(latest["ts"])
        staleness = (filled_dt - latest["ts"]).total_seconds()
        if fill_seg is None or bar_seg is None or fill_seg != bar_seg:
            proxy_by_fill[fid] = {
                "price": None,
                "source": latest["source"],
                "bar_ts": latest["ts"].isoformat(),
                "visible_at": latest["visible_at"].isoformat(),
                "compared_at": filled_dt.isoformat(),
                "staleness_s": round(staleness, 3),
                "unavailable_reason": "cross_session_stale",
            }
        elif staleness > proxy_max_staleness_s:
            proxy_by_fill[fid] = {
                "price": None,
                "source": latest["source"],
                "bar_ts": latest["ts"].isoformat(),
                "visible_at": latest["visible_at"].isoformat(),
                "compared_at": filled_dt.isoformat(),
                "staleness_s": round(staleness, 3),
                "unavailable_reason": "stale_proxy_bar",
            }
        else:
            proxy_by_fill[fid] = {
                "price": float(latest["close"]),
                "source": latest["source"] or "bar_minute_1m",
                "bar_ts": latest["ts"].isoformat(),
                "visible_at": latest["visible_at"].isoformat(),
                "compared_at": filled_dt.isoformat(),
                "staleness_s": round(staleness, 3),
                "unavailable_reason": None,
            }

    return BenchmarkBundle(
        decision_by_fill_id=decision_by_fill,
        proxy_by_fill_id=proxy_by_fill,
        corporate_actions_by_symbol=dict(corp_by_symbol),
        corporate_actions_file_present=ca_present,
        read_files=read_files,
    )


def _in_output_window(
    ts: datetime | None,
    start: date,
    end: date,
    as_of: datetime,
) -> bool:
    return ts is not None and start <= ts.date() <= end and ts <= as_of


def _visible_orders_at_as_of(
    snapshot: LiveSnapshot, as_of_sh: datetime
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """共用校验函数：按 created transition <= as_of 推导可见委托集合（多阶段共用）。"""
    created_at_by_order: dict[str, datetime] = {}
    malformed_created_orders: set[str] = set()
    for tr in snapshot.transitions:
        if str(tr.get("state") or "").lower() != "created":
            continue
        oid = str(tr["order_id"])
        at_dt = parse_shanghai_dt(tr.get("at"))
        if at_dt is None:
            malformed_created_orders.add(oid)
            continue
        prev = created_at_by_order.get(oid)
        if prev is None or at_dt < prev:
            created_at_by_order[oid] = at_dt

    visible: dict[str, dict[str, Any]] = {}
    unverified: list[str] = []
    for o in snapshot.orders:
        oid = str(o["order_id"])
        if oid in malformed_created_orders and oid not in created_at_by_order:
            unverified.append(oid)
            continue
        created_tr_dt = created_at_by_order.get(oid)
        if created_tr_dt is not None:
            if created_tr_dt > as_of_sh:
                continue
            visible[oid] = {
                **o,
                "_visible_ts": created_tr_dt,
                "_creation_verified": True,
            }
        else:
            unverified.append(oid)
    return visible, unverified


def _summarize_slippage_and_coverage(
    eligible_fills: Sequence[dict[str, Any]],
    bench_map: Mapping[int, dict[str, Any]],
) -> dict[str, Any]:
    """在统一母集 eligible_fills 上计算方向感知滑点与三套覆盖率。"""
    total_count = len(eligible_fills)
    total_qty = sum(int(f["qty"]) for f in eligible_fills)
    total_notional = sum(int(f["qty"]) * float(f["price"]) for f in eligible_fills)

    per_fill_bps: list[float] = []
    signed_diff_sum = 0.0
    bench_notional_sum = 0.0
    covered_count = 0
    covered_qty = 0
    covered_notional = 0.0
    unavailable_reasons: Counter[str] = Counter()

    for f in eligible_fills:
        fid = int(f["id"])
        qty = int(f["qty"])
        px = float(f["price"])
        side = str(f["side"]).lower()
        b = bench_map.get(fid)
        b_px = b.get("price") if b else None
        if not _is_finite_pos(b_px):
            reason = (b.get("unavailable_reason") if b else None) or "no_warehouse_provided"
            unavailable_reasons[str(reason)] += 1
            continue
        bench_f = float(b_px)
        signed_diff = (px - bench_f) if side == "buy" else (bench_f - px)
        bps = (signed_diff / bench_f) * 10000.0
        per_fill_bps.append(bps)
        signed_diff_sum += signed_diff * qty
        bench_notional_sum += bench_f * qty
        covered_count += 1
        covered_qty += qty
        covered_notional += qty * px

    return {
        "eligible_fills": total_count,
        "covered_fills": covered_count,
        "coverage_count_ratio": (covered_count / total_count) if total_count > 0 else None,
        "coverage_qty_ratio": (covered_qty / total_qty) if total_qty > 0 else None,
        "coverage_notional_ratio": (
            covered_notional / total_notional if total_notional > 0.0 else None
        ),
        "total_slippage_bps": (
            round((signed_diff_sum / bench_notional_sum) * 10000.0, 4)
            if bench_notional_sum > 0.0
            else None
        ),
        "median_bps": round(m, 4) if (m := _median(per_fill_bps)) is not None else None,
        "p95_bps": round(p, 4) if (p := _percentile(per_fill_bps, 95.0)) is not None else None,
        "max_adverse_bps": round(max(per_fill_bps), 4) if per_fill_bps else None,
        "unavailable_reasons": dict(sorted(unavailable_reasons.items())),
    }


def compute_attribution(
    snapshot: LiveSnapshot,
    *,
    start: date,
    end: date,
    as_of: datetime,
    benchmarks: BenchmarkBundle | None = None,
    commission_rate: float | None = None,
    min_commission: float = 5.0,
    stamp_duty_rate: float = 0.0005,
    transfer_fee_rate: float = 0.00001,
) -> dict[str, Any]:
    """纯函数核心归因计算：双窗口分离、冲突传播、整单最低佣金、双侧整数分守恒。"""
    from qsys.backtest.fees import ACCOUNT_COMMISSION_RATE, AShareFeeModel
    from qsys.core.trading import Side

    if start > end:
        raise ValueError(f"start ({start}) 不能晚于 end ({end})")
    as_of_sh = parse_shanghai_dt(as_of)
    if as_of_sh is None:
        raise ValueError("as_of 时间无效")

    eff_comm = ACCOUNT_COMMISSION_RATE if commission_rate is None else float(commission_rate)
    for name, val in (
        ("commission_rate", eff_comm),
        ("min_commission", min_commission),
        ("stamp_duty_rate", stamp_duty_rate),
        ("transfer_fee_rate", transfer_fee_rate),
    ):
        if not _is_finite_nonneg(val):
            raise ValueError(f"费率参数非法（须为有限非负数）：{name}={val}")

    model_with_min = AShareFeeModel(
        commission_rate=eff_comm,
        min_commission=float(min_commission),
        stamp_duty_rate=float(stamp_duty_rate),
        transfer_fee_rate=float(transfer_fee_rate),
    )
    model_no_min = AShareFeeModel(
        commission_rate=eff_comm,
        min_commission=0.0,
        stamp_duty_rate=float(stamp_duty_rate),
        transfer_fee_rate=float(transfer_fee_rate),
    )

    # --- 1) 全量 <= as_of 关联证据（不受 start 截断） ---
    all_orders_by_id, unverified_creation_orders = _visible_orders_at_as_of(
        snapshot, as_of_sh
    )

    transitions_as_of: list[dict[str, Any]] = []
    transitions_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tr in snapshot.transitions:
        at_dt = parse_shanghai_dt(tr.get("at"))
        if at_dt is None or at_dt > as_of_sh:
            continue
        rec = {**tr, "_at_sh": at_dt}
        transitions_as_of.append(rec)
        transitions_by_order[str(tr["order_id"])].append(rec)

    # 追踪全量成交状态（含畸形时间与 > as_of 成交），防止不完整委托被当整单计费
    orders_with_malformed_fill_time: set[str] = set()
    orders_with_post_as_of_fill: set[str] = set()
    fills_as_of: list[dict[str, Any]] = []
    fills_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in snapshot.fills:
        oid = str(f["order_id"])
        fdt = parse_shanghai_dt(f.get("filled_at"))
        if fdt is None:
            orders_with_malformed_fill_time.add(oid)
            continue
        if fdt > as_of_sh:
            orders_with_post_as_of_fill.add(oid)
            continue
        rec = {**f, "_filled_sh": fdt}
        fills_as_of.append(rec)
        fills_by_order[oid].append(rec)

    rejects_as_of: list[dict[str, Any]] = []
    rejects_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in snapshot.rejects:
        rdt = parse_shanghai_dt(r.get("at"))
        if rdt is None or rdt > as_of_sh:
            continue
        rec = {**r, "_at_sh": rdt}
        rejects_as_of.append(rec)
        rejects_by_order[str(r["order_id"])].append(rec)

    # --- 2) 委托分类与冲突传播（含标的/方向合法性与一致性校验） ---
    window_orders = [
        o
        for o in all_orders_by_id.values()
        if _in_output_window(o["_visible_ts"], start, end, as_of_sh)
    ]

    conflicting_order_ids: set[str] = set()
    order_classifications: dict[str, dict[str, Any]] = {}
    for oid, o in all_orders_by_id.items():
        o_qty = o.get("qty")
        o_side = str(o.get("side") or "").lower()
        o_sym = str(o.get("symbol") or "")
        o_fills = fills_by_order.get(oid, [])
        o_trs = transitions_by_order.get(oid, [])
        o_rejs = rejects_by_order.get(oid, [])

        bad_header = (not _is_pos_int(o_qty)) or (o_side not in _VALID_SIDES) or (not o_sym)
        bad_fill = any(
            (not _is_pos_int(f.get("qty")))
            or (not _is_finite_pos(f.get("price")))
            or (str(f.get("side") or "").lower() != o_side)
            or (str(f.get("symbol") or "") != o_sym)
            for f in o_fills
        )
        filled_qty = sum(int(f["qty"]) for f in o_fills if _is_pos_int(f.get("qty")))

        if bad_header or bad_fill or filled_qty > int(o_qty):
            cls = "conflicting_state"
            conflicting_order_ids.add(oid)
        elif filled_qty == int(o_qty):
            cls = "filled_full"
        elif filled_qty > 0:
            broker_mismatch = False
            explicit_cancel = False
            for tr in o_trs:
                st = str(tr.get("state") or "").lower()
                det = str(tr.get("detail") or "")
                m = _BROKER_RATIO_RE.search(det)
                if m:
                    rep_filled, rep_total = int(m.group(1)), int(m.group(2))
                    if rep_filled > filled_qty or (rep_total != int(o_qty)):
                        broker_mismatch = True
                if st == "cancelled" or "已撤" in det:
                    explicit_cancel = True
            if broker_mismatch:
                cls = "filled_partial_with_broker_mismatch"
            elif explicit_cancel:
                cls = "filled_partial_closed"
            else:
                cls = "filled_partial_open"
        else:
            cls = "unfilled_zero"

        local_block_hits = [
            str(r.get("reason") or "")
            for r in o_rejs
            if any(
                str(r.get("reason") or "").lower().startswith(p)
                for p in _LOCAL_BLOCK_PREFIXES
            )
        ]
        other_reject_reasons = [
            str(r.get("reason") or "")
            for r in o_rejs
            if not any(
                str(r.get("reason") or "").lower().startswith(p)
                for p in _LOCAL_BLOCK_PREFIXES
            )
        ]
        order_classifications[oid] = {
            "order_id": oid,
            "symbol": o_sym,
            "side": o_side,
            "persisted_order_qty": o_qty,
            "filled_qty_as_of": filled_qty,
            "classification": cls,
            "creation_time_verified": bool(o["_creation_verified"]),
            "transition_states_as_of": sorted(
                {str(t.get("state") or "") for t in o_trs}
            ),
            "local_block_reasons": local_block_hits,
            "other_reject_reasons": other_reject_reasons,
        }

    window_order_items = [order_classifications[str(o["order_id"])] for o in window_orders]
    window_class_counts = Counter(item["classification"] for item in window_order_items)
    valid_window_orders = [
        item for item in window_order_items if item["classification"] != "conflicting_state"
    ]
    valid_persisted_orders = len(valid_window_orders)
    valid_persisted_order_qty = sum(int(i["persisted_order_qty"]) for i in valid_window_orders)
    valid_filled_qty = sum(int(i["filled_qty_as_of"]) for i in valid_window_orders)
    any_fill_orders = sum(1 for i in valid_window_orders if i["filled_qty_as_of"] > 0)
    full_fill_orders = sum(
        1 for i in valid_window_orders if i["classification"] == "filled_full"
    )

    # --- 3) 输出窗口内成交与冲突传播 ---
    window_fills = [
        f
        for f in fills_as_of
        if _in_output_window(f["_filled_sh"], start, end, as_of_sh)
    ]
    orphan_fills: list[dict[str, Any]] = []
    conflicting_fills: list[dict[str, Any]] = []
    eligible_fills: list[dict[str, Any]] = []

    for f in window_fills:
        oid = str(f["order_id"])
        f_side = str(f.get("side") or "").lower()
        f_sym = str(f.get("symbol") or "")
        if oid in conflicting_order_ids:
            conflicting_fills.append({"id": f["id"], "order_id": oid, "reason": "conflicting_order"})
            continue
        if (
            (not _is_pos_int(f.get("qty")))
            or (not _is_finite_pos(f.get("price")))
            or (f_side not in _VALID_SIDES)
            or (not f_sym)
        ):
            conflicting_fills.append({"id": f["id"], "order_id": oid, "reason": "invalid_fill_fields"})
            continue
        if oid not in all_orders_by_id:
            orphan_fills.append({
                "id": int(f["id"]),
                "order_id": oid,
                "symbol": f_sym,
                "side": f_side,
                "qty": int(f["qty"]),
                "price": float(f["price"]),
                "filled_at": f["_filled_sh"].isoformat(),
            })
        eligible_fills.append(f)

    # --- 4) 输出窗口内拒单与方向校正（raw_side + resolved_side，强制同标的关联） ---
    window_rejects = [
        r
        for r in rejects_as_of
        if _in_output_window(r["_at_sh"], start, end, as_of_sh)
    ]
    orphan_rejects: list[dict[str, Any]] = []
    resolved_rejects: list[dict[str, Any]] = []
    for r in window_rejects:
        oid = str(r["order_id"])
        r_sym = str(r.get("symbol") or "")
        raw_val = str(r.get("side") or "").lower()
        raw_side = raw_val if raw_val in _VALID_SIDES else (f"invalid:{raw_val}" if raw_val else "unknown")
        header = all_orders_by_id.get(oid)
        o_fills = fills_by_order.get(oid, [])
        header_side = str(header["side"]).lower() if header is not None else None
        header_sym = str(header.get("symbol") or "") if header is not None else None
        if header_side is not None and header_side not in _VALID_SIDES:
            header_side = "invalid"

        # 仅允许合法 raw_side 且非空同标的关联参与推断；非法 raw_side 或空标的直接阻断
        raw_invalid = bool(raw_val) and (raw_val not in _VALID_SIDES)
        sym_missing = not r_sym
        sym_mismatch = (header_sym is not None and header_sym != r_sym) or any(
            str(f.get("symbol") or "") != r_sym for f in o_fills
        )
        fill_sides = {
            (str(f["side"]).lower() if str(f["side"]).lower() in _VALID_SIDES else "invalid")
            for f in o_fills
            if f.get("side") is not None
        }
        if (
            oid in conflicting_order_ids
            or raw_invalid
            or sym_missing
            or sym_mismatch
            or header_side == "invalid"
            or "invalid" in fill_sides
        ):
            resolved_side = "side_conflict"
        elif header_side is not None and fill_sides and (fill_sides != {header_side}):
            resolved_side = "side_conflict"
        elif header_side is not None:
            resolved_side = header_side
        elif len(fill_sides) == 1:
            resolved_side = next(iter(fill_sides))
        elif len(fill_sides) > 1:
            resolved_side = "side_conflict"
        else:
            resolved_side = "unknown"

        entry = {
            "id": int(r["id"]),
            "order_id": oid,
            "symbol": str(r["symbol"]),
            "raw_side": raw_side,
            "resolved_side": resolved_side,
            "qty": r.get("qty"),
            "reason": str(r.get("reason") or ""),
            "at": r["_at_sh"].isoformat(),
        }
        resolved_rejects.append(entry)
        if header is None:
            orphan_rejects.append(entry)

    # --- 5) 滑点、覆盖率与限价改善 ---
    dec_map = benchmarks.decision_by_fill_id if benchmarks else {}
    proxy_map = benchmarks.proxy_by_fill_id if benchmarks else {}
    decision_slippage = _summarize_slippage_and_coverage(eligible_fills, dec_map)
    proxy_slippage = _summarize_slippage_and_coverage(eligible_fills, proxy_map)

    limit_imp_bps: list[float] = []
    limit_diff_sum = 0.0
    limit_notional_sum = 0.0
    invalid_limit_price_fills = 0
    for f in eligible_fills:
        header = all_orders_by_id.get(str(f["order_id"]))
        if header is None:
            continue
        raw_lim = header.get("limit_price")
        if raw_lim is None:
            continue
        if not _is_finite_pos(raw_lim):
            invalid_limit_price_fills += 1
            continue
        lim = float(raw_lim)
        px = float(f["price"])
        qty = int(f["qty"])
        side = str(f["side"]).lower()
        diff = (lim - px) if side == "buy" else (px - lim)
        limit_imp_bps.append((diff / lim) * 10000.0)
        limit_diff_sum += diff * qty
        limit_notional_sum += lim * qty

    limit_improvement = {
        "covered_fills": len(limit_imp_bps),
        "invalid_limit_price_fills": invalid_limit_price_fills,
        "total_improvement_bps": (
            round((limit_diff_sum / limit_notional_sum) * 10000.0, 4)
            if limit_notional_sum > 0.0
            else None
        ),
        "median_bps": round(m, 4) if (m := _median(limit_imp_bps)) is not None else None,
        "p95_bps": round(p, 4) if (p := _percentile(limit_imp_bps, 95.0)) is not None else None,
    }

    def _valid_fee(raw_fee: Any) -> float | None:
        if not _is_finite_nonneg(raw_fee):
            return None
        val = float(raw_fee)
        return val if val <= 1e15 else None

    # --- 6) 代理记账费与整单最低佣金拆解（跨窗/截点后/畸形时间/缺费委托全部排除） ---
    window_fill_ids = {int(f["id"]) for f in eligible_fills}
    cross_window_orders_excluded: list[str] = []
    incomplete_orders_excluded: list[str] = []
    order_fee_breakdowns: list[dict[str, Any]] = []
    total_proxy_fee = 0.0
    total_model_with_min = 0.0
    total_model_no_min = 0.0
    total_min_comm_drag = 0.0
    total_residual = 0.0
    total_fee_order_gross = 0.0

    candidate_fee_oids = sorted({str(f["order_id"]) for f in eligible_fills})
    for oid in candidate_fee_oids:
        header = all_orders_by_id.get(oid)
        if header is None or oid in conflicting_order_ids:
            continue
        cls = order_classifications[oid]["classification"]
        if (
            cls not in ("filled_full", "filled_partial_closed")
            or oid in orders_with_malformed_fill_time
            or oid in orders_with_post_as_of_fill
        ):
            incomplete_orders_excluded.append(oid)
            continue
        all_order_fills = fills_by_order.get(oid, [])
        if not all_order_fills:
            continue
        if any(int(f["id"]) not in window_fill_ids for f in all_order_fills):
            cross_window_orders_excluded.append(oid)
            continue
        if any(_valid_fee(f.get("fee")) is None for f in all_order_fills):
            incomplete_orders_excluded.append(oid)
            continue
        order_gross = sum(int(f["qty"]) * float(f["price"]) for f in all_order_fills)
        if order_gross <= 0.0:
            continue
        side_enum = Side(str(header["side"]).lower())
        sym = str(header["symbol"])
        proxy_sum = sum(float(_valid_fee(f.get("fee")) or 0.0) for f in all_order_fills)
        m_with = model_with_min.fee_for(side_enum, order_gross, symbol=sym)
        m_no = model_no_min.fee_for(side_enum, order_gross, symbol=sym)
        drag = round(m_with - m_no, 2)
        residual = round(proxy_sum - m_with, 2)
        total_proxy_fee += proxy_sum
        total_model_with_min += m_with
        total_model_no_min += m_no
        total_min_comm_drag += drag
        total_residual += residual
        total_fee_order_gross += order_gross
        order_fee_breakdowns.append({
            "order_id": oid,
            "symbol": sym,
            "side": side_enum.value,
            "order_gross": round(order_gross, 4),
            "broker_proxy_fee": round(proxy_sum, 2),
            "model_fee_with_min": m_with,
            "model_fee_no_min": m_no,
            "min_commission_drag": drag,
            "proxy_vs_model_residual": residual,
        })

    fee_attribution = {
        "fee_label": "broker_proxy_fee (FillTracker 代理记账费，非券商实收对账单)",
        "orders_evaluated": len(order_fee_breakdowns),
        "cross_window_orders_excluded": cross_window_orders_excluded,
        "incomplete_orders_excluded": incomplete_orders_excluded,
        "orphan_fills_excluded": len(orphan_fills),
        "total_order_gross": round(total_fee_order_gross, 2),
        "total_broker_proxy_fee": round(total_proxy_fee, 2),
        "total_model_fee_with_min": round(total_model_with_min, 2),
        "total_model_fee_no_min": round(total_model_no_min, 2),
        "total_min_commission_drag": round(total_min_comm_drag, 2),
        "total_proxy_vs_model_residual": round(total_residual, 2),
        "actual_proxy_fee_bps": (
            round((total_proxy_fee / total_fee_order_gross) * 10000.0, 4)
            if total_fee_order_gross > 0.0
            else None
        ),
        "model_no_min_fee_bps": (
            round((total_model_no_min / total_fee_order_gross) * 10000.0, 4)
            if total_fee_order_gross > 0.0
            else None
        ),
        "min_commission_drag_bps": (
            round((total_min_comm_drag / total_fee_order_gross) * 10000.0, 4)
            if total_fee_order_gross > 0.0
            else None
        ),
        "by_order": order_fee_breakdowns,
    }

    # --- 7) 描述性 FIFO 配对（窗口内非冲突有效成交，缺费不报守恒绿灯） ---
    ordered_eligible = sorted(
        eligible_fills, key=lambda f: (f["_filled_sh"], int(f["id"]))
    )
    same_second_counts = Counter(
        (str(f["symbol"]), f["_filled_sh"].replace(microsecond=0).isoformat())
        for f in ordered_eligible
    )
    same_second_ambiguous_groups = sum(1 for c in same_second_counts.values() if c > 1)

    buy_queues: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    descriptive_round_trips: list[dict[str, Any]] = []
    unmatched_sells: list[dict[str, Any]] = []

    # 全窗口缺费计数（含因冲突被排除出 FIFO 的成交）与溢出售价防越界
    def _fee_cents_or_none(raw_fee: Any) -> int | None:
        val = _valid_fee(raw_fee)
        return int(round(val * 100)) if val is not None else None

    window_missing_buy_fee_fills = 0
    window_missing_sell_fee_fills = 0
    window_conflicting_buy_fills = 0
    window_conflicting_sell_fills = 0
    invalid_side_window_fills = 0
    eligible_ids = {int(f["id"]) for f in eligible_fills}
    for f in window_fills:
        f_side = str(f.get("side") or "").lower()
        fc = _fee_cents_or_none(f.get("fee"))
        if f_side == "buy":
            if fc is None:
                window_missing_buy_fee_fills += 1
            if int(f["id"]) not in eligible_ids:
                window_conflicting_buy_fills += 1
        elif f_side == "sell":
            if fc is None:
                window_missing_sell_fee_fills += 1
            if int(f["id"]) not in eligible_ids:
                window_conflicting_sell_fills += 1
        else:
            invalid_side_window_fills += 1

    total_buy_fee_cents = 0
    total_sell_fee_cents = 0
    closed_buy_fee_cents = 0
    closed_sell_fee_cents = 0
    unmatched_sell_fee_cents = 0
    eligible_buy_count = 0
    eligible_sell_count = 0

    ca_by_sym = benchmarks.corporate_actions_by_symbol if benchmarks else {}

    for f in ordered_eligible:
        sym = str(f["symbol"])
        side = str(f["side"]).lower()
        qty = int(f["qty"])
        px = float(f["price"])
        fc = _fee_cents_or_none(f.get("fee"))
        fee_ok = fc is not None
        fee_cents = fc if fc is not None else 0

        if side == "buy":
            eligible_buy_count += 1
            total_buy_fee_cents += fee_cents
            buy_queues[sym].append({
                "fill_id": int(f["id"]),
                "order_id": str(f["order_id"]),
                "symbol": sym,
                "filled_at": f["_filled_sh"],
                "price": px,
                "orig_qty": qty,
                "rem_qty": qty,
                "orig_fee_cents": fee_cents,
                "rem_fee_cents": fee_cents,
                "fee_missing": not fee_ok,
            })
        elif side == "sell":
            eligible_sell_count += 1
            total_sell_fee_cents += fee_cents
            rem_sell_qty = qty
            rem_sell_fee_cents = fee_cents
            q = buy_queues[sym]
            while rem_sell_qty > 0 and q:
                lot = q[0]
                matched = min(rem_sell_qty, lot["rem_qty"])
                if matched == lot["rem_qty"]:
                    alloc_buy_cents = lot["rem_fee_cents"]
                else:
                    alloc_buy_cents = (lot["orig_fee_cents"] * matched) // lot["orig_qty"]
                    alloc_buy_cents = min(alloc_buy_cents, lot["rem_fee_cents"])
                lot["rem_qty"] -= matched
                lot["rem_fee_cents"] -= alloc_buy_cents
                closed_buy_fee_cents += alloc_buy_cents

                if matched == rem_sell_qty:
                    alloc_sell_cents = rem_sell_fee_cents
                else:
                    alloc_sell_cents = (fee_cents * matched) // qty
                    alloc_sell_cents = min(alloc_sell_cents, rem_sell_fee_cents)
                rem_sell_qty -= matched
                rem_sell_fee_cents -= alloc_sell_cents
                closed_sell_fee_cents += alloc_sell_cents

                buy_day = lot["filled_at"].date()
                sell_day = f["_filled_sh"].date()
                ca_hits = [
                    ca
                    for ca in ca_by_sym.get(sym, [])
                    if buy_day.isoformat() <= ca["ex_date"] <= sell_day.isoformat()
                ]
                gross_pnl = (px - lot["price"]) * matched
                buy_notional = lot["price"] * matched
                fee_complete = (not lot["fee_missing"]) and fee_ok
                net_pnl = (
                    round(gross_pnl - (alloc_buy_cents + alloc_sell_cents) / 100.0, 2)
                    if fee_complete
                    else None
                )
                descriptive_round_trips.append({
                    "symbol": sym,
                    "buy_fill_id": lot["fill_id"],
                    "sell_fill_id": int(f["id"]),
                    "buy_at": lot["filled_at"].isoformat(),
                    "sell_at": f["_filled_sh"].isoformat(),
                    "qty": matched,
                    "buy_price": lot["price"],
                    "sell_price": px,
                    "gross_pnl": round(gross_pnl, 2),
                    "gross_return_bps": round((gross_pnl / buy_notional) * 10000.0, 2)
                    if buy_notional > 0
                    else None,
                    "buy_fee_cents": alloc_buy_cents if not lot["fee_missing"] else None,
                    "sell_fee_cents": alloc_sell_cents if fee_ok else None,
                    "net_pnl_after_proxy_fee": net_pnl,
                    "observed_ex_date_hits": ca_hits,
                })
                if lot["rem_qty"] == 0:
                    q.popleft()

            if rem_sell_qty > 0:
                unmatched_sell_fee_cents += rem_sell_fee_cents
                unmatched_sells.append({
                    "fill_id": int(f["id"]),
                    "order_id": str(f["order_id"]),
                    "symbol": sym,
                    "filled_at": f["_filled_sh"].isoformat(),
                    "unmatched_qty": rem_sell_qty,
                    "price": px,
                    "unmatched_sell_fee_cents": rem_sell_fee_cents if fee_ok else None,
                })

    open_lots: list[dict[str, Any]] = []
    open_lots_buy_fee_cents = 0
    for q in buy_queues.values():
        for lot in q:
            open_lots_buy_fee_cents += lot["rem_fee_cents"]
            open_lots.append({
                "fill_id": lot["fill_id"],
                "order_id": lot["order_id"],
                "symbol": lot["symbol"],
                "filled_at": lot["filled_at"].isoformat(),
                "rem_qty": lot["rem_qty"],
                "price": lot["price"],
                "rem_buy_fee_cents": lot["rem_fee_cents"] if not lot["fee_missing"] else None,
            })

    buy_conserved: bool | None = (
        None
        if (
            eligible_buy_count == 0
            and window_missing_buy_fee_fills == 0
            and window_conflicting_buy_fills == 0
            and invalid_side_window_fills == 0
        )
        else (
            invalid_side_window_fills == 0
            and window_missing_buy_fee_fills == 0
            and window_conflicting_buy_fills == 0
            and (closed_buy_fee_cents + open_lots_buy_fee_cents == total_buy_fee_cents)
        )
    )
    sell_conserved: bool | None = (
        None
        if (
            eligible_sell_count == 0
            and window_missing_sell_fee_fills == 0
            and window_conflicting_sell_fills == 0
            and invalid_side_window_fills == 0
        )
        else (
            invalid_side_window_fills == 0
            and window_missing_sell_fee_fills == 0
            and window_conflicting_sell_fills == 0
            and (closed_sell_fee_cents + unmatched_sell_fee_cents == total_sell_fee_cents)
        )
    )

    # --- 8) 策略运行摘要（缺 finished_at / 畸形 / > as_of 绝不放行结果与错误） ---
    runs_summary: list[dict[str, Any]] = []
    for run in snapshot.strategy_runs:
        sess_str = str(run.get("session") or "")
        try:
            sess_day = date.fromisoformat(sess_str)
        except ValueError:
            continue
        if not (start <= sess_day <= end):
            continue
        started_dt = parse_shanghai_dt(run.get("started_at"))
        finished_dt = parse_shanghai_dt(run.get("finished_at"))
        if started_dt is None or started_dt > as_of_sh:
            continue
        if finished_dt is None or finished_dt > as_of_sh:
            runs_summary.append({
                "event_key": run["event_key"],
                "session": sess_str,
                "phase": run["phase"],
                "started_at": started_dt.isoformat(),
                "in_progress_at_as_of": True,
            })
        else:
            runs_summary.append({
                "event_key": run["event_key"],
                "session": sess_str,
                "phase": run["phase"],
                "started_at": started_dt.isoformat(),
                "finished_at": finished_dt.isoformat(),
                "in_progress_at_as_of": False,
                "candidates": run.get("candidates"),
                "routed": run.get("routed"),
                "passed": run.get("passed"),
                "orders": run.get("orders"),
                "rejects": run.get("rejects"),
                "summary": run.get("summary"),
                "error": run.get("error"),
            })

    event_set_sha256 = _canonical_json_sha256({
        "orders": [o["order_id"] for o in window_orders],
        "fills": [int(f["id"]) for f in window_fills],
        "rejects": [int(r["id"]) for r in window_rejects],
        "runs": [r["event_key"] for r in runs_summary],
    })

    return {
        "schema_version": SCHEMA_VERSION,
        "available": True,
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "as_of": as_of_sh.isoformat(),
            "timezone": "Asia/Shanghai",
        },
        "calibration_gate": {
            "opening_position_verified": False,
            "lineage_verified": False,
            "corporate_actions_complete_coverage_verified": False,
            "calibration_ready": False,
            "recommendation": "stage1_descriptive_audit_only_keep_params_frozen",
        },
        "orders_summary": {
            "total_window_orders": len(window_order_items),
            "conflicting_orders": window_class_counts.get("conflicting_state", 0),
            "valid_persisted_orders": valid_persisted_orders,
            "valid_persisted_order_qty": valid_persisted_order_qty,
            "valid_filled_qty": valid_filled_qty,
            "overall_qty_fill_rate": (
                round(valid_filled_qty / valid_persisted_order_qty, 6)
                if valid_persisted_order_qty > 0
                else None
            ),
            "any_fill_order_rate": (
                round(any_fill_orders / valid_persisted_orders, 6)
                if valid_persisted_orders > 0
                else None
            ),
            "full_fill_order_rate": (
                round(full_fill_orders / valid_persisted_orders, 6)
                if valid_persisted_orders > 0
                else None
            ),
            "by_classification": dict(sorted(window_class_counts.items())),
            "unverified_creation_orders": sorted(unverified_creation_orders),
            "orphan_fills_count": len(orphan_fills),
            "orphan_rejects_count": len(orphan_rejects),
            "orders": window_order_items,
            "orphan_fills": orphan_fills,
            "conflicting_fills": conflicting_fills,
        },
        "rejects_summary": {
            "total_window_rejects": len(resolved_rejects),
            "by_resolved_side": dict(
                sorted(Counter(r["resolved_side"] for r in resolved_rejects).items())
            ),
            "items": resolved_rejects,
        },
        "slippage": {
            "decision_benchmark": decision_slippage,
            "execution_proxy_benchmark": proxy_slippage,
            "limit_improvement": limit_improvement,
        },
        "fee_attribution": fee_attribution,
        "descriptive_fifo": {
            "carry_in": False,
            "same_second_ambiguous_groups": same_second_ambiguous_groups,
            "round_trips_count": len(descriptive_round_trips),
            "open_lots_count": len(open_lots),
            "unmatched_sells_count": len(unmatched_sells),
            "fee_conservation_cents": {
                "missing_buy_fee_fills": window_missing_buy_fee_fills,
                "missing_sell_fee_fills": window_missing_sell_fee_fills,
                "conflicting_buy_fills": window_conflicting_buy_fills,
                "conflicting_sell_fills": window_conflicting_sell_fills,
                "invalid_side_window_fills": invalid_side_window_fills,
                "total_buy_fee_cents": total_buy_fee_cents,
                "closed_buy_fee_cents": closed_buy_fee_cents,
                "open_lots_buy_fee_cents": open_lots_buy_fee_cents,
                "buy_conserved": buy_conserved,
                "total_sell_fee_cents": total_sell_fee_cents,
                "closed_sell_fee_cents": closed_sell_fee_cents,
                "unmatched_sell_fee_cents": unmatched_sell_fee_cents,
                "sell_conserved": sell_conserved,
            },
            "round_trips": descriptive_round_trips,
            "open_lots": open_lots,
            "unmatched_sells": unmatched_sells,
        },
        "strategy_runs_count": len(runs_summary),
        "strategy_runs": runs_summary,
        "metadata": {
            "resolved_state_path": str(snapshot.resolved_path),
            "event_set_sha256": event_set_sha256,
            "optional_columns_present": snapshot.optional_columns,
            "missing_tables": snapshot.missing_tables,
            "fee_model": {
                "commission_rate": eff_comm,
                "min_commission": float(min_commission),
                "stamp_duty_rate": float(stamp_duty_rate),
                "transfer_fee_rate": float(transfer_fee_rate),
            },
            "warehouse_files_read": benchmarks.read_files if benchmarks else [],
            "corporate_actions_file_present": (
                benchmarks.corporate_actions_file_present if benchmarks else None
            ),
            "python_executable": sys.executable,
            "sys_prefix": sys.prefix,
            "script_sha256": _sha256_file(Path(__file__).resolve()),
        },
        "caveats": [
            "阶段一定位于纯描述性只读执行审计，calibration_ready 固定为 false。",
            "live_runtime_fills.fee 为 FillTracker 代理记账费，非券商实收对账单。",
            "live_runtime_fills 存在 UNIQUE(order_id, filled_at, qty, price) 约束，同秒同价同量双笔成交可能被上游去重。",
            "live_orders.created_at 为调度计划时刻而非物理落库时刻；委托截点可见性以 created transition 为准，无有效 created transition 者仅留诊断。",
            "live_strategy_runs 采用 INSERT OR REPLACE 按 event_key 覆写，历史 as_of 无法重建被同键覆盖的旧记录。",
            "bar_minute_1m 历史规范路径中付费源 visible_at 为 dt+1min、其余源为 dt，收盘发布路径写入实时 received_at；decision_benchmark 为仓库规范参考价而非实盘盘口报价。",
        ],
    }


# =====================================================================
# PR 2a: 内置受审 Structural V1.2 离线只读参考回测信号对齐（v2）
# =====================================================================

_STRUCTURAL_V1_2_PARAM_SPECS_RAW: dict[str, dict[str, Any]] = {
    "require_auction_volume": {"type": "bool", "default": True},
    "gate_enabled": {"type": "bool", "default": True},
    "auction_at": {"type": "str", "default": "09:30", "choices": ["09:30", "09:25:10"]},
    "entry_price_buffer": {"type": "float", "default": 0.002, "min": 0.0, "max": 0.2},
    "sizing_price_buffer": {"type": "float", "default": 0.002, "min": 0.0, "max": 0.2},
}

_PUBLISHED_TRANSITION_STATES = frozenset({
    "broker_accepted",
    "accepted",
    "partial_filled",
    "partially_filled",
    "filled",
    "cancelled",
    "canceled",
    "expired",
    "broker_rejected",
    "rejected",
})


class _MissingRequiredMarketDataError(RuntimeError):
    """必需行情或日历覆盖缺口，触发 fail-closed 拒绝对齐。"""


def _reject_non_finite_json_constant(token: str) -> Any:
    raise ValueError(f"JSON 参数包含非法非有限常量：{token}")


def _assert_all_finite_values(obj: Any, path: str = "params") -> None:
    if isinstance(obj, bool) or obj is None or isinstance(obj, str):
        return
    if isinstance(obj, (int, float)):
        if not math.isfinite(float(obj)):
            raise ValueError(f"参数非有限数值：{path}={obj}")
        return
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            _assert_all_finite_values(v, f"{path}.{k}")
        return
    if isinstance(obj, (list, tuple)):
        for idx, v in enumerate(obj):
            _assert_all_finite_values(v, f"{path}[{idx}]")
        return


def _read_regular_no_symlink_text(path: Path) -> str:
    abs_p = Path(os.path.abspath(str(path)))
    if _has_symlink_component(abs_p):
        raise ValueError(f"参数文件路径包含软链接，拒绝读取：{path}")
    try:
        st = abs_p.lstat()
    except OSError as exc:
        raise ValueError(f"无法读取参数文件 {path}：{exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"参数路径不是普通文件：{path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(abs_p), flags)
    except OSError as exc:
        raise ValueError(f"无法打开参数文件 {path}：{exc}") from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError(f"参数路径打开后非普通文件：{path}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8")
    except OSError as exc:
        raise ValueError(f"读取参数文件失败 {path}：{exc}") from exc
    finally:
        os.close(fd)


def _load_reference_params(
    *,
    strategy_key: str,
    params_file: Path | None,
    params_json: str | None,
    max_position_value: float | None,
) -> dict[str, Any]:
    """解析并严格校验内置受审策略参数（转换后再逐值检查 math.isfinite）。"""
    if strategy_key not in ALLOWED_REFERENCE_STRATEGIES:
        raise ValueError(
            f"不支持的参考策略标识：{strategy_key}；允许值：{sorted(ALLOWED_REFERENCE_STRATEGIES)}"
        )
    if params_file is not None and params_json is not None:
        raise ValueError("--reference-params-file 与 --reference-params-json 互斥")

    raw_text: str | None = None
    if params_file is not None:
        raw_text = _read_regular_no_symlink_text(params_file)
    elif params_json is not None:
        raw_text = params_json

    raw_params: dict[str, Any] = {}
    if raw_text is not None:
        parsed = json.loads(raw_text, parse_constant=_reject_non_finite_json_constant)
        if not isinstance(parsed, dict):
            raise ValueError("参考策略参数顶层必须为 JSON object")
        _assert_all_finite_values(parsed)
        for k, v in parsed.items():
            spec_def = _STRUCTURAL_V1_2_PARAM_SPECS_RAW.get(str(k))
            if spec_def is not None and spec_def["type"] in ("float", "int", "str") and isinstance(v, bool):
                raise ValueError(f"参数 {k} 不允许传入布尔值：{v}")
        raw_params = dict(parsed)

    from qsys.strategy.parameters import ParameterSpec, validate_parameters

    specs = tuple(
        ParameterSpec(
            name=name,
            type=str(spec["type"]),
            default=spec["default"],
            label=name,
            description="",
            minimum=spec.get("min"),
            maximum=spec.get("max"),
            choices=tuple(spec["choices"]) if "choices" in spec else (),
        )
        for name, spec in _STRUCTURAL_V1_2_PARAM_SPECS_RAW.items()
    )
    typed = dict(validate_parameters(specs, raw_params))
    _assert_all_finite_values(typed)

    if max_position_value is not None:
        if not _is_finite_pos(max_position_value):
            raise ValueError(f"--reference-max-position-value 必须为有限正数：{max_position_value}")
        typed["max_position_value"] = float(max_position_value)
    return typed


def _structural_code_fingerprint() -> str:
    """复用 qsys.live.lineage.structural_code_fingerprint，保证 PR 2a/2b 100% 同源。"""
    from qsys.live.lineage import structural_code_fingerprint

    return structural_code_fingerprint()


def _normalize_core_structural_params(raw: Mapping[str, Any]) -> dict[str, Any]:
    """仅对 _STRUCTURAL_V1_2_PARAM_SPECS_RAW 核心策略键集归一化（动态风控字段不触发漂移）。"""
    out: dict[str, Any] = {}
    for k, spec in _STRUCTURAL_V1_2_PARAM_SPECS_RAW.items():
        val = raw.get(k, spec["default"])
        if spec["type"] == "bool":
            out[k] = bool(val)
        elif spec["type"] == "float":
            out[k] = round(float(val), 10)
        else:
            out[k] = str(val)
    return out


def _evaluate_lineage_verification(
    snapshot: LiveSnapshot,
    *,
    start: date,
    end: date,
    as_of: datetime,
    reference_structural_sha256: str,
    reference_params: Mapping[str, Any],
    alignment_available: bool = True,
) -> dict[str, Any]:
    """PR 2b 严格谱系连续性核验：防 N->N-1->N 回滚空档、空窗口假阳性与跨周误裁剪。"""
    as_of_sh = as_of.astimezone(SHANGHAI)
    reasons: list[str] = []
    if not alignment_available:
        reasons.append("reference_alignment_unavailable")

    has_strat_tbl = (
        "live_strategy_lineage" in snapshot.present_tables or bool(snapshot.strategy_lineage)
    )
    has_event_tbl = (
        "live_event_lineage" in snapshot.present_tables or bool(snapshot.event_lineage)
    )
    if not has_strat_tbl:
        reasons.append("missing_table:live_strategy_lineage")
    if not has_event_tbl:
        reasons.append("missing_table:live_event_lineage")

    # 1) 收集窗口内全部应被覆盖的实盘委托、已完成策略运行与已完成事件
    visible_orders, unverified_creation = _visible_orders_at_as_of(snapshot, as_of_sh)
    known_order_ids = {str(o["order_id"]) for o in snapshot.orders}

    window_visible_orders: dict[str, dict[str, Any]] = {}
    for oid, o in visible_orders.items():
        ev = parse_event_key(o.get("event_key"))
        ev_day = ev.get("day") or o["_visible_ts"].date()
        if start <= ev_day <= end:
            window_visible_orders[oid] = o

    # 窗口内缺 created transition 的委托或孤儿回报阻断 lineage_verified
    unverified_in_window = 0
    for oid in unverified_creation:
        o = next((x for x in snapshot.orders if str(x["order_id"]) == oid), None)
        if o is None:
            continue
        ev = parse_event_key(o.get("event_key"))
        hdt = parse_shanghai_dt(o.get("created_at"))
        d = ev.get("day") or (hdt.date() if hdt is not None else None)
        if d is not None and start <= d <= end:
            unverified_in_window += 1
    if unverified_in_window > 0:
        reasons.append(f"unverified_creation_orders_in_window:{unverified_in_window}")

    orphan_fills = sum(
        1
        for f in snapshot.fills
        if str(f["order_id"]) not in known_order_ids
        and (dt := parse_shanghai_dt(f.get("filled_at"))) is not None
        and dt <= as_of_sh
        and start <= dt.date() <= end
    )
    orphan_rejects = sum(
        1
        for r in snapshot.rejects
        if str(r["order_id"]) not in known_order_ids
        and (dt := parse_shanghai_dt(r.get("at"))) is not None
        and dt <= as_of_sh
        and start <= dt.date() <= end
    )
    if orphan_fills > 0 or orphan_rejects > 0:
        reasons.append(f"orphan_reports_in_window:fills={orphan_fills},rejects={orphan_rejects}")

    required_event_keys: set[str] = set()
    for o in window_visible_orders.values():
        ek = str(o.get("event_key") or "").strip()
        if ek:
            required_event_keys.add(ek)
    for run in snapshot.strategy_runs:
        try:
            sess_d = date.fromisoformat(str(run.get("session") or ""))
        except ValueError:
            continue
        if not (start <= sess_d <= end):
            continue
        fin_raw = str(run.get("finished_at") or "").strip()
        if not fin_raw:
            continue
        fin_dt = parse_shanghai_dt(fin_raw)
        if fin_dt is None:
            reasons.append(f"malformed_timestamp_in_window:strategy_run:{run.get('event_key')}")
            continue
        if fin_dt > as_of_sh:
            continue
        ek = str(run.get("event_key") or "").strip()
        if ek:
            required_event_keys.add(ek)
    for ev in snapshot.live_events:
        parsed_ev = parse_event_key(ev.get("event_key"))
        ev_d = parsed_ev.get("day")
        if ev_d is None:
            sched_dt = parse_shanghai_dt(ev.get("scheduled_at"))
            ev_d = sched_dt.date() if sched_dt is not None else None
        if ev_d is None or not (start <= ev_d <= end):
            continue
        comp_raw = str(ev.get("completed_at") or "").strip()
        if not comp_raw:
            continue
        comp_dt = parse_shanghai_dt(comp_raw)
        if comp_dt is None:
            reasons.append(f"malformed_timestamp_in_window:live_event:{ev.get('event_key')}")
            continue
        if comp_dt > as_of_sh:
            continue
        ek = str(ev.get("event_key") or "").strip()
        if ek:
            required_event_keys.add(ek)

    if not window_visible_orders and not required_event_keys:
        reasons.append("empty_window_no_live_activity")

    # 2) 按严格 recorded_at_utc <= as_of 聚合 live_event_lineage（按 event_key 聚合 order_ids 并集）
    ev_lineage_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ev_orders_union: dict[str, set[str]] = defaultdict(set)
    for row in snapshot.event_lineage:
        rec_dt = parse_shanghai_dt(row.get("recorded_at_utc"))
        if rec_dt is None or rec_dt > as_of_sh:
            continue
        ek = str(row.get("event_key") or "").strip()
        if not ek:
            continue
        ev_lineage_by_key[ek].append(row)
        try:
            oids = json.loads(str(row.get("order_ids_json") or "[]"))
            if isinstance(oids, list):
                ev_orders_union[ek].update(str(x) for x in oids if str(x))
            else:
                reasons.append(f"malformed_event_lineage_order_ids:{ek}")
        except (ValueError, TypeError):
            reasons.append(f"malformed_event_lineage_order_ids:{ek}")

    missing_event_keys = sorted(ek for ek in required_event_keys if ek not in ev_lineage_by_key)
    if missing_event_keys:
        reasons.append(f"uncovered_event_keys:{len(missing_event_keys)}")

    missing_order_ids: list[str] = []
    for oid, o in window_visible_orders.items():
        ek = str(o.get("event_key") or "").strip()
        if oid not in ev_orders_union.get(ek, set()):
            missing_order_ids.append(oid)
    if missing_order_ids:
        reasons.append(f"uncovered_order_ids:{len(missing_order_ids)}")

    # 3) 按 run_instance_id 关联 live_strategy_lineage（不按 session 裁剪，支持跨周常驻进程）
    strat_by_id: dict[str, dict[str, Any]] = {}
    for row in snapshot.strategy_lineage:
        rec_dt = parse_shanghai_dt(row.get("recorded_at_utc"))
        if rec_dt is None or rec_dt > as_of_sh:
            continue
        rid = str(row.get("run_instance_id") or "").strip()
        if rid:
            strat_by_id[rid] = row

    referenced_run_ids: set[str] = set()
    for ek in required_event_keys:
        for row in ev_lineage_by_key.get(ek, ()):
            rid = str(row.get("run_instance_id") or "").strip()
            if not rid:
                reasons.append(f"empty_run_instance_id:{ek}")
            else:
                referenced_run_ids.add(rid)

    missing_run_ids = sorted(rid for rid in referenced_run_ids if rid not in strat_by_id)
    if missing_run_ids:
        reasons.append(f"missing_strategy_lineage_run_ids:{len(missing_run_ids)}")

    matched_strat_rows = [strat_by_id[rid] for rid in sorted(referenced_run_ids) if rid in strat_by_id]
    strategy_shas = sorted({str(r.get("strategy_sha256") or "") for r in matched_strat_rows})
    structural_shas = sorted({str(r.get("structural_code_sha256") or "") for r in matched_strat_rows})
    runtime_shas = sorted({str(r.get("runtime_code_sha256") or "") for r in matched_strat_rows})
    release_wheel_shas = sorted({
        str(r.get("release_wheel_sha256")) for r in matched_strat_rows if r.get("release_wheel_sha256")
    })

    if matched_strat_rows:
        if len(strategy_shas) != 1 or not strategy_shas[0]:
            reasons.append("strategy_sha256_drift_or_empty")
        if len(structural_shas) != 1 or not structural_shas[0]:
            reasons.append("structural_code_sha256_drift_or_empty")
        elif structural_shas[0] != reference_structural_sha256:
            reasons.append("structural_code_sha256_mismatch_with_reference")
        if len(runtime_shas) != 1 or not runtime_shas[0]:
            reasons.append("runtime_code_sha256_drift_or_empty")

        ref_core_params = _normalize_core_structural_params(reference_params)
        norm_param_sets: set[str] = set()
        for r in matched_strat_rows:
            try:
                p_obj = json.loads(str(r.get("params_json") or "{}"))
                if not isinstance(p_obj, dict):
                    reasons.append("malformed_strategy_lineage_params")
                    continue
                norm_p = _normalize_core_structural_params(p_obj)
                norm_param_sets.add(_canonical_json_sha256(norm_p))
            except (ValueError, TypeError):
                reasons.append("malformed_strategy_lineage_params")
        if len(norm_param_sets) > 1:
            reasons.append("core_strategy_params_drift")
        elif len(norm_param_sets) == 1:
            if next(iter(norm_param_sets)) != _canonical_json_sha256(ref_core_params):
                reasons.append("core_strategy_params_mismatch_with_reference")
    elif not missing_event_keys and required_event_keys:
        reasons.append("no_referenced_strategy_lineage_rows")

    verified = len(reasons) == 0
    return {
        "lineage_verified": verified,
        "lineage_as_of_cutoff": as_of_sh.isoformat(),
        "tables_present": {
            "live_strategy_lineage": has_strat_tbl,
            "live_event_lineage": has_event_tbl,
        },
        "required_event_keys_count": len(required_event_keys),
        "covered_event_keys_count": len(required_event_keys) - len(missing_event_keys),
        "required_orders_count": len(window_visible_orders),
        "covered_orders_count": len(window_visible_orders) - len(missing_order_ids),
        "referenced_run_instance_ids": sorted(referenced_run_ids),
        "strategy_sha256_values": strategy_shas,
        "structural_code_sha256_values": structural_shas,
        "runtime_code_sha256_values": runtime_shas,
        "release_wheel_sha256_values": release_wheel_shas,
        "unverified_reasons": sorted(set(reasons)),
    }


def _sha256_file_nofollow(path: Path) -> tuple[int, str]:
    """经 O_NOFOLLOW 打开普通文件并计算 (字节数, SHA-256)。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"路径打开后非普通文件：{path}")
        h = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
        return total, h.hexdigest()
    finally:
        os.close(fd)


def _snapshot_warehouse_tree_digest(
    warehouse_root: Path, *, verify_content_sha256: bool = False
) -> dict[str, Any]:
    """扫描只读 Warehouse 全量文件树，返回规范摘要与文件数（防并发读写撕裂）。

    默认采用毫秒级全树元数据指纹（相对路径 + st_dev/st_ino/st_size/st_mtime_ns/st_ctime_ns），
    避免对数十 GiB 离线仓库重复读取百 GiB 字节；显式开启 ``verify_content_sha256=True`` 时
    经 ``O_NOFOLLOW`` 逐文件计算完整内容 SHA-256。
    """
    abs_root = Path(os.path.abspath(str(warehouse_root)))
    if _has_symlink_component(abs_root):
        raise ValueError(f"Warehouse 路径包含软链接，拒绝读取：{warehouse_root}")
    if not abs_root.exists() or not abs_root.is_dir():
        raise ValueError(f"Warehouse 目录不存在：{warehouse_root}")

    def _raise_walk_error(exc: OSError) -> None:
        raise exc

    records: list[list[Any]] = []
    for dirpath, dirnames, filenames in os.walk(
        abs_root, followlinks=False, onerror=_raise_walk_error
    ):
        dirnames.sort()
        filenames.sort()
        cur_dir = Path(dirpath)
        for dn in dirnames:
            sub = cur_dir / dn
            if sub.is_symlink():
                raise ValueError(f"Warehouse 目录内包含软链接：{sub}")
        for fn in filenames:
            fp = cur_dir / fn
            st = fp.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Warehouse 内包含软链接文件：{fp}")
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Warehouse 内包含非普通文件：{fp}")
            rel = fp.relative_to(abs_root).as_posix()
            if verify_content_sha256:
                size_bytes, digest = _sha256_file_nofollow(fp)
                records.append([rel, size_bytes, digest])
            else:
                records.append([
                    rel,
                    int(st.st_dev),
                    int(st.st_ino),
                    int(st.st_size),
                    int(st.st_mtime_ns),
                    int(st.st_ctime_ns),
                ])
    return {
        "digest_mode": "content_sha256" if verify_content_sha256 else "metadata_stat",
        "file_count": len(records),
        "tree_sha256": _canonical_json_sha256(records),
    }


def _load_authoritative_calendar(
    query: Any, start: date, end: date
) -> tuple[Any, list[date], date | None, str | None]:
    """用权威 SSE 交易日历（前扩 30 自然日）构造 AShareCalendar 并校验连续唯一性。"""
    from qsys.core.calendar import AShareCalendar

    cal_start = start - timedelta(days=30)
    frame = query.trading_calendar(cal_start, end, market="SSE", open_only=False)
    if frame is None or frame.height == 0:
        return None, [], None, "missing_authoritative_calendar"

    seen: dict[date, bool] = {}
    for row in frame.iter_rows(named=True):
        raw_dt = row.get("dt")
        if isinstance(raw_dt, datetime):
            d = raw_dt.date()
        elif isinstance(raw_dt, date):
            d = raw_dt
        else:
            try:
                d = date.fromisoformat(str(raw_dt))
            except ValueError:
                return None, [], None, f"invalid_calendar_date:{raw_dt}"
        if d in seen:
            return None, [], None, f"duplicate_calendar_date:{d.isoformat()}"
        raw_open = row.get("is_open")
        if isinstance(raw_open, bool):
            is_open = raw_open
        elif isinstance(raw_open, int) and raw_open in (0, 1):
            is_open = bool(raw_open)
        else:
            return None, [], None, f"invalid_calendar_is_open:{d.isoformat()}:{raw_open}"
        seen[d] = is_open

    expected_days = (end - cal_start).days + 1
    for offset in range(expected_days):
        d = cal_start + timedelta(days=offset)
        if d not in seen:
            return None, [], None, f"missing_calendar_date:{d.isoformat()}"

    open_sessions = sorted(d for d, flag in seen.items() if flag)
    calendar = AShareCalendar(open_sessions)
    window_sessions = list(calendar.sessions_in_range(start, end))
    if not window_sessions:
        return calendar, [], None, "no_trading_sessions_in_window"
    prev_sess = calendar.prev_session(window_sessions[0])
    if prev_sess is None:
        return calendar, window_sessions, None, "missing_prev_session_before_start"
    return calendar, window_sessions, prev_sess, None


def _verify_required_market_coverage(
    market_data: Any,
    query: Any,
    calendar: Any,
    prev_session: date,
    window_sessions: Sequence[date],
) -> str | None:
    """校验 market_regime / flags / 日线在 [prev_session, end] 完整覆盖（缺口即 fail-closed）。"""
    required_sessions = sorted({prev_session, *window_sessions})
    req_set = set(required_sessions)
    end_day = window_sessions[-1]

    try:
        regime = market_data.market_regime(prev_session, end_day)
    except TypeError:
        regime = market_data.market_regime()
    except Exception as exc:
        return f"market_regime_load_failed:{exc}"
    if regime is None or regime.height == 0:
        return "missing_market_regime_coverage"
    regime_days = {
        r.date() if isinstance(r, datetime) else r
        for r in regime["dt"].to_list()
        if r is not None
    }
    missing_regime = sorted(req_set - regime_days)
    if missing_regime:
        return f"missing_market_regime_days:{missing_regime[0].isoformat()}"

    try:
        flags = market_data.daily_flags(prev_session, end_day)
    except Exception as exc:
        return f"flags_load_failed:{exc}"
    if flags is None or flags.height == 0:
        return "missing_flags_coverage"
    flag_days = {
        r.date() if isinstance(r, datetime) else r
        for r in flags["dt"].to_list()
        if r is not None
    }
    missing_flags = sorted(req_set - flag_days)
    if missing_flags:
        return f"missing_flags_days:{missing_flags[0].isoformat()}"

    try:
        daily = market_data.daily_bars(None, prev_session, end_day)
    except Exception as exc:
        return f"daily_bars_load_failed:{exc}"
    if daily is None or daily.height == 0:
        return "missing_daily_bars_coverage"
    daily_days = {
        r.date() if isinstance(r, datetime) else r
        for r in daily["dt"].to_list()
        if r is not None
    }
    missing_daily = sorted(req_set - daily_days)
    if missing_daily:
        return f"missing_daily_bars_days:{missing_daily[0].isoformat()}"

    return None


@dataclass(frozen=True)
class _CapturedIntent:
    session: date
    phase: str
    scheduled_time: str
    created_at: datetime
    symbol: str
    side: str
    qty: int
    limit_price: float | None
    branch_tag: str


class _OrderSubmitRecorder:
    """透明转发 OrderApi，记录每笔 submit 瞬间的调度槽与四类分支标签。"""

    def __init__(
        self,
        inner: Any,
        *,
        sink: list[_CapturedIntent],
        session: date,
        phase: str,
        scheduled_time: str,
        created_at: datetime,
        state: Mapping[str, Any],
    ) -> None:
        self._inner = inner
        self._sink = sink
        self._session = session
        self._phase = phase
        self._scheduled_time = scheduled_time
        self._created_at = created_at
        self._state = state

    def submit(
        self,
        symbol: Any,
        side: Any,
        qty: int,
        order_type: Any = None,
        limit_price: float | None = None,
    ) -> None:
        from qsys.core.trading import OrderType

        ot = OrderType.MARKET if order_type is None else order_type
        tags = self._state.get("tags")
        raw_tag = tags.get(symbol) if isinstance(tags, Mapping) else None
        if raw_tag is None and isinstance(tags, Mapping):
            raw_tag = tags.get(str(symbol))
        tag_str = str(raw_tag) if str(raw_tag) in KNOWN_BRANCH_TAGS else "unknown_branch"
        side_str = side.value if hasattr(side, "value") else str(side).lower()
        self._sink.append(
            _CapturedIntent(
                session=self._session,
                phase=self._phase,
                scheduled_time=self._scheduled_time,
                created_at=self._created_at,
                symbol=str(symbol),
                side=side_str,
                qty=int(qty),
                limit_price=float(limit_price) if limit_price is not None else None,
                branch_tag=tag_str,
            )
        )
        self._inner.submit(symbol, side, qty, ot, limit_price)

    def target_qty(self, symbol: Any, qty: int) -> None:
        current = self._inner._portfolio.position(symbol).total_qty
        diff = qty - current
        if diff == 0:
            return
        from qsys.core.trading import Side

        side = Side.BUY if diff > 0 else Side.SELL
        self.submit(symbol, side, abs(diff))

    def target_value(self, symbol: Any, value: float) -> None:
        price = self._inner._price_of(symbol)
        self.target_qty(symbol, int(value / price))

    def target_weight(self, symbol: Any, weight: float) -> None:
        if not 0.0 <= weight <= 1.0:
            raise ValueError(f"weight must be in [0, 1]: {weight}")
        self.target_value(symbol, self._inner._portfolio.total_value * weight)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ProxyContext:
    """替换 ctx.order 为透明记录代理，其余属性原样透传。"""

    def __init__(self, inner: Any, order_proxy: _OrderSubmitRecorder) -> None:
        self._inner = inner
        self.order = order_proxy

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ReferenceStrategyProxy:
    """零侵入代理内置 StructuralStrategy，捕获意图槽、四类标签、收盘持仓与候选开盘价缺口。"""

    def __init__(
        self,
        inner: Any,
        *,
        market_data: Any,
        universe_symbols: Sequence[str],
    ) -> None:
        self._inner = inner
        self._market_data = market_data
        self._universe_set = frozenset(universe_symbols)
        self.captured_intents: list[_CapturedIntent] = []
        self.eod_positions_by_session: dict[date, dict[str, int]] = {}
        self.auction_clock: dtime = dtime(9, 30)

    def on_init(self, ctx: Any) -> None:
        self._inner.on_init(ctx)
        sched = getattr(ctx, "schedule", None)
        if sched is not None:
            raw_at = getattr(sched, "auction_time", None) or getattr(sched, "_auction_at", None)
            if isinstance(raw_at, dtime):
                self.auction_clock = raw_at

    def on_session_start(self, ctx: Any) -> None:
        hook = getattr(self._inner, "on_session_start", None)
        if hook is None:
            return
        moment = ctx.now
        session = moment.date()
        proxy = _OrderSubmitRecorder(
            ctx.order,
            sink=self.captured_intents,
            session=session,
            phase="session_start",
            scheduled_time=moment.strftime("%H:%M:%S"),
            created_at=moment,
            state=ctx.state,
        )
        hook(_ProxyContext(ctx, proxy))

    def _check_tradable_candidate_open_coverage(self, ctx: Any, session: date) -> None:
        """H2 编码放行条件：非权威确认停牌的可交易候选（含昨日选股候选池与当日池）缺当日开盘价时 fail-closed。"""
        prev_sess = ctx.calendar.prev_session(session) if getattr(ctx, "calendar", None) is not None else None
        cand_syms_set: set[str] = set()
        for check_day in [d for d in (prev_sess, session) if d is not None]:
            flags_df = self._market_data.daily_flags(check_day, check_day)
            if flags_df is None or flags_df.height == 0:
                raise _MissingRequiredMarketDataError(f"{check_day}: 缺少 daily_flags 记录")
            for row in flags_df.iter_rows(named=True):
                sym = str(row.get("symbol") or "")
                if sym in self._universe_set:
                    cand_syms_set.add(sym)
        cand_syms = sorted(cand_syms_set)
        if not cand_syms:
            return
        suspended = set(self._market_data.suspended_symbols(cand_syms, session))
        tradable_syms = set(cand_syms) - suspended
        if not tradable_syms:
            return
        bars_df = self._market_data.daily_bars(sorted(tradable_syms), session, session)
        valid_open_syms: set[str] = set()
        if bars_df is not None and bars_df.height > 0:
            for row in bars_df.iter_rows(named=True):
                sym = str(row.get("symbol") or "")
                op = row.get("open")
                if _is_finite_pos(op):
                    valid_open_syms.add(sym)
        missing_open = sorted(tradable_syms - valid_open_syms)
        if missing_open:
            sample = ", ".join(missing_open[:5])
            raise _MissingRequiredMarketDataError(
                f"{session}: 非停牌可交易候选缺当日开盘价（共 {len(missing_open)} 只，如 {sample}）"
            )

    def _check_selection_missing_data_traces(self, session: date) -> None:
        """H2 闭环：核查 StructuralSelection.traces，禁止因缺历史日线/历史空值/缺开盘价静默跳过。"""
        sel = getattr(self._inner, "_selection", None)
        traces = getattr(sel, "traces", None) if sel is not None else None
        if not traces:
            return
        missing_reasons = {"missing_history", "missing_open", "history_has_nulls"}
        bad_traces = [
            t for t in traces
            if str(t.get("terminal_reason") or "") in missing_reasons
        ]
        if not bad_traces:
            return
        bad_syms = sorted({str(t.get("symbol") or "") for t in bad_traces if t.get("symbol")})
        suspended = set(self._market_data.suspended_symbols(bad_syms, session)) if bad_syms else set()
        non_suspended_bad = [
            f"{t.get('symbol')}:{t.get('terminal_reason')}"
            for t in bad_traces
            if str(t.get("symbol") or "") not in suspended
        ]
        if non_suspended_bad:
            raise _MissingRequiredMarketDataError(
                f"{session}: 选股阶段发现非停牌候选必需行情缺口（{', '.join(non_suspended_bad[:5])}）"
            )

    def on_auction(self, ctx: Any) -> None:
        moment = ctx.now
        session = moment.date()
        self.auction_clock = moment.time()
        self._check_tradable_candidate_open_coverage(ctx, session)
        proxy = _OrderSubmitRecorder(
            ctx.order,
            sink=self.captured_intents,
            session=session,
            phase="auction",
            scheduled_time=moment.strftime("%H:%M:%S"),
            created_at=moment,
            state=ctx.state,
        )
        self._inner.on_auction(_ProxyContext(ctx, proxy))
        self._check_selection_missing_data_traces(session)

    def on_checkpoint(self, ctx: Any, at: dtime) -> None:
        moment = ctx.now
        session = moment.date()
        proxy = _OrderSubmitRecorder(
            ctx.order,
            sink=self.captured_intents,
            session=session,
            phase="checkpoint",
            scheduled_time=at.strftime("%H:%M:%S"),
            created_at=moment,
            state=ctx.state,
        )
        self._inner.on_checkpoint(_ProxyContext(ctx, proxy), at)

    def on_fill(self, ctx: Any, fill: Any) -> None:
        hook = getattr(self._inner, "on_fill", None)
        if hook is None:
            return
        moment = ctx.now
        session = moment.date()
        proxy = _OrderSubmitRecorder(
            ctx.order,
            sink=self.captured_intents,
            session=session,
            phase="fill",
            scheduled_time=moment.strftime("%H:%M:%S"),
            created_at=moment,
            state=ctx.state,
        )
        hook(_ProxyContext(ctx, proxy), fill)

    def on_bar(self, ctx: Any, bars: Any) -> None:
        hook = getattr(self._inner, "on_bar", None)
        if hook is None:
            return
        moment = ctx.now
        session = moment.date()
        proxy = _OrderSubmitRecorder(
            ctx.order,
            sink=self.captured_intents,
            session=session,
            phase="bar",
            scheduled_time=moment.strftime("%H:%M:%S"),
            created_at=moment,
            state=ctx.state,
        )
        hook(_ProxyContext(ctx, proxy), bars)

    def on_session_end(self, ctx: Any) -> None:
        hook = getattr(self._inner, "on_session_end", None)
        if hook is not None:
            hook(ctx)
        session = ctx.now.date()
        pos_map: dict[str, int] = {}
        for sym in ctx.portfolio.symbols:
            qty = int(ctx.portfolio.position(sym).total_qty)
            if qty > 0:
                pos_map[str(sym)] = qty
        self.eod_positions_by_session[session] = pos_map

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


_BROKER_REJECT_PREFIXES = ("broker:", "qmt:", "gateway:", "exchange:")


def _canonical_slot(phase: str, clock_str: str, *, backtest_auction_clock: str = "09:30:00") -> str:
    """精确事件槽规范化：仅受控映射实盘 09:25:10 与回测实际竞价调度槽。"""
    if phase == "auction" and clock_str in {"09:25:10", backtest_auction_clock}:
        return "auction"
    return f"{phase}:{clock_str}"


def _audit_live_orders_for_alignment(
    snapshot: LiveSnapshot,
    *,
    start: date,
    end: date,
    as_of: datetime,
    last_session: date,
    backtest_auction_clock: str = "09:30:00",
    now_sh: datetime | None = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """H1/H2/H3/H4/H7：截点内全量盘点、终态与字段守恒证明及严格分流。"""
    as_of_sh = as_of.astimezone(SHANGHAI)
    cur_now = now_sh.astimezone(SHANGHAI) if now_sh is not None else datetime.now(SHANGHAI)
    if as_of_sh > cur_now:
        return None, "future_as_of_rejected", f"as_of ({as_of_sh.isoformat()}) 晚于当前上海时间"

    min_as_of = datetime.combine(last_session, dtime(15, 30), tzinfo=SHANGHAI)
    if as_of_sh < min_as_of:
        return (
            None,
            "intraday_or_unsettled_orders_at_as_of",
            f"as_of ({as_of_sh.isoformat()}) 早于窗口末交易日收盘后门槛 ({min_as_of.isoformat()})",
        )

    malformed_timestamps: list[str] = []
    tr_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tr in snapshot.transitions:
        dt = parse_shanghai_dt(tr.get("at"))
        if dt is None:
            malformed_timestamps.append(f"transition:{tr.get('id')}:{tr.get('order_id')}")
            continue
        if dt <= as_of_sh:
            tr_by_order[str(tr["order_id"])].append({**tr, "_dt": dt})

    fills_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    orphan_fills_in_window: list[int] = []
    known_order_ids = {str(o["order_id"]) for o in snapshot.orders}
    for f in snapshot.fills:
        dt = parse_shanghai_dt(f.get("filled_at"))
        if dt is None:
            malformed_timestamps.append(f"fill:{f.get('id')}:{f.get('order_id')}")
            continue
        if dt > as_of_sh:
            continue
        oid = str(f["order_id"])
        fills_by_order[oid].append({**f, "_dt": dt})
        if oid not in known_order_ids and start <= dt.date() <= end:
            orphan_fills_in_window.append(int(f["id"]))

    rejects_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    orphan_rejects_in_window: list[int] = []
    for r in snapshot.rejects:
        dt = parse_shanghai_dt(r.get("at"))
        if dt is None:
            malformed_timestamps.append(f"reject:{r.get('id')}:{r.get('order_id')}")
            continue
        if dt > as_of_sh:
            continue
        oid = str(r["order_id"])
        rejects_by_order[oid].append({**r, "_dt": dt})
        if oid not in known_order_ids and start <= dt.date() <= end:
            orphan_rejects_in_window.append(int(r["id"]))

    if malformed_timestamps:
        return (
            None,
            "unsettled_or_conflicting_orders_at_as_of",
            f"存在畸形时间戳记录，拒绝放行对齐：{', '.join(malformed_timestamps[:10])}",
        )

    if orphan_fills_in_window or orphan_rejects_in_window:
        return (
            None,
            "unsettled_or_conflicting_orders_at_as_of",
            (
                f"窗口内存在孤儿回报（orphan_fills={len(orphan_fills_in_window)}, "
                f"orphan_rejects={len(orphan_rejects_in_window)}），无法证明完整对齐"
            ),
        )

    published_orders: list[dict[str, Any]] = []
    locally_blocked_orders: list[dict[str, Any]] = []
    unknown_dispatch_orders: list[dict[str, Any]] = []
    unsettled_or_conflicting: list[str] = []

    for o in snapshot.orders:
        oid = str(o["order_id"])
        ev = parse_event_key(o.get("event_key"))
        ev_day = ev.get("day")
        trs = sorted(tr_by_order.get(oid, []), key=lambda x: (x["_dt"], int(x.get("id", 0))))
        created_trs = [t for t in trs if str(t.get("state") or "").lower() == "created"]
        created_dt = created_trs[0]["_dt"] if created_trs else None
        o_fills = fills_by_order.get(oid, [])
        o_rejects = rejects_by_order.get(oid, [])

        # 判断是否落入目标窗口（含缺 event_key 日期与缺 created 但有窗口内 created_at/成交/拒单者）
        header_created_dt = parse_shanghai_dt(o.get("created_at"))
        candidate_days = [
            d for d in (
                ev_day,
                created_dt.date() if created_dt is not None else None,
                header_created_dt.date() if header_created_dt is not None else None,
                *(f["_dt"].date() for f in o_fills),
                *(r["_dt"].date() for r in o_rejects),
            )
            if d is not None
        ]
        if not any(start <= d <= end for d in candidate_days):
            continue

        order_day = ev_day or (created_dt.date() if created_dt is not None else None)
        if created_dt is None or order_day is None:
            unsettled_or_conflicting.append(f"{oid}:missing_created_transition")
            continue

        qty = o.get("qty")
        side = str(o.get("side") or "").lower()
        order_sym = str(o.get("symbol") or "")
        if not _is_pos_int(qty) or side not in _VALID_SIDES or not order_sym:
            unsettled_or_conflicting.append(f"{oid}:invalid_order_header")
            continue

        # 逐笔成交字段一致性与合法性校验（H1）
        bad_fill = False
        filled_qty = 0
        filled_notional = 0.0
        for f in o_fills:
            f_sym = str(f.get("symbol") or "")
            f_side = str(f.get("side") or "").lower()
            f_qty = f.get("qty")
            f_px = f.get("price")
            if f_sym != order_sym or f_side != side or not _is_pos_int(f_qty) or not _is_finite_pos(f_px):
                unsettled_or_conflicting.append(f"{oid}:conflicting_or_invalid_fill:{f.get('id')}")
                bad_fill = True
                break
            filled_qty += int(f_qty)
            filled_notional += int(f_qty) * float(f_px)
        if bad_fill:
            continue

        if filled_qty > int(qty):
            unsettled_or_conflicting.append(f"{oid}:overfilled({filled_qty}>{qty})")
            continue

        # 拒单字段一致性与余量守恒校验（H1）
        bad_reject = False
        rejected_qty_total = 0
        for r in o_rejects:
            r_sym = str(r.get("symbol") or "")
            r_side = str(r.get("side") or "").lower()
            r_qty = r.get("qty")
            if r_sym != order_sym or r_side != side or not _is_pos_int(r_qty):
                unsettled_or_conflicting.append(f"{oid}:conflicting_or_invalid_reject:{r.get('id')}")
                bad_reject = True
                break
            rejected_qty_total += int(r_qty)
        if bad_reject:
            continue

        states = {str(t.get("state") or "").lower() for t in trs}
        has_cancel_or_expire = bool(states & {"cancelled", "canceled", "expired"})
        has_reject_state = bool(states & {"rejected", "broker_rejected"}) or bool(o_rejects)
        if filled_qty < int(qty):
            if has_cancel_or_expire:
                pass
            elif has_reject_state:
                # 若存在拒单记录，校验剩余未成交量守恒（允许单笔拒单记录全量或精确余量）
                rem_unfilled = int(qty) - filled_qty
                if o_rejects and rejected_qty_total not in (rem_unfilled, int(qty)):
                    unsettled_or_conflicting.append(
                        f"{oid}:reject_qty_mismatch(filled={filled_qty},rejected={rejected_qty_total},qty={qty})"
                    )
                    continue
                if filled_qty > 0 and not has_cancel_or_expire and rejected_qty_total != rem_unfilled:
                    unsettled_or_conflicting.append(
                        f"{oid}:partial_fill_unconserved_reject(filled={filled_qty},rejected={rejected_qty_total},qty={qty})"
                    )
                    continue
            else:
                unsettled_or_conflicting.append(
                    f"{oid}:unsettled_at_as_of(filled={filled_qty},qty={qty})"
                )
                continue

        # 先分流（H2/H7 严格优先级 + 统一 .lower()，未知来源拒单归 unknown_dispatch_state）
        local_rejects = [
            r for r in o_rejects
            if any(str(r.get("reason") or "").strip().lower().startswith(p) for p in _LOCAL_BLOCK_PREFIXES)
        ]
        explicit_broker_rejects = [
            r for r in o_rejects
            if any(str(r.get("reason") or "").strip().lower().startswith(p) for p in _BROKER_REJECT_PREFIXES)
        ]
        unknown_source_rejects = [
            r for r in o_rejects
            if r not in local_rejects and r not in explicit_broker_rejects
        ]
        has_local_tr = any(
            any(str(t.get("detail") or "").strip().lower().startswith(p) for p in _LOCAL_BLOCK_PREFIXES)
            for t in trs
        )
        has_broker_positive = bool(o_fills) or bool(
            states & (_PUBLISHED_TRANSITION_STATES - {"rejected"})
        ) or bool(explicit_broker_rejects)

        if has_broker_positive and (local_rejects or has_local_tr):
            unsettled_or_conflicting.append(f"{oid}:conflicting_local_and_broker_evidence")
            continue

        if has_broker_positive:
            dispatch_class = "published_to_transport"
        elif (local_rejects or has_local_tr) and filled_qty == 0 and not unknown_source_rejects:
            dispatch_class = "created_locally_blocked"
        else:
            dispatch_class = "unknown_dispatch_state"

        avg_fill_price = (filled_notional / filled_qty) if filled_qty > 0 else None
        total_fee = sum(
            float(f["fee"]) for f in o_fills if _is_finite_nonneg(f.get("fee"))
        )
        phase = str(ev.get("kind") or "unrecognized")
        clock_str = str(ev.get("clock") or "")
        item = {
            "order_id": oid,
            "session": order_day.isoformat(),
            "event_key": str(o.get("event_key") or ""),
            "phase": phase,
            "clock": clock_str,
            "canonical_slot": _canonical_slot(
                phase, clock_str, backtest_auction_clock=backtest_auction_clock
            ),
            "symbol": order_sym,
            "side": side,
            "qty": int(qty),
            "filled_qty": filled_qty,
            "avg_fill_price": round(avg_fill_price, 6) if avg_fill_price is not None else None,
            "total_fee": round(total_fee, 4),
            "dispatch_class": dispatch_class,
            "reject_reasons": [str(r.get("reason") or "") for r in o_rejects],
        }
        if dispatch_class == "published_to_transport":
            published_orders.append(item)
        elif dispatch_class == "created_locally_blocked":
            locally_blocked_orders.append(item)
        else:
            unknown_dispatch_orders.append(item)

    if unsettled_or_conflicting:
        return (
            None,
            "unsettled_or_conflicting_orders_at_as_of",
            f"窗口内存在未终结或冲突委托：{', '.join(unsettled_or_conflicting[:10])}",
        )

    return (
        {
            "published": published_orders,
            "locally_blocked": locally_blocked_orders,
            "unknown_dispatch": unknown_dispatch_orders,
        },
        None,
        None,
    )


def _bind_backtest_orders_to_intents(
    orders: Sequence[Any],
    intents: Sequence[_CapturedIntent],
    *,
    backtest_auction_clock: str = "09:30:00",
) -> tuple[dict[str, dict[str, Any]], int]:
    """H5：按 (created_at, symbol, side, qty, limit_price) 非顺序绑定；同键多标签污染全桶并验数量守恒。"""
    def _norm_price(p: float | None) -> float | None:
        return round(float(p), 6) if p is not None else None

    intent_buckets: dict[tuple[Any, ...], deque[_CapturedIntent]] = defaultdict(deque)
    for it in intents:
        key = (it.created_at, it.symbol, it.side, int(it.qty), _norm_price(it.limit_price))
        intent_buckets[key].append(it)

    # 预计算每键标签集合，确保同键多标签歧义污染全桶所有订单（H5）
    ambiguous_keys = {
        k for k, q in intent_buckets.items() if len({x.branch_tag for x in q}) > 1
    }

    bound: dict[str, dict[str, Any]] = {}
    ambiguous_tag_count = 0
    for o in orders:
        side_str = o.side.value if hasattr(o.side, "value") else str(o.side).lower()
        key = (
            o.created_at,
            str(o.symbol),
            side_str,
            int(o.qty),
            _norm_price(o.limit_price),
        )
        bucket = intent_buckets.get(key)
        if not bucket:
            bound[o.order_id] = {
                "session": o.created_at.date().isoformat(),
                "phase": "unknown",
                "clock": o.created_at.strftime("%H:%M:%S"),
                "canonical_slot": f"unknown:{o.created_at.strftime('%H:%M:%S')}",
                "branch_tag": "unknown_branch",
            }
            ambiguous_tag_count += 1
            continue
        picked = bucket.popleft()
        if key in ambiguous_keys:
            tag = "unknown_branch"
            ambiguous_tag_count += 1
        else:
            tag = picked.branch_tag
        bound[o.order_id] = {
            "session": picked.session.isoformat(),
            "phase": picked.phase,
            "clock": picked.scheduled_time,
            "canonical_slot": _canonical_slot(
                picked.phase, picked.scheduled_time, backtest_auction_clock=backtest_auction_clock
            ),
            "branch_tag": tag,
        }

    # 数量守恒校验：未消耗意图余额计入歧义计数
    unconsumed = sum(len(q) for q in intent_buckets.values())
    ambiguous_tag_count += unconsumed
    return bound, ambiguous_tag_count


def _build_backtest_audit_fifo(
    fills: Sequence[Any],
    order_meta: Mapping[str, Mapping[str, Any]],
    corporate_actions_source: Mapping[date, Sequence[Any]] | Sequence[Any],
    eod_positions_by_session: Mapping[date, Mapping[str, int]],
) -> dict[str, Any]:
    """B1/H6/M3：兼容 dict[date, list[CorporateAction]] 与列表；除权后整标的隔离至已知收盘持仓清零。"""
    ca_dates_by_sym: dict[str, set[date]] = defaultdict(set)
    if isinstance(corporate_actions_source, Mapping):
        for ex_d, cas in corporate_actions_source.items():
            for ca in cas:
                ca_dates_by_sym[str(ca.symbol)].add(getattr(ca, "ex_date", ex_d))
    else:
        for ca in corporate_actions_source:
            ca_dates_by_sym[str(ca.symbol)].add(ca.ex_date)

    fills_by_day: dict[date, list[Any]] = defaultdict(list)
    for f in fills:
        fills_by_day[f.filled_at.date()].append(f)

    all_ca_days = {d for ds in ca_dates_by_sym.values() for d in ds}
    all_days = sorted(
        set(eod_positions_by_session.keys()) | set(fills_by_day.keys()) | all_ca_days
    )
    lots: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    isolated_ca_symbols: set[str] = set()
    ca_affected_symbols_seen: set[str] = set()
    round_trips: list[dict[str, Any]] = []

    for day in all_days:
        for sym in list(lots.keys()):
            if lots[sym] and day in ca_dates_by_sym.get(sym, ()):
                isolated_ca_symbols.add(sym)
                ca_affected_symbols_seen.add(sym)
                lots[sym].clear()

        for f in sorted(fills_by_day.get(day, []), key=lambda x: (x.filled_at, x.order_id)):
            sym = str(f.symbol)
            side = f.side.value if hasattr(f.side, "value") else str(f.side).lower()
            meta = order_meta.get(f.order_id, {})
            tag = str(meta.get("branch_tag") or "unknown_branch")
            if sym in isolated_ca_symbols:
                continue
            if side == "buy":
                lots[sym].append({
                    "order_id": f.order_id,
                    "qty": int(f.qty),
                    "price": float(f.price),
                    "fee": float(f.fee),
                    "orig_qty": int(f.qty),
                    "branch_tag": tag,
                    "entry_session": day.isoformat(),
                })
            elif side == "sell":
                rem = int(f.qty)
                while rem > 0 and lots[sym]:
                    lot = lots[sym][0]
                    take = min(rem, int(lot["qty"]))
                    buy_fee_part = float(lot["fee"]) * (take / int(lot["orig_qty"]))
                    sell_fee_part = float(f.fee) * (take / int(f.qty))
                    gross_pnl = (float(f.price) - float(lot["price"])) * take
                    net_pnl = gross_pnl - buy_fee_part - sell_fee_part
                    round_trips.append({
                        "symbol": sym,
                        "entry_session": lot["entry_session"],
                        "exit_session": day.isoformat(),
                        "branch_tag": lot["branch_tag"],
                        "qty": take,
                        "gross_pnl": round(gross_pnl, 4),
                        "net_pnl": round(net_pnl, 4),
                    })
                    lot["qty"] = int(lot["qty"]) - take
                    rem -= take
                    if lot["qty"] == 0:
                        lots[sym].popleft()
                if rem > 0:
                    isolated_ca_symbols.add(sym)
                    ca_affected_symbols_seen.add(sym)

        # M3：仅当存在当日收盘持仓快照且真实持仓明确为 0 时才解除除权隔离
        if day in eod_positions_by_session:
            eod_pos = eod_positions_by_session[day]
            for sym in list(isolated_ca_symbols):
                if int(eod_pos.get(sym, 0)) == 0:
                    isolated_ca_symbols.remove(sym)
                    lots[sym].clear()

    return {
        "round_trips": round_trips,
        "corporate_action_affected_symbols": sorted(ca_affected_symbols_seen),
    }


def _branch_group(tag: str) -> str:
    if tag.startswith("HIGH_"):
        return "HIGH"
    if tag.startswith("LOW_"):
        return "LOW"
    return "unknown_branch"


def _run_reference_backtest_alignment(
    snapshot: LiveSnapshot,
    *,
    warehouse: Path,
    start: date,
    end: date,
    as_of: datetime,
    strategy_key: str,
    entry_fill: str,
    initial_cash: float,
    params_file: Path | None,
    params_json: str | None,
    max_position_value: float | None,
    verify_warehouse_content_sha256: bool = False,
    now_sh: datetime | None = None,
) -> dict[str, Any]:
    """执行 PR 2a 内置受审 Structural V1.2 离线只读参考回测与事件级信号对齐。"""
    if entry_fill not in ALLOWED_REFERENCE_ENTRY_FILLS:
        raise ValueError(
            f"PR 2a 仅支持 --reference-entry-fill={sorted(ALLOWED_REFERENCE_ENTRY_FILLS)}，收到：{entry_fill}"
        )
    if not _is_finite_pos(initial_cash):
        raise ValueError(f"--reference-initial-cash 必须为有限正数：{initial_cash}")
    if (end - start).days > MAX_REFERENCE_WINDOW_DAYS:
        raise ValueError(
            f"参考回测窗口超过最大限制 {MAX_REFERENCE_WINDOW_DAYS} 自然日（当前 {(end - start).days} 天）"
        )

    typed_params = _load_reference_params(
        strategy_key=strategy_key,
        params_file=params_file,
        params_json=params_json,
        max_position_value=max_position_value,
    )
    code_sha = _structural_code_fingerprint()
    params_sha = _canonical_json_sha256(typed_params)

    digest_mode_str = "content_sha256" if verify_warehouse_content_sha256 else "metadata_stat"

    def _unavail(reason: str, detail: str, **extra: Any) -> dict[str, Any]:
        return {
            "alignment_available": False,
            "unavailable_reason": reason,
            "detail": detail,
            "reference_strategy": strategy_key,
            "reference_entry_fill": entry_fill,
            "reference_initial_cash": float(initial_cash),
            "reference_params": typed_params,
            "warehouse_digest_mode": digest_mode_str,
            "strategy_code_sha256": code_sha,
            "params_sha256": params_sha,
            "as_of_truncation_basis": "business_event_time",
            **extra,
        }

    # 前置全量 Warehouse 目录树指纹（H8）
    try:
        wh_before = _snapshot_warehouse_tree_digest(
            warehouse, verify_content_sha256=verify_warehouse_content_sha256
        )
    except Exception as exc:
        return _unavail("warehouse_scan_failed", f"Warehouse 前置扫描失败：{exc}")

    prev_dont_write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        from qsys.backtest.engine import BacktestEngine
        from qsys.backtest.runner import corporate_actions as load_corporate_actions
        from qsys.backtest.runner import cost_model, price_limit_loader
        from qsys.core.types import Symbol
        from qsys.data.cutover import CutoverConfig, CutoverMarketData
        from qsys.data.feed import HistoricalFeed
        from qsys.data.market_feed import MarketFeed
        from qsys.data.query import WarehouseQuery
        from qsys.data.query_budget import query_budget
        from qsys.data.storage import Warehouse
        from qsys.markets.ashare import ashare_pipeline
        from qsys.strategy.deps import MissingIntradayDataError, build_universe, intraday_quotes
        from qsys.strategy.loader import StrategyDeps
        from qsys.strategy.structural.selection import StructuralSelection
        from qsys.strategy.structural.strategy import StructuralStrategy

        with TemporaryDirectory(prefix="qsys-attr-ref-") as tmp_dir:
            with query_budget(
                memory_limit_mb=512,
                temp_root=Path(tmp_dir),
                max_temp_directory_mb=512,
                threads=1,
            ):
                wh = Warehouse(Path(warehouse))
                query = WarehouseQuery(wh)
                market_data = CutoverMarketData(query, CutoverConfig.from_env())

                calendar, window_sessions, prev_session, cal_err = _load_authoritative_calendar(
                    query, start, end
                )
                if cal_err is not None or calendar is None or prev_session is None:
                    return _unavail(cal_err or "calendar_error", f"权威交易日历校验失败：{cal_err}")

                bt_auction_clock = str(typed_params.get("auction_at", "09:30"))
                if len(bt_auction_clock) == 5:
                    bt_auction_clock = f"{bt_auction_clock}:00"
                # 截点内实盘全量盘点与终态证明（H1/H2/H3/H4/H7）
                live_audited, audit_err, audit_detail = _audit_live_orders_for_alignment(
                    snapshot,
                    start=start,
                    end=end,
                    as_of=as_of,
                    last_session=window_sessions[-1],
                    backtest_auction_clock=bt_auction_clock,
                    now_sh=now_sh,
                )
                if audit_err is not None or live_audited is None:
                    return _unavail(audit_err or "live_audit_failed", audit_detail or "")

                cov_err = _verify_required_market_coverage(
                    market_data, query, calendar, prev_session, window_sessions
                )
                if cov_err is not None:
                    return _unavail("missing_required_market_data", f"必需行情覆盖不足：{cov_err}")

                feed = HistoricalFeed(query, calendar, market_data)
                market = MarketFeed(query, calendar, market_data)
                instruments = market_data.instruments()
                universe, boards = build_universe(instruments)
                deps = StrategyDeps(
                    feed=feed,
                    market=market,
                    query=query,
                    calendar=calendar,
                    params=dict(typed_params),
                )
                inner_strategy = StructuralStrategy(
                    StructuralSelection(
                        deps.feed,
                        deps.market,
                        deps.query,
                        require_auction_volume=bool(typed_params.get("require_auction_volume", True)),
                        gate_enabled=bool(typed_params.get("gate_enabled", True)),
                        capture_candidate_traces=True,
                    ),
                    calendar=deps.calendar,
                )
                proxy_strategy = _ReferenceStrategyProxy(
                    inner_strategy,
                    market_data=market_data,
                    universe_symbols=[str(s) for s in universe],
                )

                def _validate_schedule(checkpoints: Any, auction_at: Any) -> None:
                    if not checkpoints:
                        return
                    bounds = query.intraday_bounds()
                    if bounds is None:
                        raise _MissingRequiredMarketDataError("策略声明了盘中检查点，但仓库无分钟行情")
                    first, last = bounds
                    first_day = first.date() if hasattr(first, "date") else first
                    last_day = last.date() if hasattr(last, "date") else last
                    if window_sessions[0] < first_day or window_sessions[-1] > last_day:
                        raise _MissingRequiredMarketDataError(
                            f"分钟行情仅覆盖 {first_day} ~ {last_day}，无法覆盖回测交易日区间"
                        )

                fees, slippage, cost_label = cost_model(False)
                ca_list = load_corporate_actions(query, start, end)
                engine = BacktestEngine(
                    proxy_strategy,
                    feed=feed,
                    calendar=calendar,
                    universe=universe,
                    initial_cash=float(initial_cash),
                    pipeline=ashare_pipeline(),
                    fees=fees,
                    slippage=slippage,
                    price_limits=price_limit_loader(query),
                    intraday=intraday_quotes(market),
                    market=market,
                    corporate_actions=ca_list,
                    boards={Symbol.parse(k): v for k, v in boards.items()},
                    params={"strategy": type(inner_strategy).__name__, **typed_params},
                    schedule_validator=_validate_schedule,
                    entry_fill=None,
                )
                try:
                    with redirect_stdout(sys.stderr):
                        result = engine.run(start, end)
                except (_MissingRequiredMarketDataError, MissingIntradayDataError) as exc:
                    return _unavail("missing_required_market_data", str(exc))
    finally:
        sys.dont_write_bytecode = prev_dont_write_bytecode

    # 后置全量 Warehouse 目录树指纹校验（H8）
    try:
        wh_after = _snapshot_warehouse_tree_digest(
            warehouse, verify_content_sha256=verify_warehouse_content_sha256
        )
    except Exception as exc:
        return _unavail("warehouse_scan_failed", f"Warehouse 后置扫描失败：{exc}")
    if wh_before != wh_after:
        return _unavail(
            "warehouse_mutated_during_backtest",
            "参考回测期间 Warehouse 目录树发生变化，拒绝发布对齐指标",
            warehouse_before=wh_before,
            warehouse_after=wh_after,
        )

    bt_auction_clock_actual = proxy_strategy.auction_clock.strftime("%H:%M:%S")
    order_meta, ambiguous_tag_count = _bind_backtest_orders_to_intents(
        result.orders,
        proxy_strategy.captured_intents,
        backtest_auction_clock=bt_auction_clock_actual,
    )
    bt_fills_by_order: dict[str, list[Any]] = defaultdict(list)
    for f in result.fills:
        bt_fills_by_order[f.order_id].append(f)

    bt_orders_items: list[dict[str, Any]] = []
    for o in result.orders:
        meta = order_meta[o.order_id]
        o_fills = bt_fills_by_order.get(o.order_id, [])
        f_qty = sum(int(f.qty) for f in o_fills)
        f_notional = sum(int(f.qty) * float(f.price) for f in o_fills)
        f_fee = sum(float(f.fee) for f in o_fills)
        side_str = o.side.value if hasattr(o.side, "value") else str(o.side).lower()
        bt_orders_items.append({
            "order_id": o.order_id,
            "session": meta["session"],
            "phase": meta["phase"],
            "clock": meta["clock"],
            "canonical_slot": meta["canonical_slot"],
            "symbol": str(o.symbol),
            "side": side_str,
            "qty": int(o.qty),
            "filled_qty": f_qty,
            "avg_fill_price": round(f_notional / f_qty, 6) if f_qty > 0 else None,
            "total_fee": round(f_fee, 4),
            "branch_tag": meta["branch_tag"],
        })

    # 构建实盘槽级直接证据索引（H4/H7：严格按 <= as_of 过滤且排除未结束 running 态）
    as_of_sh = as_of.astimezone(SHANGHAI)
    live_events_by_slot: dict[tuple[str, str], list[str]] = defaultdict(list)
    for ev in snapshot.live_events:
        sched_dt = parse_shanghai_dt(ev.get("scheduled_at"))
        comp_raw = ev.get("completed_at")
        comp_dt = parse_shanghai_dt(comp_raw) if str(comp_raw or "").strip() else None
        if sched_dt is None or sched_dt > as_of_sh:
            continue
        if comp_dt is not None and comp_dt > as_of_sh:
            continue
        ev_status = str(ev.get("status") or "").lower()
        if ev_status in {"", "running", "pending"}:
            continue
        parsed_ev = parse_event_key(ev.get("event_key"))
        if parsed_ev.get("day") is None:
            continue
        slot_k = (
            parsed_ev["day"].isoformat(),
            _canonical_slot(
                str(parsed_ev["kind"]),
                str(parsed_ev["clock"]),
                backtest_auction_clock=bt_auction_clock_actual,
            ),
        )
        live_events_by_slot[slot_k].append(ev_status)

    live_runs_by_slot: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for run in snapshot.strategy_runs:
        fin_dt = parse_shanghai_dt(run.get("finished_at"))
        if fin_dt is None or fin_dt > as_of_sh:
            continue
        parsed_ev = parse_event_key(run.get("event_key"))
        if parsed_ev.get("day") is None:
            continue
        slot_k = (
            parsed_ev["day"].isoformat(),
            _canonical_slot(
                str(parsed_ev["kind"]),
                str(parsed_ev["clock"]),
                backtest_auction_clock=bt_auction_clock_actual,
            ),
        )
        live_runs_by_slot[slot_k].append(run)

    # 窗口内降级时段仅作附注列示（不强行做标的级因果归因）
    degradation_notes: list[dict[str, Any]] = []
    for deg in snapshot.degradation_events:
        s_dt = parse_shanghai_dt(deg.get("started_at"))
        e_dt = parse_shanghai_dt(deg.get("ended_at"))
        if s_dt is None or s_dt > as_of_sh:
            continue
        if not (start <= s_dt.date() <= end):
            continue
        degradation_notes.append({
            "started_at": s_dt.isoformat(),
            "ended_at": e_dt.isoformat() if e_dt is not None else None,
            "failure_class": str(deg.get("failure_class") or ""),
            "outcome": str(deg.get("outcome") or ""),
            "held_s": deg.get("held_s"),
        })

    # 按 (session, canonical_slot, symbol, side) 聚合配对
    def _slot_key(item: Mapping[str, Any]) -> tuple[str, str, str, str]:
        return (str(item["session"]), str(item["canonical_slot"]), str(item["symbol"]), str(item["side"]))

    bt_by_key: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in bt_orders_items:
        bt_by_key[_slot_key(item)].append(item)

    live_pub_by_key: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in live_audited["published"]:
        live_pub_by_key[_slot_key(item)].append(item)

    live_blk_by_key: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in live_audited["locally_blocked"]:
        live_blk_by_key[_slot_key(item)].append(item)

    live_unk_by_key: dict[tuple[str, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for item in live_audited["unknown_dispatch"]:
        live_unk_by_key[_slot_key(item)].append(item)

    all_keys = sorted(set(bt_by_key) | set(live_pub_by_key) | set(live_unk_by_key))
    matched_both: list[dict[str, Any]] = []
    ambiguous_multi_order: list[dict[str, Any]] = []
    ambiguous_dispatch_state: list[dict[str, Any]] = []
    backtest_only: list[dict[str, Any]] = []
    live_only: list[dict[str, Any]] = []
    backtest_only_causes: Counter[str] = Counter()

    for key in all_keys:
        sess_s, slot_s, sym_s, side_s = key
        bt_list = bt_by_key.get(key, [])
        pub_list = live_pub_by_key.get(key, [])
        blk_list = live_blk_by_key.get(key, [])
        unk_list = live_unk_by_key.get(key, [])

        if unk_list:
            ambiguous_dispatch_state.append({
                "session": sess_s,
                "canonical_slot": slot_s,
                "symbol": sym_s,
                "side": side_s,
                "unknown_live_order_ids": [x["order_id"] for x in unk_list],
                "backtest_order_ids": [x["order_id"] for x in bt_list],
            })
            continue

        if bt_list and pub_list:
            if len(bt_list) == 1 and len(pub_list) == 1:
                bo = bt_list[0]
                lo = pub_list[0]
                price_diff_bps: float | None = None
                if _is_finite_pos(bo["avg_fill_price"]) and _is_finite_pos(lo["avg_fill_price"]):
                    b_px = float(bo["avg_fill_price"])
                    l_px = float(lo["avg_fill_price"])
                    signed = (l_px - b_px) if side_s == "buy" else (b_px - l_px)
                    price_diff_bps = round((signed / b_px) * 10000.0, 4)
                matched_both.append({
                    "session": sess_s,
                    "canonical_slot": slot_s,
                    "symbol": sym_s,
                    "side": side_s,
                    "branch_tag": bo["branch_tag"],
                    "branch_group": _branch_group(bo["branch_tag"]),
                    "live_order_id": lo["order_id"],
                    "live_clock": lo["clock"],
                    "live_qty": lo["qty"],
                    "live_filled_qty": lo["filled_qty"],
                    "live_avg_price": lo["avg_fill_price"],
                    "live_fee": lo["total_fee"],
                    "backtest_order_id": bo["order_id"],
                    "backtest_clock": bo["clock"],
                    "backtest_qty": bo["qty"],
                    "backtest_filled_qty": bo["filled_qty"],
                    "backtest_avg_price": bo["avg_fill_price"],
                    "backtest_fee": bo["total_fee"],
                    "live_vs_backtest_slippage_bps": price_diff_bps,
                })
            else:
                ambiguous_multi_order.append({
                    "session": sess_s,
                    "canonical_slot": slot_s,
                    "symbol": sym_s,
                    "side": side_s,
                    "live_order_ids": [x["order_id"] for x in pub_list],
                    "backtest_order_ids": [x["order_id"] for x in bt_list],
                })
        elif bt_list and not pub_list:
            # 保守因果归因（H7）
            ev_statuses = live_events_by_slot.get((sess_s, slot_s), [])
            slot_runs = live_runs_by_slot.get((sess_s, slot_s), [])
            has_halted_terminal = any(
                s in {"failed", "skipped", "halted", "aborted", "cancelled", "canceled"}
                for s in ev_statuses
            ) or any(bool(r.get("error")) for r in slot_runs)
            if blk_list:
                cause = "rejected_or_blocked"
            elif has_halted_terminal:
                cause = "halted_or_missing_run"
            else:
                cause = "unexplained_miss"
            backtest_only_causes[cause] += len(bt_list)
            for bo in bt_list:
                backtest_only.append({
                    "session": sess_s,
                    "canonical_slot": slot_s,
                    "symbol": sym_s,
                    "side": side_s,
                    "branch_tag": bo["branch_tag"],
                    "branch_group": _branch_group(bo["branch_tag"]),
                    "backtest_order_id": bo["order_id"],
                    "backtest_qty": bo["qty"],
                    "backtest_filled_qty": bo["filled_qty"],
                    "cause": cause,
                    "blocked_live_order_ids": [x["order_id"] for x in blk_list],
                })
        elif pub_list and not bt_list:
            for lo in pub_list:
                live_only.append({
                    "session": sess_s,
                    "canonical_slot": slot_s,
                    "symbol": sym_s,
                    "side": side_s,
                    "live_order_id": lo["order_id"],
                    "live_qty": lo["qty"],
                    "live_filled_qty": lo["filled_qty"],
                    "live_avg_price": lo["avg_fill_price"],
                })

    # 汇总滑点与分支统计
    matched_bps = [
        float(m["live_vs_backtest_slippage_bps"])
        for m in matched_both
        if m["live_vs_backtest_slippage_bps"] is not None
    ]
    by_branch_exact: dict[str, dict[str, Any]] = {}
    by_branch_group: dict[str, dict[str, Any]] = {}

    def _agg_branch(items: Sequence[dict[str, Any]], key_field: str) -> dict[str, dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            buckets[str(it[key_field])].append(it)
        out: dict[str, dict[str, Any]] = {}
        for k in sorted(buckets):
            rows = buckets[k]
            bps_vals = [
                float(r["live_vs_backtest_slippage_bps"])
                for r in rows
                if r["live_vs_backtest_slippage_bps"] is not None
            ]
            out[k] = {
                "matched_orders": len(rows),
                "median_slippage_bps": round(m, 4) if (m := _median(bps_vals)) is not None else None,
                "live_filled_qty": sum(int(r["live_filled_qty"]) for r in rows),
                "backtest_filled_qty": sum(int(r["backtest_filled_qty"]) for r in rows),
            }
        return out

    by_branch_exact = _agg_branch(matched_both, "branch_tag")
    by_branch_group = _agg_branch(matched_both, "branch_group")

    bt_fifo = _build_backtest_audit_fifo(
        result.fills,
        order_meta,
        ca_list,
        proxy_strategy.eod_positions_by_session,
    )

    return {
        "alignment_available": True,
        "reference_strategy": strategy_key,
        "reference_entry_fill": entry_fill,
        "reference_initial_cash": float(initial_cash),
        "reference_params": typed_params,
        "strategy_code_sha256": code_sha,
        "params_sha256": params_sha,
        "cost_model": cost_label,
        "warehouse_digest_mode": wh_before["digest_mode"],
        "warehouse_tree_sha256": wh_before["tree_sha256"],
        "warehouse_file_count": wh_before["file_count"],
        "as_of_truncation_basis": "business_event_time",
        "window_trading_sessions": len(window_sessions),
        "first_trading_session": window_sessions[0].isoformat(),
        "last_trading_session": window_sessions[-1].isoformat(),
        "prev_trading_session": prev_session.isoformat(),
        "assumptions": {
            "empty_opening_position": True,
            "selection_clock_backtest": proxy_strategy.auction_clock.strftime("%H:%M:%S"),
            "auction_slot_mapping": f"live 09:25:10 <-> backtest {proxy_strategy.auction_clock.strftime('%H:%M:%S')}",
            "sim_broker_volume_cap_basis": "full_day_volume",
            "selection_price_basis": "pit_forward_adjusted",
            "execution_and_valuation_price_basis": "raw_unadjusted",
        },
        "summary": {
            "backtest_orders_count": len(bt_orders_items),
            "live_published_orders_count": len(live_audited["published"]),
            "live_locally_blocked_orders_count": len(live_audited["locally_blocked"]),
            "live_unknown_dispatch_orders_count": len(live_audited["unknown_dispatch"]),
            "matched_both_count": len(matched_both),
            "backtest_only_count": len(backtest_only),
            "live_only_count": len(live_only),
            "ambiguous_multi_order_count": len(ambiguous_multi_order),
            "ambiguous_dispatch_state_count": len(ambiguous_dispatch_state),
            "ambiguous_branch_tag_orders": ambiguous_tag_count,
            "matched_median_slippage_bps": round(m, 4) if (m := _median(matched_bps)) is not None else None,
            "matched_p95_slippage_bps": round(p, 4) if (p := _percentile(matched_bps, 95.0)) is not None else None,
            "backtest_only_causes": dict(sorted(backtest_only_causes.items())),
        },
        "by_branch_exact": by_branch_exact,
        "by_branch_group": by_branch_group,
        "backtest_audit_fifo": {
            "round_trips_count": len(bt_fifo["round_trips"]),
            "corporate_action_affected_symbols": bt_fifo["corporate_action_affected_symbols"],
            "round_trips": bt_fifo["round_trips"],
        },
        "matched_both": matched_both,
        "backtest_only": backtest_only,
        "live_only": live_only,
        "ambiguous_multi_order": ambiguous_multi_order,
        "ambiguous_dispatch_state": ambiguous_dispatch_state,
        "window_degradation_notes": degradation_notes,
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    """将归因报告渲染为简洁可读的中文 Markdown 摘要。"""
    if not report.get("available"):
        return (
            f"# 实盘执行归因报告（不可用）\n\n"
            f"- 错误类型：`{report.get('error_kind')}`\n"
            f"- 详情：{report.get('detail')}\n"
        )
    win = report["window"]
    osym = report["orders_summary"]
    dec = report["slippage"]["decision_benchmark"]
    prx = report["slippage"]["execution_proxy_benchmark"]
    lim = report["slippage"]["limit_improvement"]
    fee = report["fee_attribution"]
    fifo = report["descriptive_fifo"]
    gate = report["calibration_gate"]

    def _fmt(v: Any, suffix: str = "") -> str:
        return "null" if v is None else f"{v}{suffix}"

    lines = [
        "# Structural V1.2 实盘执行质量归因（阶段一：纯描述性只读审计）",
        "",
        f"- 窗口：`{win['start']} ~ {win['end']}`（`as_of={win['as_of']}`）",
        f"- 校准门禁：`calibration_ready={gate['calibration_ready']}`（`{gate['recommendation']}`）",
        f"- 事件集摘要：`{report['metadata']['event_set_sha256'][:16]}...`",
        "",
        "## 1. 委托与成交完成度",
        f"- 有效持久化委托：`{osym['valid_persisted_orders']}` 笔（冲突排除 `{osym['conflicting_orders']}` 笔），有效委托量 `{osym['valid_persisted_order_qty']}` 股，已成交 `{osym['valid_filled_qty']}` 股",
        f"- 股数完成率：`{_fmt(osym['overall_qty_fill_rate'])}`｜任意成交笔数率：`{_fmt(osym['any_fill_order_rate'])}`｜全成交笔数率：`{_fmt(osym['full_fill_order_rate'])}`",
        f"- 分类计数：`{osym['by_classification']}`｜孤儿成交：`{osym['orphan_fills_count']}`｜孤儿拒单：`{osym['orphan_rejects_count']}`",
        "",
        "## 2. 方向感知滑点与限价改善",
        "- 符号说明：滑点正值 = 不利执行成本、负值 = 价格改善；限价改善正值 = 成交优于限价。",
        f"- 决策基准滑点：`{_fmt(dec['total_slippage_bps'], ' bps')}`（中位 `{_fmt(dec['median_bps'], ' bps')}`，P95 `{_fmt(dec['p95_bps'], ' bps')}`；覆盖 `{dec['covered_fills']}/{dec['eligible_fills']}`，金额覆盖率 `{_fmt(dec['coverage_notional_ratio'])}`）",
        f"- 成交代理滑点：`{_fmt(prx['total_slippage_bps'], ' bps')}`（中位 `{_fmt(prx['median_bps'], ' bps')}`，P95 `{_fmt(prx['p95_bps'], ' bps')}`；覆盖 `{prx['covered_fills']}/{prx['eligible_fills']}`）",
        f"- 相对限价改善：`{_fmt(lim['total_improvement_bps'], ' bps')}`（覆盖 `{lim['covered_fills']}` 笔，非法限价 `{lim['invalid_limit_price_fills']}` 笔）",
        "",
        "## 3. 代理记账费与最低佣金摩擦拆解（整单归属）",
        f"- 评估委托：`{fee['orders_evaluated']}` 笔（跨窗排除 `{len(fee['cross_window_orders_excluded'])}` 笔，不完整排除 `{len(fee['incomplete_orders_excluded'])}` 笔，孤儿排除 `{fee['orphan_fills_excluded']}` 笔），总成交额 `{fee['total_order_gross']}` 元",
        f"- 代理记账费：`{fee['total_broker_proxy_fee']}` 元（`{_fmt(fee['actual_proxy_fee_bps'], ' bps')}`）",
        f"- 理论无最低佣金费：`{fee['total_model_fee_no_min']}` 元（`{_fmt(fee['model_no_min_fee_bps'], ' bps')}`）",
        f"- 最低 {report['metadata']['fee_model']['min_commission']} 元佣金超额拖累：`{fee['total_min_commission_drag']}` 元（`{_fmt(fee['min_commission_drag_bps'], ' bps')}`）",
        f"- 代理费与模型残差：`{fee['total_proxy_vs_model_residual']}` 元",
        "",
        "## 4. 描述性 FIFO 配对（`carry_in=False`）",
        f"- 闭环配对：`{fifo['round_trips_count']}` 段｜未平仓：`{fifo['open_lots_count']}` 批｜未匹配卖出：`{fifo['unmatched_sells_count']}` 笔",
        f"- 买卖双侧整数分守恒：买侧 `{fifo['fee_conservation_cents']['buy_conserved']}`，卖侧 `{fifo['fee_conservation_cents']['sell_conserved']}`",
    ]
    align = report.get("backtest_alignment")
    if isinstance(align, Mapping):
        lines.extend(["", "## 5. 同区间严格回测参考对齐（PR 2a · v2）"])
        if not align.get("alignment_available"):
            lines.append(
                f"- 状态：不可用（`{align.get('unavailable_reason')}`）：{align.get('detail')}"
            )
        else:
            sm = align["summary"]
            assump = align["assumptions"]
            lines.extend([
                f"- 参考策略：`{align['reference_strategy']}`（`entry_fill={align['reference_entry_fill']}`，空仓起跑资金 `{align['reference_initial_cash']}` 元，映射 `{assump['auction_slot_mapping']}`）",
                f"- 仓库只读快照指纹：`{align['warehouse_tree_sha256'][:16]}...`（`mode={align.get('warehouse_digest_mode')}`，`{align['warehouse_file_count']}` 文件，前后校验一致）",
                f"- 信号对齐：双侧配对 `{sm['matched_both_count']}`｜仅回测 `{sm['backtest_only_count']}`（原因 `{sm['backtest_only_causes']}`）｜仅实盘 `{sm['live_only_count']}`｜多笔歧义 `{sm['ambiguous_multi_order_count']}`｜派发未知阻断 `{sm['ambiguous_dispatch_state_count']}`",
                f"- 配对滑点（实盘 vs 回测）：中位 `{_fmt(sm['matched_median_slippage_bps'], ' bps')}`，P95 `{_fmt(sm['matched_p95_slippage_bps'], ' bps')}`",
                f"- 分支拆解（聚合）：`{align['by_branch_group']}`",
                f"- 回测独立审计 FIFO：闭环 `{align['backtest_audit_fifo']['round_trips_count']}` 段｜除权隔离标的 `{align['backtest_audit_fifo']['corporate_action_affected_symbols']}`",
            ])
            if align.get("window_degradation_notes"):
                lines.append(
                    f"- 窗口内熔断/降级附注（仅列示，不作标的级归因）：`{len(align['window_degradation_notes'])}` 条"
                )
        lin = report.get("lineage_summary")
        if isinstance(lin, Mapping):
            lines.append(
                f"- 运行谱系核验（PR 2b）：`lineage_verified={lin.get('lineage_verified')}`"
                f"（事件覆盖 `{lin.get('covered_event_keys_count')}/{lin.get('required_event_keys_count')}`，"
                f"委托覆盖 `{lin.get('covered_orders_count')}/{lin.get('required_orders_count')}`，"
                f"原因 `{lin.get('unverified_reasons')}`）"
            )
    return "\n".join(lines) + "\n"


def _infer_date_range(snapshot: LiveSnapshot, as_of: datetime) -> tuple[date, date]:
    days: list[date] = []
    for f in snapshot.fills:
        dt = parse_shanghai_dt(f.get("filled_at"))
        if dt is not None and dt <= as_of:
            days.append(dt.date())
    for tr in snapshot.transitions:
        if str(tr.get("state") or "").lower() != "created":
            continue
        dt = parse_shanghai_dt(tr.get("at"))
        if dt is not None and dt <= as_of:
            days.append(dt.date())
    for r in snapshot.rejects:
        dt = parse_shanghai_dt(r.get("at"))
        if dt is not None and dt <= as_of:
            days.append(dt.date())
    if not days:
        d = as_of.date()
        return d, d
    return min(days), max(days)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="只读 live-state.sqlite3 路径")
    parser.add_argument("--warehouse", type=Path, default=None, help="可选只读 warehouse 路径")
    parser.add_argument("--start", type=date.fromisoformat, default=None)
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    parser.add_argument("--as-of", type=str, default=None, help="截断时刻 ISO（默认当前上海时间）")
    parser.add_argument("--require-binding", action="store_true", help="强制核验现役受管 state_binding")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--commission-rate", type=float, default=None)
    parser.add_argument("--min-commission", type=float, default=5.0)
    parser.add_argument("--stamp-duty-rate", type=float, default=0.0005)
    parser.add_argument("--transfer-fee-rate", type=float, default=0.00001)
    parser.add_argument(
        "--snapshot-to",
        type=Path,
        default=None,
        help="仅执行一致性离线快照导出并输出逐表逐行 SHA-256 回执",
    )
    parser.add_argument(
        "--backtest-mode",
        choices=("off", "reference"),
        default="off",
        help="off 保持阶段一 v1 纯描述性审计；reference 启用 PR 2a 内置受审 Structural V1.2 参考回测对齐（v2）",
    )
    parser.add_argument(
        "--reference-strategy",
        type=str,
        default="structural_v1_2",
        help="内置受审参考策略白名单标识（PR 2a 仅支持 structural_v1_2）",
    )
    parser.add_argument(
        "--reference-entry-fill",
        type=str,
        default="open",
        help="参考回测撮合模式（PR 2a 仅支持 open）",
    )
    parser.add_argument(
        "--reference-initial-cash",
        type=float,
        default=None,
        help="参考回测空仓起跑资金（--backtest-mode reference 时必填且须为有限正数）",
    )
    parser.add_argument(
        "--reference-max-position-value",
        type=float,
        default=None,
        help="可选参考单票最大仓位金额（独立运行参数，有限正数）",
    )
    parser.add_argument(
        "--reference-params-file",
        type=Path,
        default=None,
        help="可选 JSON 参数文件路径（无软链普通文件，与 --reference-params-json 互斥）",
    )
    parser.add_argument(
        "--reference-params-json",
        type=str,
        default=None,
        help="可选 JSON 参数文本（与 --reference-params-file 互斥）",
    )
    parser.add_argument(
        "--verify-warehouse-content-sha256",
        action="store_true",
        help="可选：开启全量 Warehouse 逐文件字节 SHA-256 校验（默认使用毫秒级全树元数据指纹）",
    )
    return parser


def _emit_error(
    fmt: str, error_kind: str, detail: str, *, schema_version: str = SCHEMA_VERSION
) -> int:
    out = {
        "schema_version": schema_version,
        "available": False,
        "error_kind": error_kind,
        "detail": detail,
    }
    print(
        render_markdown(out)
        if fmt == "markdown"
        else json.dumps(out, ensure_ascii=False, allow_nan=False)
    )
    return 2


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    ref_mode = args.backtest_mode == "reference"
    err_schema = SCHEMA_VERSION_V2 if ref_mode else SCHEMA_VERSION

    if args.snapshot_to is not None:
        if ref_mode:
            return _emit_error(
                args.format,
                "invalid_parameter",
                "--backtest-mode reference 与 --snapshot-to 互斥",
                schema_version=err_schema,
            )
        try:
            receipt = snapshot_sqlite_with_row_digests(
                args.state, args.snapshot_to, require_binding=args.require_binding
            )
        except Exception as exc:
            return _emit_error(args.format, "snapshot_failed", str(exc))
        print(json.dumps({"available": True, **receipt}, ensure_ascii=False, indent=2, allow_nan=False))
        return 0

    if ref_mode:
        if args.warehouse is None:
            return _emit_error(
                args.format,
                "invalid_parameter",
                "--backtest-mode reference 必须显式提供 --warehouse",
                schema_version=err_schema,
            )
        if args.start is None or args.end is None:
            return _emit_error(
                args.format,
                "invalid_parameter",
                "--backtest-mode reference 必须显式提供 --start 与 --end",
                schema_version=err_schema,
            )
        if args.reference_initial_cash is None or not _is_finite_pos(args.reference_initial_cash):
            return _emit_error(
                args.format,
                "invalid_parameter",
                "--backtest-mode reference 必须显式提供有限正数 --reference-initial-cash",
                schema_version=err_schema,
            )
        if args.reference_strategy not in ALLOWED_REFERENCE_STRATEGIES:
            return _emit_error(
                args.format,
                "invalid_parameter",
                f"不支持的 --reference-strategy：{args.reference_strategy}",
                schema_version=err_schema,
            )
        if args.reference_entry_fill not in ALLOWED_REFERENCE_ENTRY_FILLS:
            return _emit_error(
                args.format,
                "invalid_parameter",
                f"PR 2a 仅支持 --reference-entry-fill=open，收到：{args.reference_entry_fill}",
                schema_version=err_schema,
            )

    as_of = parse_shanghai_dt(args.as_of) if args.as_of else datetime.now(SHANGHAI)
    if as_of is None:
        return _emit_error(
            args.format, "invalid_as_of", f"无法解析 as_of: {args.as_of}", schema_version=err_schema
        )

    for name, val in (
        ("commission_rate", args.commission_rate),
        ("min_commission", args.min_commission),
        ("stamp_duty_rate", args.stamp_duty_rate),
        ("transfer_fee_rate", args.transfer_fee_rate),
    ):
        if val is not None and not _is_finite_nonneg(val):
            return _emit_error(
                args.format, "invalid_parameter", f"非法费率参数：{name}={val}", schema_version=err_schema
            )

    snapshot, err_kind, err_detail = load_live_snapshot(
        args.state, require_binding=args.require_binding
    )
    if snapshot is None:
        return _emit_error(
            args.format, err_kind or "db_error", err_detail or "", schema_version=err_schema
        )

    inferred_start, inferred_end = _infer_date_range(snapshot, as_of)
    start = args.start or inferred_start
    end = args.end or inferred_end
    if start > end:
        return _emit_error(
            args.format,
            "invalid_date_range",
            f"start ({start}) 不能晚于 end ({end})",
            schema_version=err_schema,
        )

    benchmarks: BenchmarkBundle | None = None
    prev_dbc = sys.dont_write_bytecode
    if ref_mode:
        sys.dont_write_bytecode = True
    try:
        if args.warehouse is not None:
            visible_orders, _ = _visible_orders_at_as_of(snapshot, as_of)
            benchmarks = load_market_benchmarks(
                args.warehouse, snapshot.fills, visible_orders, as_of=as_of
            )

        try:
            report = compute_attribution(
                snapshot,
                start=start,
                end=end,
                as_of=as_of,
                benchmarks=benchmarks,
                commission_rate=args.commission_rate,
                min_commission=args.min_commission,
                stamp_duty_rate=args.stamp_duty_rate,
                transfer_fee_rate=args.transfer_fee_rate,
            )
        except ValueError as exc:
            return _emit_error(args.format, "invalid_input", str(exc), schema_version=err_schema)

        if ref_mode:
            try:
                alignment = _run_reference_backtest_alignment(
                    snapshot,
                    warehouse=args.warehouse,
                    start=start,
                    end=end,
                    as_of=as_of,
                    strategy_key=args.reference_strategy,
                    entry_fill=args.reference_entry_fill,
                    initial_cash=float(args.reference_initial_cash),
                    params_file=args.reference_params_file,
                    params_json=args.reference_params_json,
                    max_position_value=args.reference_max_position_value,
                    verify_warehouse_content_sha256=args.verify_warehouse_content_sha256,
                )
            except (ValueError, OSError) as exc:
                return _emit_error(
                    args.format, "invalid_parameter", str(exc), schema_version=SCHEMA_VERSION_V2
                )
            report["schema_version"] = SCHEMA_VERSION_V2
            lineage_summary = _evaluate_lineage_verification(
                snapshot,
                start=start,
                end=end,
                as_of=as_of,
                reference_structural_sha256=str(alignment.get("strategy_code_sha256") or ""),
                reference_params=alignment.get("reference_params")
                if isinstance(alignment.get("reference_params"), Mapping)
                else {},
                alignment_available=bool(alignment.get("alignment_available")),
            )
            report["lineage_summary"] = lineage_summary
            report["calibration_gate"]["lineage_verified"] = bool(
                lineage_summary["lineage_verified"]
            )
            report["calibration_gate"]["recommendation"] = (
                "stage2b_lineage_verified_keep_params_frozen_until_stage2c"
                if lineage_summary["lineage_verified"]
                else "stage2a_reference_alignment_only_keep_params_frozen"
            )
            report["backtest_alignment"] = alignment
    finally:
        if ref_mode:
            sys.dont_write_bytecode = prev_dbc

    if args.format == "markdown":
        print(render_markdown(report))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
