"""执行网关所在 Windows 主机的只读资源观测（#697）。

节点与链路页需要 Windows 节点的 CPU / 内存 / C: 余量，以及 QMT 客户端与 Redis 进程是否在。
Windows 网关的 Python 环境没有 psutil，这里只用系统 API（ctypes）和 ``tasklist``：

- 后台守护线程每 60 秒采一次，心跳只读缓存，绝不阻塞下单循环；
- 任一项读不到就记 None 并在 ``error`` 写异常类型，不填默认值、不推算；
- CPU 为两次 GetSystemTimes 之间的忙时比例（纯派生），首个样本没有前值时为 None。
"""

from __future__ import annotations

import csv
import io
import os
import subprocess
import threading
from collections.abc import Callable
from datetime import datetime

from qsys.live.messages import HostProcess, HostStatus

INTERVAL_S = 60.0
DISK_MOUNT = "C:\\"
WATCHED = (("XtItClient.exe", "QMT 客户端"), ("redis-server.exe", "Redis"))


def _filetime(ft) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def system_times() -> tuple[int, int] | None:
    """(idle, kernel+user)，单位 100ns；非 Windows 返回 None。kernel 时间已包含 idle。"""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise OSError("GetSystemTimes failed")
    return _filetime(idle), _filetime(kernel) + _filetime(user)


def memory_ratio() -> float | None:
    if os.name != "nt":
        return None
    import ctypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    total = status.ullTotalPhys
    return (total - status.ullAvailPhys) / total if total else None


def disk_usage(mount: str = DISK_MOUNT) -> tuple[int, int] | None:
    """(free_bytes, total_bytes)；free 为当前用户可用量（与 statvfs f_bavail 同口径）。"""
    if os.name != "nt":
        return None
    import ctypes

    free, total, _ = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    if not ctypes.windll.kernel32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(mount), ctypes.byref(free),
                                                     ctypes.byref(total), ctypes.byref(_)):
        raise OSError("GetDiskFreeSpaceExW failed")
    return free.value, total.value


def parse_tasklist(text: str) -> dict[str, tuple[int, int | None]]:
    """``tasklist /FO CSV /NH`` → {映像名小写: (pid, 工作集字节)}；同名多进程取工作集最大的一个。"""
    out: dict[str, tuple[int, int | None]] = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 5 or not row[1].strip().isdigit():
            continue
        digits = "".join(ch for ch in row[4] if ch.isdigit())
        memory = int(digits) * 1024 if digits else None   # tasklist 以 K 为单位
        key = row[0].strip().lower()
        if key not in out or (memory or 0) > (out[key][1] or 0):
            out[key] = (int(row[1]), memory)
    return out


def run_tasklist() -> str:
    done = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=15, check=True)
    return done.stdout.decode("mbcs" if os.name == "nt" else "utf-8", errors="replace")


class HostSampler:
    """后台线程定期采样；``current()`` 只返回缓存，供心跳附带。"""

    def __init__(self, *, interval_s: float = INTERVAL_S, clock: Callable[[], datetime] = datetime.now,
                 times: Callable[[], tuple[int, int] | None] = system_times,
                 memory: Callable[[], float | None] = memory_ratio,
                 disk: Callable[[], tuple[int, int] | None] = disk_usage,
                 tasks: Callable[[], str] = run_tasklist) -> None:
        self.interval_s, self._clock = interval_s, clock
        self._times, self._memory, self._disk, self._tasks = times, memory, disk, tasks
        self._previous: tuple[int, int] | None = None
        self._value: HostStatus | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def sample(self) -> HostStatus:
        errors: list[str] = []

        def attempt(name, fn):
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001 —— 一项失败不影响其他项
                errors.append(f"{name}:{type(exc).__name__}")
                return None

        cpu = None
        times = attempt("cpu", self._times)
        if times is not None and self._previous is not None:
            idle, total = times[0] - self._previous[0], times[1] - self._previous[1]
            if total > 0:
                cpu = min(1.0, max(0.0, 1 - idle / total))
        if times is not None:
            self._previous = times
        disk = attempt("disk", self._disk)
        listing = attempt("tasklist", self._tasks)
        table = parse_tasklist(listing) if listing is not None else None
        processes = []
        for image, label in WATCHED:
            hit = table.get(image.lower()) if table is not None else None
            processes.append(HostProcess(name=label, pid=hit[0] if hit else None,
                                         memory_bytes=hit[1] if hit else None))
        return HostStatus(
            sampled_at=self._clock(), cpu_ratio=cpu, memory_ratio=attempt("memory", self._memory),
            disk_mount=DISK_MOUNT if disk is not None else None,
            disk_free_bytes=disk[0] if disk else None, disk_total_bytes=disk[1] if disk else None,
            # tasklist 失败时进程存活未知：不给进程行，避免把“读不到”显示成“不在”
            processes=processes if table is not None else [],
            error=";".join(errors) or None)

    def refresh(self) -> None:
        value = self.sample()
        with self._lock:
            self._value = value

    def current(self) -> HostStatus | None:
        with self._lock:
            return self._value

    def start(self) -> HostSampler:
        def loop() -> None:
            while not self._stop.is_set():
                try:
                    self.refresh()
                except Exception:  # noqa: BLE001 —— 采样线程不能退出也不能影响网关
                    pass
                self._stop.wait(self.interval_s)

        self._thread = threading.Thread(target=loop, name="host-sampler", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
