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
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
SCHEMA_VERSION = "live_execution_attribution.v1"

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

                orders = _fetch("live_orders", "created_at, order_id")
                fills = _fetch("live_runtime_fills", "filled_at, id")
                rejects = _fetch("live_runtime_rejects", "at, id")
                transitions = _fetch("live_order_transitions", "at, id")
                strategy_runs = _fetch("live_strategy_runs", "session, started_at, event_key")
                missing_tables = [
                    t for t, _ in _CORE_SNAPSHOT_TABLES if t not in tables
                ]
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
    return parser


def _emit_error(fmt: str, error_kind: str, detail: str) -> int:
    out = {
        "schema_version": SCHEMA_VERSION,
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

    if args.snapshot_to is not None:
        try:
            receipt = snapshot_sqlite_with_row_digests(
                args.state, args.snapshot_to, require_binding=args.require_binding
            )
        except Exception as exc:
            return _emit_error(args.format, "snapshot_failed", str(exc))
        print(json.dumps({"available": True, **receipt}, ensure_ascii=False, indent=2, allow_nan=False))
        return 0

    as_of = parse_shanghai_dt(args.as_of) if args.as_of else datetime.now(SHANGHAI)
    if as_of is None:
        return _emit_error(args.format, "invalid_as_of", f"无法解析 as_of: {args.as_of}")

    for name, val in (
        ("commission_rate", args.commission_rate),
        ("min_commission", args.min_commission),
        ("stamp_duty_rate", args.stamp_duty_rate),
        ("transfer_fee_rate", args.transfer_fee_rate),
    ):
        if val is not None and not _is_finite_nonneg(val):
            return _emit_error(args.format, "invalid_parameter", f"非法费率参数：{name}={val}")

    snapshot, err_kind, err_detail = load_live_snapshot(
        args.state, require_binding=args.require_binding
    )
    if snapshot is None:
        return _emit_error(args.format, err_kind or "db_error", err_detail or "")

    inferred_start, inferred_end = _infer_date_range(snapshot, as_of)
    start = args.start or inferred_start
    end = args.end or inferred_end
    if start > end:
        return _emit_error(args.format, "invalid_date_range", f"start ({start}) 不能晚于 end ({end})")

    benchmarks: BenchmarkBundle | None = None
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
        return _emit_error(args.format, "invalid_input", str(exc))

    if args.format == "markdown":
        print(render_markdown(report))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
