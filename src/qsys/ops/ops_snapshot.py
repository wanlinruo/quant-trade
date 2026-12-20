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
from zoneinfo import ZoneInfo

from qsys.ops.storage import FREE_FAIL_BYTES, FREE_WARN_BYTES

FORMAT_TTL_SECONDS = 180
HISTORY_WINDOW = timedelta(hours=24)
HISTORY_POINTS = 24 * 60 + 5          # 每分钟一点，滚动 24 小时
HOST_STALE = timedelta(minutes=5)
OBSERVER_STALE = timedelta(minutes=15)
SECURITY_STALE = timedelta(hours=3)
SHANGHAI = ZoneInfo("Asia/Shanghai")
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
# 心跳型链路：(source, 名称, 序列口径, 方向, 检查方式)。序列单位毫秒；心跳年龄不冒充网络延迟。
HEARTBEAT_LINKS = (
    ("redis_rtt", "Redis 加密隧道", "往返延迟", "Linux → Windows",
     "健康观察器每轮读一次小键的往返（含只读代理与隧道）"),
    ("agent", "执行网关心跳", "心跳年龄", "Windows → Linux", "健康观察器读取网关心跳，按网关时钟计算年龄"),
    ("market", "行情网关心跳", "心跳年龄", "Windows → Linux", "健康观察器读取行情网关心跳"),
    ("executor", "QMT ⇄ 执行网关 IPC", "心跳年龄", "Windows 本机", "执行网关上报的 QMT 内置执行器心跳"),
)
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
    """滚动保留近 24 小时、每轮一点（#697：原型要求 24 小时）；上一份快照没有该节点时从空开始。"""
    old: list[dict] = []
    for node in (previous or {}).get("nodes", []):
        if node.get("id") == node_id:
            old = [p for p in node.get(metric, []) if isinstance(p, dict) and "at" in p]
    cutoff = now - HISTORY_WINDOW
    kept = [p for p in old if datetime.fromisoformat(p["at"]) >= cutoff]
    return (kept + [{"at": _iso(now), "value": value}])[-HISTORY_POINTS:]


def _disk_state(free: int | None) -> str:
    if free is None:
        return "unknown"
    return "failed" if free < FREE_FAIL_BYTES else "warning" if free < FREE_WARN_BYTES else "ok"


def extra_disk_row() -> tuple[dict, dict[str, str]]:
    from qsys.ops.storage import EXTRA_MOUNT, extra_disk_status

    row = {"id": "extra", "label": "研究盘", "mount": str(EXTRA_MOUNT),
           "fail_below_bytes": FREE_FAIL_BYTES}
    try:
        disk = extra_disk_status()
    except OSError as exc:
        return dict(row, free_bytes=None, total_bytes=None, used_bytes=None, state="unknown"), {
            "disk_extra": f"研究盘核验失败：{exc.strerror or str(exc)}"}
    return dict(row, free_bytes=disk.free, total_bytes=disk.total, used_bytes=disk.used,
                state=_disk_state(disk.free)), {}


def disk_rows(statvfs: Callable[[str], os.statvfs_result] = os.statvfs) -> tuple[list[dict], dict[str, str]]:
    rows, missing = [], {}
    for disk_id, label, mount in DISKS:
        try:
            st = statvfs(mount)
            free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
            used = (st.f_blocks - st.f_bfree) * st.f_frsize  # 与 df 同口径，不用 total - free
            state = _disk_state(free)
        except OSError as exc:
            free = total = used = None
            state = "unknown"
            missing[f"disk_{disk_id}"] = f"{label} {mount} 读取失败：{type(exc).__name__}"
        rows.append({"id": disk_id, "label": label, "mount": mount, "free_bytes": free, "total_bytes": total,
                     "used_bytes": used, "fail_below_bytes": FREE_FAIL_BYTES, "state": state})
    return rows, missing


def _bytes_text(value: int) -> str:
    gib = value / 2**30
    return f"{gib:.1f} GiB" if gib >= 1 else f"{value / 2**20:.0f} MiB"


# ---- systemd ----
SHOW_PROPS = ("ActiveState,SubState,MainPID,NRestarts,User,MemoryMax,CPUQuotaPerSecUSec,UnitFileState,LoadState,"
              "MemoryCurrent,ActiveEnterTimestamp")


def systemctl_show(unit: str) -> dict[str, str]:
    try:
        done = subprocess.run(["systemctl", "show", "--timestamp=unix", f"--property={SHOW_PROPS}", unit],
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
    memory_max = props.get("MemoryMax")
    if memory_max not in (None, "", "infinity"):
        limits.append(f"内存 {_bytes_text(int(memory_max)) if memory_max.isdigit() else memory_max}")
    if props.get("CPUQuotaPerSecUSec") not in (None, "", "infinity"):
        limits.append(f"CPU {props['CPUQuotaPerSecUSec']}/s")
    current = props.get("MemoryCurrent", "")
    memory = int(current) if current.isdigit() and state in ("ok", "running") else None
    entered = props.get("ActiveEnterTimestamp", "")
    started = None
    if state in ("ok", "running") and entered.startswith("@") and entered[1:].isdigit() and int(entered[1:]) > 0:
        started = _iso(datetime.fromtimestamp(int(entered[1:]), timezone.utc))
    return {"id": unit.removesuffix(".service"), "label": label, "node_id": "linux", "state": state, "pid": pid,
            "restart_count": restarts, "identity": props.get("User") or None,
            "resource_limit": " · ".join(limits) or None, "last_log": None,
            "memory_bytes": memory, "started_at": started, "source": "systemctl show"}


# ---- 健康观察库 ----
def _aware(value: str | None) -> datetime | None:
    """健康库存 UTC ISO；网关主机观测是 Windows 本机无时区时刻，按上海时间解释（两机同时区）。"""
    if not value:
        return None
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=SHANGHAI)


def read_samples(health, now: datetime) -> tuple[list[dict], dict[str, str]]:
    if health is None:
        return [], {"links": "健康观察库未配置"}
    try:
        samples = health.link_samples(now - HISTORY_WINDOW)
    except Exception as exc:  # noqa: BLE001
        return [], {"links": f"链路采样读取失败：{type(exc).__name__}"}
    if not samples:
        return [], {"links": "健康观察库没有链路采样（观察器未启用或未升级）"}
    return samples, {}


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
        observed = r["observed_at_utc"] if r else None
        rows.append({"id": sid, "label": label, "node_id": "windows", "state": state, "pid": None,
                     "restart_count": None, "identity": None, "resource_limit": None,
                     "last_log": (f"{r['reason_code']}（观测于 {observed.astimezone(SHANGHAI):%m-%d %H:%M:%S}）"
                                  if r else None),
                     "memory_bytes": None, "started_at": None, "source": "健康观察库"})
    return rows, _worst(r["state"] for r in rows), missing


def _worst(states) -> str:
    s = set(states)
    return ("failed" if "failed" in s else "warning" if "warning" in s else "unknown" if "unknown" in s
            else "ok")


def windows_host(samples: list[dict], now: datetime) -> tuple[dict, list[dict], dict[str, str]]:
    """执行网关心跳带的主机观测（#697）→ Windows 节点（CPU / 内存序列、C: 余量）与 QMT / Redis 进程行。"""
    hosts: dict[str, dict] = {}
    for s in samples:
        host = (s.get("details") or {}).get("host") if s.get("source") == "agent" else None
        if isinstance(host, dict) and host.get("sampled_at"):
            hosts[host["sampled_at"]] = host
    ordered = sorted(hosts.values(), key=lambda h: h["sampled_at"])
    node = {"id": "windows", "label": "Windows 交易节点", "platform": "windows", "state": "unknown",
            "cpu": [], "memory": [], "io": [], "disks": []}
    if not ordered:
        return node, [], {"windows_metrics": "执行网关心跳尚未带主机观测（Windows 执行网关未升级或采样失败）"}
    for h in ordered:
        at = _aware(h["sampled_at"])
        node["cpu"].append({"at": _iso(at), "value": h.get("cpu_ratio")})
        node["memory"].append({"at": _iso(at), "value": h.get("memory_ratio")})
    last = ordered[-1]
    missing = {"windows_io": "Windows 磁盘 IO 繁忙度未采集"}
    fresh = (now - _aware(last["sampled_at"])) <= HOST_STALE
    if not fresh:
        missing["windows_metrics"] = f"主机观测已过期（最近 {_aware(last['sampled_at']):%m-%d %H:%M}）"
    if last.get("error"):
        missing["windows_errors"] = f"部分项读取失败：{last['error']}"
    free, total = last.get("disk_free_bytes"), last.get("disk_total_bytes")
    node["disks"] = [{"id": "c", "label": "系统盘 C:", "mount": last.get("disk_mount") or "C:\\",
                      "free_bytes": free, "total_bytes": total, "used_bytes": None,
                      "fail_below_bytes": FREE_FAIL_BYTES, "state": _disk_state(free) if fresh else "unknown"}]
    procs = []
    for p in last.get("processes") or [] if fresh else []:
        pid = p.get("pid")
        procs.append({"id": f"windows-{p.get('name')}", "label": p.get("name"), "node_id": "windows",
                      "state": "ok" if pid else "failed", "pid": pid, "restart_count": None, "identity": None,
                      "resource_limit": None, "last_log": None if pid else "进程不在（tasklist 未找到）",
                      "memory_bytes": p.get("memory_bytes"), "started_at": None,
                      "source": "执行网关心跳（tasklist，60 秒一采）"})
    if fresh and not procs:
        missing["windows_processes"] = "主机观测没有进程列表（tasklist 读取失败）"
    node["state"] = _worst([d["state"] for d in node["disks"]] + [p["state"] for p in procs]) if fresh else "unknown"
    return node, procs, missing


def _bucket(points: list[tuple[datetime, float | None]]) -> list[dict]:
    """每 5 分钟取最大值（最坏情况），控制快照体积；缺采样的桶不出现，读者据间隔断开。"""
    out: dict[datetime, float | None] = {}
    for at, value in points:
        key = at.replace(minute=at.minute - at.minute % 5, second=0, microsecond=0)
        if value is None:
            out.setdefault(key, None)
        else:
            out[key] = value if out.get(key) is None else max(out[key], value)
    return [{"at": _iso(k), "value": v} for k, v in sorted(out.items())]


def heartbeat_links(samples: list[dict], now: datetime) -> list[dict]:
    rows = []
    for source, label, series_label, direction, method in HEARTBEAT_LINKS:
        mine = [s for s in samples if s["source"] == source]
        last = mine[-1] if mine else None
        ok = [s for s in mine if s["fresh"] is True]
        last_ok = ok[-1] if ok else None
        if last is None or datetime.fromisoformat(last["sampled_at_utc"]) < now - LINK_STALE:
            state, error = "unknown", "最近 5 分钟没有采样"
        elif last["fresh"] is True:
            state, error = "ok", None
        elif last["fresh"] is False:
            age = last["age_s"]
            state = "warning" if source == "redis_rtt" else "failed"
            error = (f"往返 {age * 1000:.0f} ms（阈值 {last['threshold_s'] * 1000:.0f} ms）" if source == "redis_rtt"
                     else f"心跳 {age:.0f}s 未更新（阈值 {last['threshold_s']:.0f}s）" if age is not None else "心跳过期")
        else:
            state, error = "unknown", "读不到"
        events, previous = [], True
        for s in mine:
            fresh = s["fresh"]
            if fresh is False and previous is not False:
                events.append({"at": _iso(datetime.fromisoformat(s["sampled_at_utc"])), "state": "failed",
                               "detail": f"{label}异常：{s['age_s']:.1f}s（阈值 {s['threshold_s']:.1f}s）"
                               if s["age_s"] is not None else f"{label}异常"})
            elif fresh is True and previous is False:
                events.append({"at": _iso(datetime.fromisoformat(s["sampled_at_utc"])), "state": "ok",
                               "detail": f"{label}恢复"})
            if fresh is not None:
                previous = fresh
        ok_at = (last_ok["beat_at_utc"] or last_ok["sampled_at_utc"]) if last_ok else None
        rows.append({"id": source, "label": label, "state": state,
                     "last_ok_at": _iso(datetime.fromisoformat(ok_at)) if ok_at else None,
                     "latency_ms": _bucket([(datetime.fromisoformat(s["sampled_at_utc"]),
                                             None if s["age_s"] is None else round(s["age_s"] * 1000, 1))
                                            for s in mine]),
                     "last_error": error, "series_label": series_label, "direction": direction,
                     "note": None, "method": method,
                     "last_check_at": _iso(datetime.fromisoformat(last["sampled_at_utc"])) if last else None,
                     "events": list(reversed(events))[:20]})
    return rows


def _run_link(runs_root: Path | None, service: str, label: str, direction: str, note: str,
              now: datetime) -> dict:
    """调用型链路：只有业务任务调用时才有结果，取该任务近 3 天最近一次运行（不冒充延迟）。"""
    row = {"id": service, "label": label, "state": "unknown", "last_ok_at": None, "latency_ms": [],
           "last_error": None, "series_label": None, "direction": direction, "note": note,
           "method": f"{service} 运行记录（调用时记录结果，无延迟序列）", "last_check_at": None, "events": []}
    if runs_root is None:
        row["last_error"] = "未配置运行记录目录"
        return row
    from qsys.ops.services import load_runs

    try:
        today = now.astimezone(SHANGHAI).date()
        runs = [r for r in load_runs(runs_root, today - timedelta(days=3), today) if r.get("service") == service]
    except Exception as exc:  # noqa: BLE001
        row["last_error"] = f"运行记录读取失败：{type(exc).__name__}"
        return row
    finished = sorted((r for r in runs if r.get("finished_at")), key=lambda r: str(r["finished_at"]))
    if not finished:
        row["last_error"] = "近 3 天没有完成的运行"
        return row
    last = finished[-1]
    status = str(last.get("status"))
    row["state"] = {"succeeded": "ok", "warning": "warning", "repaired": "ok", "skipped": "ok"}.get(status, "failed")
    row["last_check_at"] = _iso(_aware(last["finished_at"]))
    good = [r for r in finished if r.get("status") in ("succeeded", "warning", "repaired")]
    if good:
        row["last_ok_at"] = _iso(_aware(good[-1]["finished_at"]))
    if row["state"] == "failed":
        row["last_error"] = f"最近一次运行 {status}"
    row["events"] = [{"at": _iso(_aware(r["finished_at"])), "state": "failed", "detail": f"{service} 运行 {r.get('status')}"}
                     for r in reversed(finished) if r.get("status") not in ("succeeded", "warning", "repaired", "skipped")][:10]
    return row


def observer_link(health, now: datetime) -> dict:
    row = {"id": "observer", "label": "observer 只读通道", "state": "unknown", "last_ok_at": None, "latency_ms": [],
           "last_error": None, "series_label": None, "direction": "Linux → Windows",
           "note": "只读 key 已限制来源地址（#122）", "method": "健康观察器查询 Windows 守护任务的最近一次观测",
           "last_check_at": None, "events": []}
    if health is None:
        row["last_error"] = "健康观察库未配置"
        return row
    try:
        latest = {r["service_id"]: r for r in health.latest("watchdog")}
    except Exception as exc:  # noqa: BLE001
        row["last_error"] = f"健康观察库读取失败：{type(exc).__name__}"
        return row
    r = latest.get("watchdog")
    if r is None:
        row["last_error"] = "没有 Windows 守护任务的观测"
        return row
    observed = r["observed_at_utc"]
    row["last_check_at"] = _iso(observed)
    if now - observed > OBSERVER_STALE:
        row["state"], row["last_error"] = "warning", f"最近观测 {observed.astimezone(SHANGHAI):%m-%d %H:%M}，超过 15 分钟"
    else:
        row["state"] = "ok"
        row["last_ok_at"] = _iso(observed)
    return row


def notify_link(alert_root: Path | None, now: datetime) -> dict:
    row = {"id": "notify", "label": "企业微信通知", "state": "unknown", "last_ok_at": None, "latency_ms": [],
           "last_error": None, "series_label": None, "direction": "Linux → 外网",
           "note": "按告警账本的投递结果（delivered / failed）", "method": "告警发出时记录各通道投递结果",
           "last_check_at": None, "events": []}
    if alert_root is None:
        row["last_error"] = "未配置告警账本目录"
        return row
    from qsys.ops.alert_events import AlertEventLog

    try:
        today = now.astimezone(SHANGHAI).date()
        log = AlertEventLog(alert_root)
        events = [e for d in (today - timedelta(days=1), today) for e in log.read(d)
                  if now - e.occurred_at.astimezone(timezone.utc) <= HISTORY_WINDOW]
    except Exception as exc:  # noqa: BLE001
        row["last_error"] = f"告警账本读取失败：{type(exc).__name__}"
        return row
    if not events:
        row["last_error"] = "近 24 小时没有发出告警，无投递结果"
        return row
    events.sort(key=lambda e: e.occurred_at)
    failed = [e for e in events if any("Webhook" in f or "MinSeverity" in f for f in e.failed)]
    row["last_check_at"] = _iso(events[-1].occurred_at)
    sent = [e for e in events if e not in failed]
    if sent:
        row["last_ok_at"] = _iso(sent[-1].occurred_at)
    row["state"] = "warning" if failed else "ok"
    if failed:
        row["last_error"] = f"近 24 小时投递失败 {len(failed)} 次"
    row["events"] = [{"at": _iso(e.occurred_at), "state": "failed", "detail": f"投递失败：{e.title}"[:120]}
                     for e in reversed(failed)][:10]
    return row


def security_rows(path: Path | None, now: datetime) -> tuple[list[dict], dict[str, str]]:
    """root 定时任务写出的安全核验结论（#697，§13.3）：只有结论与计数，没有原文。"""
    if path is None:
        return [], {"security": "未配置安全核验结果路径"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        captured = datetime.fromisoformat(data["captured_at"])
        checks = data["checks"]
    except FileNotFoundError:
        return [], {"security": "安全核验结果尚未生成（qsys-security-snapshot 未启用）"}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [], {"security": f"安全核验结果读取失败：{type(exc).__name__}"}
    if now - captured > SECURITY_STALE:
        return [], {"security": f"安全核验结果已过期（{captured.astimezone(SHANGHAI):%m-%d %H:%M}）"}
    return checks, {}


# ---- 组装 ----
def build_nodes(now: datetime, *, proc: Path, health, previous: dict | None,
                statvfs=os.statvfs, show=systemctl_show, sleep=time.sleep,
                service_runs: Path | None = None, alert_root: Path | None = None,
                security: Path | None = None, include_extra: bool = False) -> dict:
    metrics = sample_linux(proc, sleep)
    disks, missing = disk_rows(statvfs)
    if include_extra:
        extra, errors = extra_disk_row()
        disks.append(extra)
        missing.update(errors)
    win_rows, win_state, win_missing = windows_rows(health)
    samples, sample_missing = read_samples(health, now)
    windows, host_procs, host_missing = windows_host(samples, now)
    links = heartbeat_links(samples, now) + [
        _run_link(service_runs, "daily-archive", "数据 Gateway（SSH，禁用 multiplex）", "Linux → Windows",
                  "强制命令；认证前有限重试", now),
        observer_link(health, now),
        _run_link(service_runs, "tushare-sync", "Tushare Pro", "Linux → 外网", "收盘同步与盘前限价调用", now),
        notify_link(alert_root, now),
    ]
    sec, sec_missing = security_rows(security, now)
    missing |= win_missing | sample_missing | host_missing | sec_missing
    procs = [process_row(unit, label, show(unit)) for unit, label in RESIDENT_UNITS] + win_rows + host_procs
    disk_states = {d["state"] for d in disks}
    # 保留每块盘各自的告警。研究盘证据缺失时，已有容量预警不能掩盖缺失。
    linux_state = ("failed" if "failed" in disk_states else "unknown" if "disk_extra" in missing
                   else "warning" if "warning" in disk_states
                   else "unknown" if None in metrics.values() or "unknown" in disk_states else "ok")
    windows["state"] = _worst([win_state, windows["state"]]) if windows["state"] != "unknown" else win_state
    return {
        "schema_version": 1, "enabled": True, "captured_at": _iso(now), "ttl_seconds": FORMAT_TTL_SECONDS,
        "stale": False,
        "nodes": [
            {"id": "linux", "label": "Linux 主节点", "platform": "linux", "state": linux_state,
             "cpu": _history(previous, "linux", "cpu", now, metrics["cpu"]),
             "memory": _history(previous, "linux", "memory", now, metrics["memory"]),
             "io": _history(previous, "linux", "io", now, metrics["io"]),
             "disks": disks},
            windows,
        ],
        "links": links, "processes": procs, "security": sec, "missing": missing,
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


def _retained(spec: dict) -> list[str] | None:
    root = spec.get("release_root")
    if not root:
        return None
    try:
        return sorted(p.name for p in Path(str(root)).iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return None


# record.checks 名称 → 页面上的发布步骤（原型：CI、测试部署、制品校验、节点预检、切换、三方核验）
CHECK_LABELS = {
    "test-tree-evidence": "CI 与测试部署证据（同一 tree）",
    "artifact-digest": "制品下载与 digest 校验",
    "restart-window": "节点预检：交易时段外",
    "resource-headroom": "节点预检：容量",
    "rollback-target": "节点预检：回退目标",
    "watchdog-restored": "Windows 守护任务恢复",
}
CHECK_STATE = {"passed": "ok", "failed": "failed", "skipped": "paused"}


def _steps(item: dict) -> list[dict]:
    steps = [{"id": c["name"], "label": CHECK_LABELS.get(c["name"], c["name"]),
              "state": CHECK_STATE.get(c["status"], "unknown"), "at": None, "detail": None}
             for c in item.get("checks") or [] if isinstance(c, dict) and c.get("name")]
    status = item.get("status", "success")
    steps.append({"id": "switch", "label": "切换 current 与节点 record",
                  "state": "ok" if status == "success" else "failed", "at": item.get("completed_at"),
                  "detail": None if status == "success" else
                  ("验收失败，已按自带补偿恢复原版本；记录保留" if status == "rolled_back" else "发布失败；记录保留")})
    att = item.get("attestation")
    steps.append({"id": "three-way", "label": "三方核验（workflow / Deployment / 节点 record）",
                  "state": "ok" if att else ("unknown" if status == "success" else "paused"),
                  "at": att.get("attested_at") if att else None,
                  "detail": (f"workflow {att['workflow_run_id']} · Deployment {att['deployment_id']}" if att
                             else "没有 workflow 回执（早于 #697 的发布或回执失败）" if status == "success" else None)})
    return steps


def _sha256_file(path: Path) -> str | None:
    import hashlib

    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def build_releases(now: datetime, *, whitelist: Path, summary: Path | None = None) -> dict:
    missing: dict[str, str] = {}
    try:
        specs = json.loads(whitelist.read_text(encoding="utf-8"))["components"]
    except (OSError, ValueError, KeyError) as exc:
        missing["components"] = f"组件白名单读取失败：{type(exc).__name__}"
        specs = {}
    released, why = _read_summary(summary)
    if released is None:
        missing["rollback"] = why or "发布摘要不可用"
    rows, events, attestations = [], [], []
    pending = 0
    for name in sorted(specs):
        spec = specs[name]
        current = Path(str(spec.get("current", "")))
        dirs = _retained(spec)
        row = {"id": name, "label": name, "current_sha": None, "rollback_sha": None, "released_at": None,
               "state": "unknown", "three_way_consistent": None, "workflow_id": None, "deployment_id": None,
               "record_id": None, "retained_releases": None if dirs is None else len(dirs), "steps": [],
               "pr_number": None}
        target = None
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
        entry = (released or {}).get(name)
        latest = entry.get("latest_success") if isinstance(entry, dict) else None
        if isinstance(latest, dict):
            row["record_id"] = latest.get("run_id")
            row["rollback_sha"] = latest.get("rollback_sha")
            row["pr_number"] = latest.get("pr_number")
            if latest.get("completed_at"):
                row["released_at"] = latest["completed_at"]
            att = latest.get("attestation")
            row["steps"] = row["steps"] + _steps(latest | {"status": "success"})
            if row["state"] == "ok" and latest.get("source_sha") != row["current_sha"]:
                row["state"] = "warning"
                row["steps"].append({"id": "record", "label": "current 与最近成功生产记录一致",
                                     "state": "warning", "at": latest.get("completed_at"),
                                     "detail": f"最近成功记录 {str(latest.get('source_sha'))[:7]} ≠ current "
                                               f"{str(row['current_sha'])[:7]}"})
            if isinstance(att, dict):
                row["workflow_id"], row["deployment_id"] = att.get("workflow_run_id"), att.get("deployment_id")
                # 三方：workflow 已成功并回执、Deployment 已标 success、节点 record success 且就是当前版本
                row["three_way_consistent"] = (att.get("deployment_state") == "success"
                                               and latest.get("source_sha") == row["current_sha"])
                attestations.append(att)
            history = entry.get("recent_releases")
            if history is None:   # 旧摘要只有成功列表
                history = [i | {"status": "success"} for i in entry.get("recent_successes") or []]
            for item in history:
                if not isinstance(item, dict) or not item.get("run_id") or not item.get("completed_at"):
                    continue
                ok = item.get("status", "success") == "success"
                events.append({"id": f"{name}:{item['run_id']}", "component_id": name, "at": item["completed_at"],
                               "sha": item.get("source_sha"), "state": "ok" if ok else "failed",
                               "current": ok and bool(item.get("source_sha")) and item.get("source_sha") == row["current_sha"],
                               "detail": f"PR #{item['pr_number']}" if item.get("pr_number") else None,
                               "run_id": item["run_id"], "steps": _steps(item)})
        elif released is not None and row["current_sha"] is not None:
            row["steps"].append({"id": "record", "label": "最近成功生产记录", "state": "unknown", "at": None,
                                 "detail": "发布摘要中没有该组件的成功记录"})
        if dirs is not None and target is not None:
            keep = {target} | ({row["rollback_sha"]} if row["rollback_sha"] else set())
            pending += sum(1 for d in dirs if d not in keep)
        rows.append(row)
    events.sort(key=lambda e: e["at"], reverse=True)
    main_sha = main_at = consistent_whitelist = None
    if attestations:
        last = max(attestations, key=lambda a: a["attested_at"])
        main_sha, main_at = last.get("main_sha"), last.get("attested_at")
        node_sha = _sha256_file(whitelist)
        consistent_whitelist = None if node_sha is None else node_sha == last.get("whitelist_sha256")
    else:
        missing["main_sha"] = "还没有带 workflow 回执的发布（#697 之后的下一次生产发布起才有）"
    if not any(r["three_way_consistent"] is not None for r in rows):
        missing["three_way"] = "组件最近一次成功发布没有 workflow 回执，三方一致性未核验"
    consistent = sum(1 for r in rows if r["three_way_consistent"]) if attestations else None
    return {
        "schema_version": 1, "enabled": True, "captured_at": _iso(now), "ttl_seconds": FORMAT_TTL_SECONDS,
        "stale": False, "main_sha": main_sha, "consistent_components": consistent, "component_count": len(rows),
        "components": rows, "events": [e for e in events
                                       if datetime.fromisoformat(e["at"]) >= now - timedelta(days=30)],
        "missing": missing, "main_sha_at": main_at, "whitelist_consistent": consistent_whitelist,
        "pending_prune": pending if specs else None,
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
    parser.add_argument("--service-runs", type=Path, default=None,
                        help="ServiceRun 根目录：数据 Gateway / Tushare 链路取业务任务的最近结果（#697）")
    parser.add_argument("--alert-root", type=Path, default=None,
                        help="告警账本根目录：企业微信通知链路取投递结果（#697）")
    parser.add_argument("--security", type=Path, default=None,
                        help="qsys-security-snapshot 写出的 security.json（#697）")
    args = parser.parse_args(argv)
    from qsys.ops.health import HealthStoreReader

    health = HealthStoreReader((args.health_state,)) if args.health_state else None
    now = datetime.now(timezone.utc)
    nodes = args.output / "nodes.json"
    include_extra = args.output == Path("/home/ubuntu/qsys/var/ops-snapshots")
    write_atomic(nodes, build_nodes(now, proc=args.proc, health=health, previous=_read_previous(nodes),
                                    service_runs=args.service_runs, alert_root=args.alert_root,
                                    security=args.security, include_extra=include_extra))
    write_atomic(args.output / "releases.json", build_releases(now, whitelist=args.whitelist, summary=args.release_summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
