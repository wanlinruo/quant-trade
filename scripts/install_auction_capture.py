"""独立采集任务首装，只注册禁用任务。受信发布端先核对 main 与两文件摘要。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(r"C:\qsys\research\auction250")
PYTHON = Path(r"C:\Program Files\Python311\python.exe")
TASK = "qsys-auction-native"
SYSTEM = Path(r"C:\Windows\System32")
NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def task_xml(probe):
    triggers = "" if probe else """
    <CalendarTrigger><StartBoundary>2026-12-28T09:14:00</StartBoundary>
    <Enabled>true</Enabled><ScheduleByWeek><WeeksInterval>1</WeeksInterval>
    <DaysOfWeek><Monday/><Tuesday/><Wednesday/><Thursday/><Friday/></DaysOfWeek>
    </ScheduleByWeek></CalendarTrigger>"""
    limit = "PT1M" if probe else "PT15M"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="{NS}">
  <Triggers>{triggers}</Triggers>
  <Principals><Principal id="Collector"><UserId>S-1-5-19</UserId>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>false</StartWhenAvailable>
    <Enabled>false</Enabled><ExecutionTimeLimit>{limit}</ExecutionTimeLimit><Priority>8</Priority>
  </Settings>
  <Actions Context="Collector"><Exec><Command>{PYTHON}</Command>
    <Arguments>-I -B "{ROOT / 'auction_capture.py'}"{' --probe' if probe else ''}</Arguments>
    <WorkingDirectory>{ROOT / 'data'}</WorkingDirectory></Exec></Actions>
</Task>"""


def plain(path):
    for node in [*reversed(path.parents), path]:
        st = node.lstat()
        if getattr(st, "st_file_attributes", 0) & 0x400 or node.is_symlink():
            raise ValueError("reparse point")
        if not node.is_dir() and st.st_nlink != 1:
            raise ValueError("linked file")


def payload(path, digest):
    plain(path)
    data = path.read_bytes()
    if not data or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("invalid payload")
    return data


def run(command, *args):
    return subprocess.run([str(SYSTEM / command), *args], check=True, timeout=20,
                          stdin=subprocess.DEVNULL, capture_output=True).stdout


def ensure_absent():
    # 枚举根目录含隐藏任务，查询失败不能据此推断不存在。
    command = (
        "$ErrorActionPreference='Stop'; $s=New-Object -ComObject Schedule.Service; "
        "$s.Connect(); $all=$s.GetFolder('\\').GetTasks(1); "
        "if (!$all.Count) {exit 2}; "
        f"if ($all | Where-Object {{ $_.Name -in '{TASK}','{TASK}-probe' }}) {{exit 3}}; "
        "Write-Output 'absent'"
    )
    if run(r"WindowsPowerShell\v1.0\powershell.exe", "-NoProfile", "-NonInteractive",
           "-Command", command).strip() != b"absent":
        raise ValueError("unknown task state")


def install(source, digest, sha):
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("invalid revision")
    plain(ROOT.parent)
    plain(PYTHON)
    data = payload(source, digest)
    ensure_absent()
    ROOT.mkdir()
    with (ROOT / source.name).open("xb") as f:
        f.write(data)
    payload(ROOT / source.name, digest)
    output = ROOT / "data"
    output.mkdir()
    # 父目录仅管理员与 SYSTEM 可写，采集账号仅可写 data。
    run("icacls.exe", str(ROOT), "/grant", "*S-1-5-19:(OI)(CI)RX")
    run("icacls.exe", str(output), "/grant", "*S-1-5-19:(OI)(CI)M")
    attempted = []
    try:
        for probe in (False, True):
            name = TASK + ("-probe" if probe else "")
            xml = ROOT / (name + ".xml")
            with xml.open("x", encoding="utf-16") as f:
                f.write(task_xml(probe))
            # 不传 /F，已存在的任务不能被替换。
            attempted.append(name)
            run("schtasks.exe", "/Create", "/TN", name, "/XML", str(xml))
            current = run("schtasks.exe", "/Query", "/TN", name, "/XML")
            tree = ET.fromstring(current.decode("utf-16" if b"\0" in current[:10] else "utf-8-sig"))
            if tree.findtext("{*}Settings/{*}Enabled") != "false":
                raise ValueError("task not disabled")
        with (ROOT / "installed.json").open("x") as f:
            json.dump(dict(revision=sha, sha256=digest, enabled=False), f)
    except (OSError, ValueError, ET.ParseError, subprocess.SubprocessError):
        state = {}
        for name in attempted:
            try:
                value = run("schtasks.exe", "/Query", "/TN", name, "/XML")
                state[name] = hashlib.sha256(value).hexdigest()
                with (ROOT / (name + ".observed.xml")).open("xb") as f:
                    f.write(value)
            except (OSError, subprocess.SubprocessError) as exc:
                state[name] = type(exc).__name__
        with (ROOT / "failed.json").open("x") as f:
            json.dump(state, f)
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("revision")
    parser.add_argument("digest")
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    install(Path(__file__).absolute().with_name("auction_capture.py"), args.digest, args.revision)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
