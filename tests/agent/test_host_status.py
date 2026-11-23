"""#697：执行网关主机观测——只读、可缺失、不阻塞心跳。"""

from __future__ import annotations

from datetime import datetime

from qsys.agent.adapter import FakeAdapter
from qsys.agent.execution_agent import ExecutionAgent
from qsys.agent.host_status import HostSampler, parse_tasklist
from qsys.live.config import StreamConfig
from qsys.live.messages import Heartbeat
from qsys.live.transport import MemoryTransport

T = datetime(2026, 11, 23, 10, 0)
TASKS = ('"System Idle Process","0","Services","0","8 K"\r\n'
         '"XtItClient.exe","972","Console","1","61,440 K"\r\n'
         '"redis-server.exe","1676","Services","0","889,856 K"\r\n'
         '"redis-server.exe","1677","Services","0","1,024 K"\r\n')


def test_parse_tasklist_takes_pid_and_working_set_in_bytes():
    got = parse_tasklist(TASKS)
    assert got["xtitclient.exe"] == (972, 61440 * 1024)
    assert got["redis-server.exe"] == (1676, 889856 * 1024)      # 同名取工作集最大的一个


def test_cpu_is_difference_of_two_samples_and_first_is_none():
    seq = iter([(100, 1000), (150, 1100)])
    s = HostSampler(clock=lambda: T, times=lambda: next(seq), memory=lambda: 0.5,
                    disk=lambda: (30 * 2**30, 100 * 2**30), tasks=lambda: TASKS)
    first = s.sample()
    assert first.cpu_ratio is None and first.memory_ratio == 0.5 and first.disk_free_bytes == 30 * 2**30
    assert s.sample().cpu_ratio == 0.5                            # 1 − 50/100
    assert [(p.name, p.pid) for p in first.processes] == [("QMT 客户端", 972), ("Redis", 1676)]


def test_missing_process_and_failures_stay_unknown():
    def boom():
        raise OSError("secret")
    s = HostSampler(clock=lambda: T, times=boom, memory=boom, disk=boom,
                    tasks=lambda: '"other.exe","1","Console","1","1 K"\r\n')
    got = s.sample()
    assert got.cpu_ratio is None and got.memory_ratio is None and got.disk_total_bytes is None
    assert [(p.name, p.pid) for p in got.processes] == [("QMT 客户端", None), ("Redis", None)]
    assert "secret" not in (got.error or "") and "cpu:OSError" in got.error
    s2 = HostSampler(clock=lambda: T, times=lambda: None, memory=lambda: None, disk=lambda: None, tasks=boom)
    assert s2.sample().processes == []                            # tasklist 失败：存活未知，不给进程行


def test_heartbeat_carries_host_and_failure_never_blocks_it():
    s = HostSampler(clock=lambda: T, times=lambda: None, memory=lambda: 0.4, disk=lambda: None, tasks=lambda: TASKS)
    s.refresh()
    t = MemoryTransport()
    ExecutionAgent(t, FakeAdapter(), StreamConfig(), host_status=s.current).beat()
    beat = Heartbeat.model_validate_json(t.get_key(f"{StreamConfig().heartbeat}:agent"))
    assert beat.host is not None and beat.host.memory_ratio == 0.4

    def boom():
        raise RuntimeError("x")
    t2 = MemoryTransport()
    ExecutionAgent(t2, FakeAdapter(), StreamConfig(), host_status=boom).beat()
    assert Heartbeat.model_validate_json(t2.get_key(f"{StreamConfig().heartbeat}:agent")).host is None
