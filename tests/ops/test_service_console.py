"""健康观察仍使用的 Windows 任务只读查询契约。"""

from __future__ import annotations

import base64
import subprocess

from qsys.ops.service_console import (
    WINDOWS_TASK_TIMEOUT,
    parse_schtasks_csv,
    windows_task_show,
)

ZH_TASK_CSV = (
    '"主机名","任务名","下次运行时间","状态","登录模式","上次运行时间","上次结果",'
    '"创建者","要运行的任务"\n'
    '"WIN","\\\\qsys-watchdog","2026/9/26 23:24:00","就绪","交互式/后台",'
    '"2026/9/26 23:19:00","0","admin","powershell"\n'
)


def test_windows_task_query_uses_read_only_encoded_powershell(monkeypatch, tmp_path):
    def fake_run(args, **kwargs):
        script = base64.b64decode(args[-1]).decode("utf-16le")
        assert "schtasks /query /tn 'qsys-watchdog' /fo CSV /v" in script
        assert "/run" not in script and "/change" not in script
        return subprocess.CompletedProcess(
            args,
            0,
            ZH_TASK_CSV.encode("utf-8"),
            b"\xd5\xfd\xd4\xda",
        )

    monkeypatch.setattr("qsys.ops.service_console.subprocess.run", fake_run)
    assert windows_task_show("qsys-watchdog", host="win.example", key=tmp_path / "key") == {
        "State": "Ready",
        "LastTaskResult": 0,
        "LastRunTime": "2026-09-26T23:19:00",
    }


def test_localised_and_english_schtasks_output_is_parsed_by_position():
    assert parse_schtasks_csv(ZH_TASK_CSV) == {
        "State": "Ready",
        "LastTaskResult": 0,
        "LastRunTime": "2026-09-26T23:19:00",
    }
    english = (
        '"HostName","TaskName","Next Run Time","Status","Logon Mode",'
        '"Last Run Time","Last Result","Author","Task To Run"\n'
        '"WIN","\\\\qsys-watchdog","N/A","Disabled","Interactive only",'
        '"11/30/1999 12:00:00 AM","267011","admin","powershell"\n'
    )
    got = parse_schtasks_csv(english)
    assert got["State"] == "Disabled"
    assert got["LastTaskResult"] == 267011


def test_unparseable_output_fails_unknown_and_timeout_allows_busy_node():
    assert parse_schtasks_csv("") == {}
    assert parse_schtasks_csv("错误: 系统找不到指定的文件。") == {}
    assert parse_schtasks_csv(ZH_TASK_CSV.replace('"0","admin"', '"—","admin"')) == {}
    assert WINDOWS_TASK_TIMEOUT >= 15.0


def test_heartbeat_read_time_controls_age_phase_and_recorded_time(tmp_path):
    from datetime import datetime, timedelta

    from qsys.ops.health import MORNING, PREPARE
    from qsys.ops.health_observer_cli import observation
    from qsys.ops.service_console import ServiceConsole

    class Calendar:
        def sessions_in_range(self, start, end):
            return [start]

    for start in (datetime(2026, 12, 17, 8, 59, 55), datetime(2026, 12, 16, 23, 59, 55)):
        clock = [start]
        finished = datetime(2026, 12, 17, 9, 0, 5)

        def read(source):
            if source == "market":
                clock[0] = finished
            return {"last_beat": clock[0] + timedelta(seconds=3 if source == "agent" else 0)}

        console = ServiceConsole(tmp_path, calendar=Calendar, heartbeat=read,
                                 now=lambda: clock[0], systemd=lambda unit: {})
        rows = {row["spec"].id: row for row in console.process_status()}
        item = observation(rows["market-gateway"], start, PREPARE)
        assert (item.reason_code, item.phase, item.observed_at_utc) == ("heartbeat_fresh", MORNING, finished)
        assert rows["shadow-agent"]["heartbeat_assessment"].reason_code == "clock_skew"
        assert rows["live-core"]["heartbeat_assessment"].age_s == 0


def test_midnight_calendar_failure_does_not_reuse_previous_session(tmp_path):
    from datetime import datetime

    from qsys.ops.service_console import ServiceConsole

    start = datetime(2026, 12, 16, 23, 59, 59)
    finish = datetime(2026, 12, 17, 0, 0, 1)
    clock = [start]

    class Calendar:
        def sessions_in_range(self, first, last):
            return [first]

    def read(source):
        if source == "core":
            clock[0] = finish
        return {"last_beat": clock[0]}

    console = ServiceConsole(tmp_path, calendar=lambda: Calendar() if clock[0] == start else None,
                             heartbeat=read, now=lambda: clock[0], systemd=lambda unit: {})
    rows = {row["spec"].id: row for row in console.process_status()}
    assert rows["paper"]["heartbeat_is_session"] is True
    assert rows["live-core"]["heartbeat_is_session"] is None
    assert rows["live-core"]["heartbeat_assessment"].reason_code == "calendar_unavailable"
