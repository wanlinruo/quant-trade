"""生产只读运维快照（#697 第一步 / #709 B4b）。

由独立最小权限账号 ``qsys-ops-snapshot`` 每分钟运行一次，原子写出
``nodes.json`` 与 ``releases.json`` 供 Web 只读展示。不 SSH、不读 Redis、不读 journal、
不读私有部署记录；回滚目标与发布历史来自发布控制面写出的公开摘要 ``release-summary.json``（#697 第二步）。

- Linux 节点：/proc 的 CPU / 内存 / 磁盘繁忙度在一次运行内间隔 1 秒采两次求差（纯派生），
  历史点取上一份快照滚动保留；系统盘与数据盘分别 statvfs，不以一个替代另一个。
- Windows 节点与链路：只读健康观察库（观察器已采集的心跳与 Windows 任务状态），
  没有 CPU / 内存 / 磁盘，如实记缺失。
- 常驻进程：``systemctl show`` 只读属性。
- 发布：受管白名单 ``/etc/qsys/component-releases.json`` 列出的组件，逐个读 current 指针与
  ``release.json`` 的 source_sha；不按目录名扫描。节点访问不到 GitHub，main 记缺失。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from qsys.ops.storage import FREE_FAIL_BYTES, FREE_WARN_BYTES

FORMAT_TTL_SECONDS = 180
HISTORY_POINTS = 60
SAMPLE_GAP_SECONDS = 1.0
DISKS = (("system", "系统盘", "/"), ("data", "数据盘", "/data/qsys"))
BLOCK_DEVICES = ("vda", "vdb")
# 常驻服务：(unit, 显示名)。shadow-core 在实盘模式下刻意停用，按 unit 启用状态判“暂停”而非失败。
RESIDENT_UNITS = (
    ("qsys-live-core.service", "实盘核心 live-core"),
    ("qsys-paper.service", "模拟账户 Paper"),
    ("qsys-monitor.service", "Web 监控台"),
    ("qsys-health-observer.service", "健康观察"),
    ("qsys-shadow-core.service", "影子核心"),
    ("qsys-redis-tunnel.service", "Redis 隧道（Linux → Windows）"),
)
# 健康观察库里的 Windows 侧服务（观察器经 Redis 心跳与 Windows 任务查询采集）
WINDOWS_SERVICES = (
    ("shadow-agent", "QMT 执行网关"),
    ("market-gateway", "行情网关"),
    ("watchdog", "Windows 守护任务"),
)
LINKS = (("agent", "执行网关心跳"), ("market", "行情网关心跳"), ("executor", "QMT 执行器心跳"))
LINK_STALE = timedelta(minutes=5)
HEALTH_STATE = {"healthy": "ok", "degraded": "warning", "down": "failed"}


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat()


# ---- /proc ----
def _cpu_counters(proc: Path) -> tuple[int, int] | None:
    try:
        first = (proc / "stat").read_text().splitlines()[0].split()
    except (OSError, IndexError):
        return None
    values = [int(x) for x in first[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return idle, sum(values)


def _io_ticks(proc: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        for line in (proc / "diskstats").read_text().splitlines():
            parts = line.split()
            if len(parts) > 12 and parts[2] in BLOCK_DEVICES:
                out[parts[2]] = int(parts[12])
    except OSError:
        pass
    return out


def _memory_ratio(proc: Path) -> float | None:
    try:
        info = {k.strip(): v for k, _, v in
                (line.partition(":") for line in (proc / "meminfo").read_text().splitlines())}
        total = int(info["MemTotal"].split()[0])
        available = int(info["MemAvailable"].split()[0])
    except (OSError, KeyError, ValueError, IndexError):
        return None
    return (total - available) / total if total else None


def sample_linux(proc: Path, sleep: Callable[[float], None] = time.sleep) -> dict[str, float | None]:
    """一次运行内间隔 1 秒采两次 /proc，返回 CPU / 内存 / 磁盘繁忙比例（0–1）；读不到为 None。"""
    cpu0, io0 = _cpu_counters(proc), _io_ticks(proc)
    sleep(SAMPLE_GAP_SECONDS)
    cpu1, io1 = _cpu_counters(proc), _io_ticks(proc)
    cpu = None
    if cpu0 and cpu1 and cpu1[1] > cpu0[1]:
        cpu = 1 - (cpu1[0] - cpu0[0]) / (cpu1[1] - cpu0[1])
    busy = [(io1[d] - io0[d]) / (SAMPLE_GAP_SECONDS * 1000) for d in io1 if d in io0]
    io = min(1.0, max(busy)) if busy else None
    return {"cpu": cpu, "memory": _memory_ratio(proc), "io": io}


def _history(previous: dict | None, node_id: str, metric: str, now: datetime, value: float | None) -> list[dict]:
    old: list[dict] = []
    for node in (previous or {}).get("nodes", []):
        if node.get("id") == node_id:
            old = [p for p in node.get(metric, []) if isinstance(p, dict) and "at" in p]
    cutoff = now - timedelta(hours=1)
    kept = [p for p in old if datetime.fromisoformat(p["at"]) >= cutoff]
    return (kept + [{"at": _iso(now), "value": value}])[-HISTORY_POINTS:]


def disk_rows(statvfs: Callable[[str], os.statvfs_result] = os.statvfs) -> tuple[list[dict], dict[str, str]]:
    rows, missing = [], {}
    for disk_id, label, mount in DISKS:
        try:
            st = statvfs(mount)
            free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
            used = (st.f_blocks - st.f_bfree) * st.f_frsize  # 与 df 同口径，不用 total - free
            state = "failed" if free < FREE_FAIL_BYTES else "warning" if free < FREE_WARN_BYTES else "ok"
        except OSError as exc:
            free = total = used = None
            state = "unknown"
            missing[f"disk_{disk_id}"] = f"{label} {mount} 读取失败：{type(exc).__name__}"
        rows.append({"id": disk_id, "label": label, "mount": mount, "free_bytes": free, "total_bytes": total,
                     "used_bytes": used, "fail_below_bytes": FREE_FAIL_BYTES, "state": state})
    return rows, missing


# ---- systemd ----
def systemctl_show(unit: str) -> dict[str, str]:
    props = "ActiveState,SubState,MainPID,NRestarts,User,MemoryMax,CPUQuotaPerSecUSec,UnitFileState,LoadState"
    try:
        done = subprocess.run(["systemctl", "show", f"--property={props}", unit],
                              capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {}  # 读不到就记未知，不让整轮快照失败
    if done.returncode != 0:
        return {}
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def process_row(unit: str, label: str, props: dict[str, str]) -> dict:
    active = props.get("ActiveState")
    if not props or props.get("LoadState") == "not-found":
        state = "unknown"
    elif active == "active":
        state = "ok"
    elif active in ("activating", "reloading"):
        state = "running"
    elif active == "inactive" and props.get("UnitFileState") in ("disabled", "masked"):
        state = "paused"  # 刻意停用（如实盘模式下的影子核心）
    elif active in ("inactive", "failed"):
        state = "failed"
    else:
        state = "unknown"
    raw_pid = props.get("MainPID", "0")
    pid = int(raw_pid) if raw_pid.isdigit() and raw_pid != "0" else None
    restarts = int(props["NRestarts"]) if props.get("NRestarts", "").isdigit() else None
    limits = []
    if props.get("MemoryMax") not in (None, "", "infinity"):
        limits.append(f"内存 {props['MemoryMax']}")
    if props.get("CPUQuotaPerSecUSec") not in (None, "", "infinity"):
        limits.append(f"CPU {props['CPUQuotaPerSecUSec']}/s")
    return {"id": unit.removesuffix(".service"), "label": label, "node_id": "linux", "state": state, "pid": pid,
            "restart_count": restarts, "identity": props.get("User") or None,
            "resource_limit": " · ".join(limits) or None, "last_log": None}


# ---- 健康观察库 ----
def windows_rows(health) -> tuple[list[dict], str, dict[str, str]]:
    """Windows 侧服务的最近观测；库不可读时全部 unknown。返回 (进程行, 节点状态, 缺失)。"""
    missing: dict[str, str] = {}
    latest: dict[str, dict] = {}
    if health is None:
        missing["windows"] = "健康观察库未配置"
    else:
        try:
            latest = {r["service_id"]: r for r in health.latest()}
        except Exception as exc:  # noqa: BLE001
            missing["windows"] = f"健康观察库读取失败：{type(exc).__name__}"
    rows = []
    for sid, label in WINDOWS_SERVICES:
        r = latest.get(sid)
        state = HEALTH_STATE.get(r["state"], "unknown") if r else "unknown"
        rows.append({"id": sid, "label": label, "node_id": "windows", "state": state, "pid": None,
                     "restart_count": None, "identity": None, "resource_limit": None,
                     "last_log": f"{r['reason_code']}（观测于 {r['observed_at_utc'].isoformat()}）" if r else None})
    states = {r["state"] for r in rows}
    node = ("failed" if "failed" in states else "warning" if "warning" in states
            else "unknown" if "unknown" in states else "ok")
    return rows, node, missing


def link_rows(health, now: datetime) -> tuple[list[dict], dict[str, str]]:
    samples: list[dict] = []
    missing: dict[str, str] = {}
    if health is not None:
        try:
            samples = health.link_samples(now - timedelta(hours=1))
        except Exception as exc:  # noqa: BLE001
            missing["links"] = f"链路采样读取失败：{type(exc).__name__}"
    if not samples and "links" not in missing:
        missing["links"] = "健康观察库没有链路采样（观察器未启用或未升级）"
    rows = []
    for source, label in LINKS:
        mine = [s for s in samples if s["source"] == source]
        last = mine[-1] if mine else None
        ok = [s for s in mine if s["fresh"] is True and s["beat_at_utc"]]
        last_ok = ok[-1]["beat_at_utc"] if ok else None
        if last is None or datetime.fromisoformat(last["sampled_at_utc"]) < now - LINK_STALE:
            state, error = "unknown", "最近 5 分钟没有采样"
        elif last["fresh"] is True:
            state, error = "ok", None
        elif last["fresh"] is False:
            age = last["age_s"]
            state = "failed"
            error = f"心跳 {age:.0f}s 未更新（阈值 {last['threshold_s']:.0f}s）" if age is not None else "心跳过期"
        else:
            state, error = "unknown", "读不到心跳"
        rows.append({"id": source, "label": label, "state": state,
                     "last_ok_at": _iso(datetime.fromisoformat(last_ok)) if last_ok else None,
                     "latency_ms": [], "last_error": error})
    return rows, missing


# ---- 组装 ----
def build_nodes(now: datetime, *, proc: Path, health, previous: dict | None,
                statvfs=os.statvfs, show=systemctl_show, sleep=time.sleep) -> dict:
    metrics = sample_linux(proc, sleep)
    disks, missing = disk_rows(statvfs)
    win_rows, win_state, win_missing = windows_rows(health)
    links, link_missing = link_rows(health, now)
    missing |= win_missing | link_missing
    procs = [process_row(unit, label, show(unit)) for unit, label in RESIDENT_UNITS] + win_rows
    disk_states = {d["state"] for d in disks}
    linux_state = ("failed" if "failed" in disk_states else "warning" if "warning" in disk_states
                   else "unknown" if None in metrics.values() or "unknown" in disk_states else "ok")
    missing["windows_metrics"] = "Windows 节点的 CPU / 内存 / 磁盘未采集（快照不 SSH）"
    missing["security"] = "安全核验尚未接入运维快照"
    return {
        "schema_version": 1, "enabled": True, "captured_at": _iso(now), "ttl_seconds": FORMAT_TTL_SECONDS,
        "stale": False,
        "nodes": [
            {"id": "linux", "label": "Linux 主节点", "platform": "linux", "state": linux_state,
             "cpu": _history(previous, "linux", "cpu", now, metrics["cpu"]),
             "memory": _history(previous, "linux", "memory", now, metrics["memory"]),
             "io": _history(previous, "linux", "io", now, metrics["io"]),
             "disks": disks},
            {"id": "windows", "label": "Windows 交易节点", "platform": "windows", "state": win_state,
             "cpu": [], "memory": [], "io": [], "disks": []},
        ],
        "links": links, "processes": procs, "security": [], "missing": missing,
    }


def _read_summary(path: Path | None) -> tuple[dict | None, str | None]:
    """发布控制面写出的公开摘要（#697 第二步）；读不到返回原因，不回退猜测。"""
    if path is None:
        return None, "未配置发布摘要路径"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema_version") != 1 or not isinstance(data.get("components"), dict):
            return None, "发布摘要格式不符"
        return data["components"], None
    except FileNotFoundError:
        return None, "发布摘要尚未生成（下一次生产发布成功后由控制面写出）"
    except (OSError, ValueError) as exc:
        return None, f"发布摘要读取失败：{type(exc).__name__}"


def _retained(spec: dict) -> int | None:
    root = spec.get("release_root")
    if not root:
        return None
    try:
        return sum(1 for p in Path(str(root)).iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return None


def build_releases(now: datetime, *, whitelist: Path, summary: Path | None = None) -> dict:
    missing = {
        "main_sha": "节点访问不到 GitHub，main 版本未采集",
        "three_way": "节点 record 不含 workflow / Deployment id 且节点访问不到 GitHub，三方一致性未核验",
    }
    try:
        specs = json.loads(whitelist.read_text(encoding="utf-8"))["components"]
    except (OSError, ValueError, KeyError) as exc:
        missing["components"] = f"组件白名单读取失败：{type(exc).__name__}"
        specs = {}
    released, why = _read_summary(summary)
    if released is None:
        missing["rollback"] = why or "发布摘要不可用"
    rows, events = [], []
    for name in sorted(specs):
        spec = specs[name]
        current = Path(str(spec.get("current", "")))
        row = {"id": name, "label": name, "current_sha": None, "rollback_sha": None, "released_at": None,
               "state": "unknown", "three_way_consistent": None, "workflow_id": None, "deployment_id": None,
               "record_id": None, "retained_releases": _retained(spec), "steps": []}
        try:
            if current.is_symlink():
                target = Path(os.readlink(current)).name
                recorded = json.loads((current / "release.json").read_text(encoding="utf-8")).get("source_sha")
                row["current_sha"] = recorded or None
                row["released_at"] = _iso(datetime.fromtimestamp(current.lstat().st_mtime, timezone.utc))
                row["state"] = "ok" if recorded and recorded == target else "failed"
                if row["state"] == "failed":
                    row["steps"] = [{"id": "pointer", "label": "current 指针与 release.json 一致",
                                     "state": "failed", "at": None,
                                     "detail": f"指针 {target[:7]} ≠ 记录 {str(recorded)[:7]}"}]
        except (OSError, ValueError) as exc:
            row["steps"] = [{"id": "read", "label": "读取发布记录", "state": "failed", "at": None,
                             "detail": type(exc).__name__}]
        entry = (released or {}).get(name) if released is not None else None
        latest = entry.get("latest_success") if isinstance(entry, dict) else None
        if isinstance(latest, dict):
            row["record_id"] = latest.get("run_id")
            row["rollback_sha"] = latest.get("rollback_sha")
            if latest.get("completed_at"):
                row["released_at"] = latest["completed_at"]
            if row["state"] == "ok" and latest.get("source_sha") != row["current_sha"]:
                row["state"] = "warning"
                row["steps"].append({"id": "record", "label": "current 与最近成功生产记录一致",
                                     "state": "warning", "at": latest.get("completed_at"),
                                     "detail": f"最近成功记录 {str(latest.get('source_sha'))[:7]} ≠ current "
                                               f"{str(row['current_sha'])[:7]}"})
            for item in entry.get("recent_successes") or []:
                if not isinstance(item, dict) or not item.get("run_id") or not item.get("completed_at"):
                    continue
                events.append({"id": f"{name}:{item['run_id']}", "component_id": name, "at": item["completed_at"],
                               "sha": item.get("source_sha"), "state": "ok",
                               "current": bool(item.get("source_sha")) and item.get("source_sha") == row["current_sha"],
                               "detail": f"PR #{item['pr_number']}" if item.get("pr_number") else None})
        elif released is not None and row["current_sha"] is not None:
            row["steps"].append({"id": "record", "label": "最近成功生产记录", "state": "unknown", "at": None,
                                 "detail": "发布摘要中没有该组件的成功记录"})
        rows.append(row)
    events.sort(key=lambda e: e["at"], reverse=True)
    return {
        "schema_version": 1, "enabled": True, "captured_at": _iso(now), "ttl_seconds": FORMAT_TTL_SECONDS,
        "stale": False, "main_sha": None, "consistent_components": None, "component_count": len(rows),
        "components": rows, "events": events[:60], "missing": missing,
    }


def write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                                     delete=False) as out:
        json.dump(payload, out, ensure_ascii=False, separators=(",", ":"))
        temp = Path(out.name)
    os.chmod(temp, 0o640)
    # 目录属组是 qsys-observers（Web 所在组）；新文件默认属于快照账号的主组，改成目录属组才可读
    group = path.parent.stat().st_gid
    if temp.stat().st_gid != group:
        try:
            os.chown(temp, -1, group)
        except PermissionError:
            temp.unlink(missing_ok=True)
            raise
    os.replace(temp, path)


def _read_previous(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生产只读运维快照（#697）")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--health-state", type=Path, default=None)
    parser.add_argument("--whitelist", type=Path, default=Path("/etc/qsys/component-releases.json"))
    parser.add_argument("--proc", type=Path, default=Path("/proc"))
    parser.add_argument("--release-summary", type=Path, default=None,
                        help="发布控制面写出的公开摘要 release-summary.json（#697）；不给则回滚目标记缺失")
    args = parser.parse_args(argv)
    from qsys.ops.health import HealthStoreReader

    health = HealthStoreReader((args.health_state,)) if args.health_state else None
    now = datetime.now(timezone.utc)
    nodes = args.output / "nodes.json"
    write_atomic(nodes, build_nodes(now, proc=args.proc, health=health, previous=_read_previous(nodes)))
    write_atomic(args.output / "releases.json", build_releases(now, whitelist=args.whitelist, summary=args.release_summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
